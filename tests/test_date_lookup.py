import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import update
from test_update import observation


def year_only(artist="Example Act", album="New Album", **kwargs):
    return observation(artist, album, date="2026", added_date="2026-03-14", **kwargs)


def group(**kwargs):
    return {"id": "12345678-9abc-4def-9012-123456789abc", "title": "New Album",
            "primary-type": "Album", "artist-credit": [{"name": "Example Act"}],
            "first-release-date": "2026-09-11", **kwargs}


def store(**kwargs):
    return {"collectionType": "Album", "artistName": "Example Act", "collectionName": "New Album",
            "trackCount": 8, "collectionId": 105, "releaseDate": "2026-09-12T07:00:00Z",
            "collectionViewUrl": "https://music.apple.com/us/album/new-album/105?uo=4", **kwargs}


def client(groups, albums=()):
    http = Mock()
    http.get.side_effect = [json.dumps({"count": len(groups), "release-groups": groups}),
                            json.dumps({"resultCount": len(albums), "results": albums})]
    return http


class DateLookupTests(unittest.TestCase):
    def test_exact_album_without_genre_tags_gets_first_date_and_source(self):
        rows = update.merge_catalog([year_only(), year_only("Other", 'A "Quote"')])
        http = client([group()])
        self.assertEqual(update.refine_dates(rows, {2026}, http), [])
        self.assertEqual(http.get.call_count, 2)
        query = parse_qs(urlsplit(http.get.call_args_list[0].args[0]).query)["query"][0]
        self.assertIn('artist:"Example Act"', query)
        self.assertIn(r'releasegroup:"A \"Quote\""', query)
        self.assertNotIn("tag:", query)
        row = next(r for r in rows if r["artist"] == "Example Act")
        self.assertEqual(row["release_date"], "2026-09-11")
        self.assertEqual(row["date_candidates"], ["2026", "2026-09-11"])
        self.assertIn("https://musicbrainz.org/release-group/" + group()["id"], row["source_urls"])
        again = update.merge_catalog([year_only()], rows)
        self.assertEqual(next(r for r in again if r["artist"] == "Example Act")["release_date"], "2026-09-11")

    def test_apple_fallback_only_for_an_exact_album_in_the_right_year(self):
        for candidate in [store(), store(artistName="Another Band"), store(collectionName="New Album (Deluxe)"),
                          store(releaseDate="2025-03-01T00:00:00Z"), store(trackCount=1),
                          store(releaseDate="2026-02-31T00:00:00Z"), store(collectionType="Single")]:
            with self.subTest(candidate=candidate):
                row, = update.merge_catalog([year_only()])
                update.refine_dates([row], {2026}, client([], [candidate]))
                if candidate == store():
                    self.assertEqual(row["release_date"], "2026-09-12")
                    self.assertIn("https://music.apple.com/us/album/new-album/105", row["source_urls"])
                else:
                    self.assertEqual(row["release_date"], "2026")

    def test_never_use_reissue_ambiguous_or_non_album_dates(self):
        for results in [[group(**{"first-release-date": "2011-08-03"})],
                        [group(**{"secondary-types": ["Live"]})], [group(**{"primary-type": "EP"})],
                        [group(), group(id="22345678-9abc-4def-9012-123456789abc")]]:
            http = client(results, [store()])
            rows = update.merge_catalog([year_only()])
            update.refine_dates(rows, {2026}, http)
            self.assertEqual(rows[0]["release_date"], "2026")
            self.assertEqual(http.get.call_count, 1)

    def test_title_track_is_not_another_album_and_credits_tolerate_accents(self):
        rows = update.merge_catalog([year_only("Examples and Friends")])
        credits = [{"name": "Exámples", "joinphrase": " & "}, {"name": "Friends"}]
        http = client([group(**{"artist-credit": credits, "primary-type": "Single",
                                "first-release-date": "2026-03-01"}),
                       group(**{"artist-credit": credits})])
        self.assertEqual(update.refine_dates(rows, {2026}, http), [])
        self.assertEqual(rows[0]["release_date"], "2026-09-11")
        self.assertEqual(http.get.call_count, 1)

    def test_normal_import_refreshes_added_when_first_month_is_found(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            update.write_catalog(out, update.merge_catalog([year_only()]), [2026])
            incoming = out / "input.json"
            incoming.write_text(json.dumps([observation(date="2026-03")]))
            args = ["--input", str(incoming), "--output-dir", td, "--year", "2026"]
            self.assertEqual(update.main(args), 0)
            row, = update.read_catalog(out)
            self.assertEqual(row["added_date"], update.datetime.now(update.timezone.utc).date().isoformat())
            self.assertEqual(row["release_date"], "2026-03")
            row["added_date"] = "2026-03-14"
            update.update_added_dates([row], {row["id"]: "2026-03"}, "2027-01-02")
            self.assertEqual(row["added_date"], "2026-03-14")

    def test_scheduled_import_uses_lookup_and_isolates_failed_store_searches(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sources.json").write_text(json.dumps({"release_dates": True}))
            (root / "seeds.json").write_text("[]")
            incoming = [year_only(), year_only("Other")]
            http = Mock()
            http.get.side_effect = [json.dumps({"count": 1, "release-groups": [group()]}),
                                    ValueError("temporary error")]
            http.errors = []
            with patch.object(update, "HTTPClient", return_value=http), patch.object(
                    update, "collect_sources", return_value=(incoming, [])):
                self.assertEqual(update.main(["--output-dir", td, "--year", "2026",
                                              "--config", str(root / "sources.json")]), 1)
            dates = {r["artist"]: r["release_date"] for r in update.read_catalog(root)}
            self.assertEqual(dates, {"Other": "2026", "Example Act": "2026-09-11"})

    def test_incomplete_or_duplicate_store_matches_are_not_dates(self):
        for entries in [[store(), store(collectionId=106)], [store(releaseDate=None)],
                        [store(collectionViewUrl="https://example.org/us/album/new-album/105")]]:
            rows = update.merge_catalog([year_only()])
            update.refine_dates(rows, {2026}, client([], entries))
            self.assertEqual(rows[0]["release_date"], "2026")

    def test_skip_conflicts_corrected_dates_known_dates_and_other_years(self):
        rows = update.merge_catalog([observation(), year_only("Fixed", date_status="corrected"),
                                     observation("Conflict", date="2026-02-15"),
                                     observation("Conflict", date="2026-03-01"),
                                     observation("Older", date="2025")])
        http = Mock()
        self.assertEqual(update.refine_dates(rows, {2026}, http), [])
        http.get.assert_not_called()

    def test_failed_or_truncated_lookup_preserves_unknown_dates(self):
        for result in [ValueError("HTTP 503"), json.dumps({"count": 2, "release-groups": [group()]})]:
            rows = update.merge_catalog([year_only()])
            http = Mock()
            http.get.side_effect = [result]
            self.assertTrue(update.refine_dates(rows, {2026}, http))
            self.assertEqual(rows[0]["release_date"], "2026")

    def test_standalone_run_updates_added_only_once_and_moves_album_to_month(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            rows = update.merge_catalog([year_only(), observation("Fixed", added_date="2026-01-02")])
            update.write_catalog(out, rows, [2026])
            args = ["--dates-only", "--output-dir", td, "--year", "2026"]
            http = client([group()])
            http.errors = []
            with patch.object(update, "HTTPClient", return_value=http), patch.object(update, "collect_sources",
                        side_effect=AssertionError("dates only")):
                self.assertEqual(update.main(args), 0)
                files = {path.name: path.read_bytes() for path in out.iterdir()}
                self.assertEqual(update.main(args), 0)
                self.assertEqual(files, {path.name: path.read_bytes() for path in out.iterdir()})
            self.assertEqual(http.get.call_count, 1)
            by_artist = {r["artist"]: r for r in update.read_catalog(out)}
            today = update.datetime.now(update.timezone.utc).date().isoformat()
            self.assertEqual(by_artist["Example Act"]["added_date"], today)
            self.assertEqual(by_artist["Fixed"]["added_date"], "2026-01-02")
            for kind in ("md", "html"):
                page = (out / ("2026." + kind)).read_text()
                self.assertIn("September", page)
                self.assertIn(today, page)
