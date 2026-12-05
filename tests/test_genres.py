import html
import io
import json
import os
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from test_discogs import page, release, summary
from test_sputnik import BASE, BAND_URL, FixtureClient, album, band, listing
from test_update import bandcamp_document, updater
import sputnik


GENRES = ["post-rock", "post-metal"]


def mcp_response(result=None, *, identifier=1, session=False):
    body = "" if result is None else json.dumps({"jsonrpc": "2.0", "id": identifier, "result": result})
    response = io.BytesIO(body.encode())
    response.status = 202 if result is None else 200
    response.headers = {"Content-Type": "application/json"}
    if session:
        response.headers["Mcp-Session-Id"] = "test-session"
    return response


def search_responses(*results):
    responses = [mcp_response({"protocolVersion": "2025-03-26"}, session=True), mcp_response()]
    for identifier, urls in enumerate(results, 2):
        if isinstance(urls, Exception):
            responses.append(urls)
        else:
            body = json.dumps({"jsonrpc": "2.0", "id": identifier, "result": {
                "structuredContent": {"results": [{"url": url} for url in urls]}}})
            response = io.BytesIO(f"event: message\ndata: {body}\n\n".encode())
            response.status = 200
            response.headers = {"Content-Type": "text/event-stream"}
            responses.append(response)
    return responses


class GenreTests(unittest.TestCase):
    def test_sputnik_modern_released_label_supplies_only_catalog_year(self):
        metadata = '<span class="ag-k">Released</span><div class="ag-v">November 7, 2026</div>'
        body = album().replace('Release Date: <b>2026</b>', metadata)
        row = sputnik.parse_album(body, 101)
        self.assertEqual(row["year"], 2026)
        with self.assertRaises(ValueError):
            sputnik.parse_album(body.replace(metadata, ''), 101)
        misleading = album(title='Released 2000').replace('Release Date: <b>2026</b>', metadata)
        self.assertEqual(sputnik.parse_album(misleading, 101)["year"], 2026)

    def test_sputnik_modern_listing_validates_genre_and_scopes_months(self):
        document = ('<link rel="canonical" href="https://www.sputnikmusic.com/newreleases/post-metal/">'
                    '<b class="ch-pill ch-on" aria-current="page" data-g="post-metal">Post Metal</b>'
                    '<div class="nr-month" id="m2026-11"><h2>New Post Metal Albums of November 2026</h2>'
                    '<div class="nr-grid"><a class="nr-tile" href="/album-ratings/101/Band-Record/">New Album</a></div></div>'
                    '<div class="nr-month" id="m2026-10"><a class="nr-tile" href="/review/999/Band-Other/">'
                    '<img src="/images/albums/102.jpg-thumbl">Earlier Album</a></div>'
                    '<footer><a href="/album/999/Related/">Related</a></footer>')
        self.assertEqual(sputnik.parse_listing(document, "post-metal"), {101: {"2026-11"}, 102: {"2026-10"}})
        with self.assertRaises(ValueError):
            sputnik.parse_listing(document, "post-rock")

    def test_each_discogs_style_has_independent_pagination(self):
        m = updater()
        pages_seen = []
        class Client:
            def get(self, url):
                if "/database/search?" in url:
                    query = parse_qs(urlsplit(url).query)
                    style, number = query["style"][0], int(query["page"][0])
                    pages_seen.append((style, number))
                    identifier = (0 if style == "Post Rock" else 2) + number
                    return json.dumps(page([summary(identifier, 10, style=[style])],
                                           current=number, pages=2, items=101))
                return json.dumps(dict(id=10, year=2026, title="Shared Work", artists=[{"name": "Band"}]))
        rows, errors = m.collect_discogs(Client(), {2026}, GENRES)
        self.assertEqual(errors, [])
        self.assertEqual(pages_seen, [("Post Rock", 1), ("Post Rock", 2), ("Post-Metal", 1), ("Post-Metal", 2)])
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0]["source_ids"]), {"discogs-master:10", *(f"discogs-release:{i}" for i in range(1, 5))})

    def test_discogs_searches_both_styles_and_fetches_shared_master_once(self):
        m = updater()
        calls = []
        class Client:
            def get(self, url):
                calls.append(url)
                if "/database/search?" in url:
                    style = parse_qs(urlsplit(url).query)["style"][0]
                    if style == "Post Rock":
                        return json.dumps(page([summary(1, 10)]))
                    if style == "Post-Metal":
                        return json.dumps(page([summary(1, 10, style=["Post-Metal"]),
                                                summary(2, style=["Post-Metal"])]))
                if url.endswith("/masters/10"):
                    return json.dumps(dict(id=10, year=2026, title="Shared Work", artists=[{"name": "Band"}], styles=["Post Rock"]))
                if url.endswith("/releases/2"):
                    return json.dumps(release(2, title="Metal Only", styles=["Post-Metal"]))
                raise AssertionError(url)
        rows, errors = m.collect_discogs(Client(), {2026}, GENRES)
        self.assertEqual(errors, [])
        self.assertEqual({r["album"] for r in rows}, {"Shared Work", "Metal Only"})
        self.assertEqual(sum(url.endswith("/masters/10") for url in calls), 1)
        shared = next(r for r in rows if r["album"] == "Shared Work")
        self.assertEqual(set(shared["styles"]), {"Post Rock", "Post-Metal"})

    def test_one_discogs_style_failure_does_not_erase_other_style(self):
        m = updater()
        class Client:
            def get(self, url):
                if "/database/search?" in url:
                    if parse_qs(urlsplit(url).query)["style"] == ["Post Rock"]:
                        raise ValueError("unavailable")
                    return json.dumps(page([summary(2, style=["Post-Metal"])]))
                return json.dumps(release(2, styles=["Post-Metal"]))
        rows, errors = m.collect_discogs(Client(), {2026}, GENRES)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(errors), 1)

    def test_musicbrainz_uses_or_and_accepts_metal_only_album(self):
        m = updater()
        class Client:
            def get(self, url):
                query = parse_qs(urlsplit(url).query)["query"][0]
                self.assert_query(query)
                return json.dumps({"count": 1, "release-groups": [{"id": "metal", "title": "Heavy Record",
                    "primary-type": "Album", "secondary-types": [], "first-release-date": "2026-11-01",
                    "artist-credit": [{"name": "Metal Band"}], "tags": [{"name": "post-metal"}]}]})
            def assert_query(self, query):
                if '(tag:"post-rock" OR tag:"post-metal")' not in query:
                    raise AssertionError(query)
        rows, errors = m.collect_sources({"genres": GENRES}, {2026}, Client(), [])
        self.assertEqual(errors, [])
        self.assertEqual(rows[0]["album"], "Heavy Record")

    def test_bandcamp_discovers_either_tag_without_requiring_both(self):
        m = updater()
        class Client:
            def get(self, url):
                if url.endswith("/music"):
                    return '<ol id="music-grid"><a href="/album/metal">Metal</a></ol>'
                return bandcamp_document("01 Nov 2026 00:00:00 GMT").replace("post-rock", "post-metal")
        rows, errors = m.collect_sources({"genres": GENRES, "musicbrainz": False,
            "bandcamp_catalogs": ["https://example.bandcamp.com/music"]}, {2026}, Client(), [])
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["styles"], ["post-metal"])

    def test_bandcamp_finds_new_tagged_albums_from_catalog_links_without_configured_labels(self):
        m = updater()
        today = date.today()
        release_date = today.strftime("%d %b %Y") + " 00:00:00 GMT"
        origin = "https://label.bandcamp.com"
        known_url = origin + "/album/known"
        metal_url = "https://new-band.bandcamp.com/album/metal"
        unrelated_url = origin + "/album/unrelated"
        existing = m.prepare({"year": today.year, "release_date": today.isoformat(),
                              "artist": "Known Act", "album": "Known Album",
                              "styles": ["Post Rock"], "source_urls": [known_url]})
        fixture = bandcamp_document(release_date)
        documents = {
            known_url: fixture.replace("New Album", "Known Album"),
            origin + "/music": (f'<ol id="music-grid"><a href="{metal_url}?from=label">Metal</a>'
                                f'<a href="{unrelated_url}">Unrelated</a></ol>'),
            metal_url: fixture.replace("123", "124").replace("New Album", "Metal Album").replace("post-rock", "post-metal"),
            unrelated_url: fixture.replace("123", "125").replace("New Album", "Unrelated").replace("post-rock", "shoegaze"),
        }
        config = {"genres": GENRES, "musicbrainz": False, "bandcamp_discovery": True}
        rows, errors = m.collect_sources(config, {today.year}, FixtureClient(documents), [], [existing])
        self.assertEqual(errors, [])
        self.assertEqual({row["album"] for row in rows}, {"Known Album", "Metal Album"})
        imported = next(row for row in rows if row["album"] == "Metal Album")
        self.assertEqual(imported["styles"], ["post-metal"])
        self.assertEqual(imported["source_urls"], [metal_url])

    def test_bandcamp_discovery_reads_a_bounded_set_in_storefront_order(self):
        m = updater()
        today = date.today()
        origin = "https://label.bandcamp.com"
        fixture = bandcamp_document(today.strftime("%d %b %Y") + " 00:00:00 GMT")
        storefront_order = ["zzz", *(f"item-{number:02d}" for number in range(13))]
        known_url = origin + "/album/known"
        contents = "".join(f'<a href="/album/{slug}">{slug}</a>' for slug in storefront_order)
        documents = {known_url: fixture, origin + "/music": f'<ol id="music-grid">{contents}</ol>'}
        documents.update({f"{origin}/album/{slug}": fixture.replace("New Album", slug).replace("123", str(identifier))
                          for identifier, slug in enumerate(storefront_order, 124)})
        known = m.prepare({"year": today.year, "release_date": today.isoformat(),
                           "artist": "Known Act", "album": "New Album",
                           "styles": ["Post-Metal"], "source_urls": [known_url]})
        rows, errors = m.collect_sources({"genres": GENRES, "bandcamp_discovery": True, "musicbrainz": False},
                                        {today.year}, FixtureClient(documents), [], [known])
        self.assertEqual(errors, [])
        self.assertEqual({row["album"] for row in rows}, {"New Album", *storefront_order[:12]})

    def test_bandcamp_discovery_excludes_demos_listed_in_the_album_format(self):
        m = updater()
        document = bandcamp_document("30 Oct 2026 00:00:00 GMT").replace("New Album", "Studio Demos")
        row = m.parse_bandcamp_album(document, "https://example.bandcamp.com/album/studio-demos")
        self.assertEqual(m.merge_catalog([row]), [])

    def test_bandcamp_skips_merchandise_and_live_sets_listed_as_albums(self):
        m = updater()
        for extra, kind in (({"trackinfo": []}, "excluded"),
                            ({"trackinfo": [{"duration": 1200}], "current": {"about": "Live set from October gigs"}}, "live")):
            document = bandcamp_document("01 Nov 2026 00:00:00 GMT")
            page = m.BandcampPage(document)
            data = page.data
            data["current"].update(extra.get("current", {}))
            data["trackinfo"] = extra["trackinfo"]
            document = '<script data-tralbum="' + html.escape(json.dumps(data), quote=True) + '"></script>'
            row = m.parse_bandcamp_album(document, "https://example.bandcamp.com/album/record")
            self.assertEqual(row["release_type"], kind)

    def test_bandcamp_tag_search_discovers_artists_with_an_empty_catalog(self):
        m = updater()
        released = date.today() - timedelta(days=7)
        rock = "https://unlisted-rock.bandcamp.com/album/first"
        metal = "https://unlisted-metal.bandcamp.com/album/second"
        untagged = "https://different-genre.bandcamp.com/album/third"
        fixture = bandcamp_document(released.strftime("%d %b %Y") + " 00:00:00 GMT")
        pages = {
            rock: fixture.replace("Example Act", "Unlisted Rock").replace("New Album", "First"),
            metal: (fixture.replace("Example Act", "Unlisted Metal").replace("New Album", "Second")
                    .replace("post-rock", "post-metal").replace("123", "124")),
            untagged: fixture.replace("post-rock", "shoegaze"),
        }
        responses = search_responses((rock + "?from=search", untagged, "https://example.org/album/other"),
                                     (metal, rock, "https://unlisted-metal.bandcamp.com/track/single"))
        config = {"genres": GENRES, "bandcamp_tag_search": True, "musicbrainz": False}
        with TemporaryDirectory() as directory:
            client = m.HTTPClient(Path(directory))
            with patch.object(client, "get", side_effect=FixtureClient(pages).get), \
                    patch.object(m, "urlopen", side_effect=responses) as search, patch.dict(os.environ, {"PARALLEL_API_KEY": ""}):
                rows, errors = m.collect_sources(config, {released.year}, client, [])
        self.assertEqual(errors, [])
        self.assertCountEqual([(row["artist"], row["album"]) for row in rows],
                              [("Unlisted Rock", "First"), ("Unlisted Metal", "Second")])
        requests = [call.args[0] for call in search.call_args_list]
        payloads = [json.loads(request.data) for request in requests]
        self.assertEqual([payload["method"] for payload in payloads],
                         ["initialize", "notifications/initialized", "tools/call", "tools/call"])
        for genre, call, request in zip(GENRES, payloads[2:], requests[2:], strict=True):
            self.assertEqual(request.get_header("Mcp-session-id"), "test-session")
            self.assertIsNone(request.get_header("Authorization"))
            params = call["params"]
            self.assertEqual(params["name"], "web_search")
            self.assertTrue(all(f"site:bandcamp.com {genre}" in query for query in params["arguments"]["search_queries"]))

    def test_bandcamp_review_feed_discovers_a_recent_album_via_a_standalone_track_embed(self):
        m = updater()
        today = date.today()
        feed = "https://reviews.example/feed/"
        player = "https://bandcamp.com/EmbeddedPlayer/v=2/track=123/size=large/"
        store = "https://unlisted.bandcamp.com/music"
        album = "https://unlisted.bandcamp.com/album/new"
        unrelated = "https://unlisted.bandcamp.com/album/unrelated"
        older = "https://unlisted.bandcamp.com/album/older"
        pages = {
            feed: ('<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item>'
                   '<content:encoded><![CDATA[<iframe src="' + player.removeprefix("https:") + '"></iframe>'
                   '<iframe src="https://untrusted.example/EmbeddedPlayer/track=789/"></iframe>]]>'
                   '</content:encoded></item></channel></rss>'),
            player: '<a href="https://unlisted.bandcamp.com/track/standalone?action=embed">Play</a>',
            store: ('<ol id="music-grid"><a href="/album/new">New</a><a href="/album/unrelated">Other genre</a>'
                    '<a href="/album/older">Older</a></ol>'),
            album: bandcamp_document(today.strftime("%d %b %Y") + " 00:00:00 GMT"),
            unrelated: bandcamp_document(today.strftime("%d %b %Y") + " 00:00:00 GMT").replace("post-rock", "jazz"),
            older: bandcamp_document((today - timedelta(days=100)).strftime("%d %b %Y") + " 00:00:00 GMT"),
        }
        config = {"genres": GENRES, "musicbrainz": False, "bandcamp_review_feeds": [feed]}
        rows, errors = m.collect_sources(config, {today.year, (today - timedelta(days=100)).year}, FixtureClient(pages), [])
        self.assertEqual(errors, [])
        self.assertEqual([row["source_urls"] for row in rows], [[album]])

    def test_bandcamp_tag_search_skips_failed_query_and_imports_the_available_tag(self):
        m = updater()
        released = date.today() - timedelta(days=7)
        album_url = "https://unlisted.bandcamp.com/album/record"
        pages = {
            album_url: bandcamp_document(released.strftime("%d %b %Y") + " 00:00:00 GMT").replace("post-rock", "post-metal"),
        }
        failure = HTTPError("https://mcp.parallel.ai/mcp", 503, "Unavailable", {}, None)
        config = {"genres": GENRES, "bandcamp_tag_search": True, "musicbrainz": False}
        with TemporaryDirectory() as directory:
            client = m.HTTPClient(Path(directory))
            with patch.object(client, "get", side_effect=FixtureClient(pages).get), \
                    patch.object(m, "urlopen", side_effect=search_responses(failure, (album_url,))):
                rows, errors = m.collect_sources(config, {released.year}, client, [])
        self.assertEqual([row["source_urls"] for row in rows], [[album_url]])
        self.assertEqual(len(errors), 1)
        self.assertIn("post-rock", errors[0])

    def test_bandcamp_tag_search_reports_stale_release_dates_and_keeps_the_fresh_tag(self):
        m = updater()
        today = date.today()
        old_date = today - timedelta(days=180)
        rock = "https://older-rock.bandcamp.com/album/old"
        metal = "https://current-metal.bandcamp.com/album/new"
        pages = {
            rock: bandcamp_document(old_date.strftime("%d %b %Y") + " 00:00:00 GMT"),
            metal: (bandcamp_document(today.strftime("%d %b %Y") + " 00:00:00 GMT")
                    .replace("post-rock", "post-metal").replace("123", "124")),
        }
        config = {"genres": GENRES, "bandcamp_tag_search": True, "musicbrainz": False}
        with TemporaryDirectory() as directory:
            client = m.HTTPClient(Path(directory))
            with patch.object(client, "get", side_effect=FixtureClient(pages).get), \
                    patch.object(m, "urlopen", side_effect=search_responses((rock,), (metal,))):
                rows, errors = m.collect_sources(config, {old_date.year, today.year}, client, [])
        self.assertEqual([row["source_urls"] for row in rows], [[metal]])
        self.assertEqual(len(errors), 1)
        self.assertIn("post-rock", errors[0])
        self.assertIn(old_date.isoformat(), errors[0])

    def test_bandcamp_search_can_replay_candidates_offline_and_use_a_configured_key(self):
        m = updater()
        album_url = "https://unlisted.bandcamp.com/album/record"
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"PARALLEL_API_KEY": "test-key"}), \
                patch.object(m, "urlopen", side_effect=search_responses((album_url,))) as search:
            path = Path(directory)
            self.assertEqual(m.HTTPClient(path).search_bandcamp_albums("post-rock"), {album_url})
            self.assertEqual(m.HTTPClient(path, offline=True).search_bandcamp_albums("post-rock"), {album_url})
        self.assertEqual(search.call_count, 3)
        request = search.call_args.args[0]
        self.assertEqual(request.unredirected_hdrs["Authorization"], "Bearer test-key")

    def test_bandcamp_search_honors_rate_limit_across_runs(self):
        m = updater()
        response = HTTPError("https://mcp.parallel.ai/mcp", 429, "Too Many Requests", {"Retry-After": "600"}, None)
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"PARALLEL_API_KEY": ""}), \
                patch.object(m, "urlopen", side_effect=response) as search:
            with self.assertRaisesRegex(ValueError, "429"):
                m.HTTPClient(Path(directory)).search_bandcamp_albums("post-rock")
            with self.assertRaisesRegex(ValueError, "rate limit"):
                m.HTTPClient(Path(directory)).search_bandcamp_albums("post-metal")
        search.assert_called_once()

    def test_sputnik_metal_listing_has_its_own_provenance_without_false_rock_tag(self):
        metal = BASE + "/newreleases.php?t=38"
        data = {BASE + "/newreleases.php?t=6": listing(), metal: listing().replace("t=6", "t=38").replace("Post Rock", "Post Metal"),
                BASE + "/soundoff.php?albumid=101": album(), BAND_URL: band().replace("Post Rock", "Post Metal")}
        client = FixtureClient(data)
        rows, errors = sputnik.collect_sputnik(client, {2026}, genres=["post-metal"])
        self.assertEqual(errors, [])
        self.assertIn(metal, rows[0]["source_urls"])
        self.assertNotIn(BASE + "/newreleases.php?t=6", rows[0]["source_urls"])
        self.assertIn("Post Metal", rows[0]["styles"])
        self.assertNotIn("Post Rock", rows[0]["styles"])

    def test_sputnik_shared_album_combines_listing_months_and_genres(self):
        metal = BASE + "/newreleases.php?t=38"
        data = {BASE + "/newreleases.php?t=6": listing(), metal: listing().replace("t=6", "t=38").replace("Post Rock", "Post Metal"),
                BASE + "/soundoff.php?albumid=101": album(), BAND_URL: band()}
        rows, errors = sputnik.collect_sputnik(FixtureClient(data), {2026}, genres=GENRES)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["release_date"], "2026-10")
        self.assertTrue({"Post Rock", "Post Metal"}.issubset(rows[0]["styles"]))


if __name__ == "__main__":
    unittest.main()
