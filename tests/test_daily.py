from datetime import date, datetime, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import lastfm
import update
from test_discogs import SEARCH, page, release, summary
from test_update import observation


def age(path, days):
    day = date.today() - timedelta(days=days)
    stamp = datetime(day.year, day.month, day.day, 12).timestamp()
    os.utime(path, (stamp, stamp))


class DailyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cache = self.root / "http"
        self.cache.mkdir()

    def save(self, url, body, days):
        path = self.cache / (hashlib.sha256(url.encode()).hexdigest() + ".json")
        path.write_text(json.dumps({"url": url, "body": body}))
        age(path, days)
        return path

    def test_daily_run_discovers_new_editions_and_enriches_only_due_artists(self):
        config = self.root / "sources.json"
        config.write_text(json.dumps({"discogs": True, "musicbrainz": False, "lastfm_artist_tags": True}))
        (self.root / "seeds.json").write_text("[]")
        args = ["--daily", "--year", "2026", "--config", str(config), "--cache-dir", str(self.cache),
                "--output-dir", str(self.root)]
        search = SEARCH.format(1)
        details = "https://api.discogs.com/releases/"
        self.save(search, json.dumps(page([summary(1)])), 0)
        old = self.save(details + "1", json.dumps(release(1)), 6)
        artist = "Proof Band"
        for metric, value in [("tags", ["ambient"]), ("listeners", 12)]:
            lastfm.save_cache(self.cache, artist, value, metric)
            age(lastfm.cache_path(self.cache, artist, metric), 6)
        data = {search: page([summary(1), summary(2)]), details + "1": release(1),
                details + "2": release(2, title="New record", artists=[{"name": "New artist"}])}
        requests = []

        def fetch(request, timeout):
            requests.append(request.full_url)
            return io.BytesIO(json.dumps(data[request.full_url]).encode())

        with patch.object(update, "urlopen", side_effect=fetch), patch("time.sleep"), \
                patch.dict(os.environ, LASTFM_API_KEY="test"), patch("lastfm_api.ArtistTagsClient") as api:
            api.return_value.get_tags.return_value = ["post-rock"]
            api.return_value.get_listeners.return_value = 25
            self.assertEqual(update.main(args), 0)
            self.assertEqual(requests, [search, details + "2"])
            api.return_value.get_tags.assert_called_once_with("New artist")
            api.return_value.get_listeners.assert_called_once_with("New artist")
            saved = (self.root / "2026.csv").read_bytes()
            requests.clear()
            self.assertEqual(update.main(args), 0)
            self.assertEqual(requests, [search])
            self.assertEqual(saved, (self.root / "2026.csv").read_bytes())
            age(old, 7)
            age(lastfm.cache_path(self.cache, artist, "listeners"), 7)
            requests.clear()
            self.assertEqual(update.main(args), 0)
            self.assertEqual(requests, [search, details + "1"])
            api.return_value.get_tags.assert_called_once_with("New artist")
            self.assertEqual(api.return_value.get_listeners.call_args.args, (artist,))
            rows = {r["artist"]: r for r in update.read_catalog(self.root)}
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[artist]["lastfm_artist_tags"], ["ambient"])
            self.assertEqual(rows[artist]["lastfm_listeners"], 25)
            self.assertEqual(rows["New artist"]["lastfm_artist_tags"], ["post-rock"])

    def test_listings_stay_live_while_details_use_a_week_of_cache(self):
        listings = ["https://a.bandcamp.com/music", "https://postrocknation.com/page/release-archive?page=2",
                    "https://musicbrainz.org/ws/2/release-group/?query=tag%3Apost-rock",
                    "https://acloserlisten.com/category/rock-post-rock-folk-jazz/feed/",
                    "https://www.reddit.com/r/postrock/wiki/albums/2026.json?raw_json=1"]
        details = ["https://a.bandcamp.com/album/something", "https://api.discogs.com/masters/8",
                   "https://postrocknation.com/bands/50", "https://act.postrocknation.com",
                   "https://postrocknation.com/albums/12/test", "https://itunes.apple.com/search?term=band",
                   update.musicbrainz_date_url([observation()])]
        client = update.HTTPClient(self.cache, daily=True)
        with patch("shutil.which", return_value=None), patch("time.sleep"), \
                patch.object(update, "urlopen", side_effect=lambda *a, **k: io.BytesIO(b"fresh")) as fetch:
            for url in listings:
                self.save(url, "cached", 0)
                self.assertEqual(client.get(url), "fresh", url)
            for url in details:
                self.save(url, "cached", 6)
                self.assertEqual(client.get(url), "cached", url)
            self.assertEqual(fetch.call_count, len(listings))
            self.assertEqual(update.HTTPClient(self.cache, refresh=True, daily=True).get(details[0]), "fresh")
            self.assertEqual(update.HTTPClient(self.cache, offline=True, daily=True).get(listings[0]), "fresh")
            self.assertEqual(fetch.call_count, len(listings) + 1)

    def test_failed_weekly_fetch_retries_without_renewing_old_data(self):
        url = "https://api.discogs.com/releases/1"
        path = self.save(url, "previous", 7)
        stamp = path.stat().st_mtime
        client = update.HTTPClient(self.cache, daily=True)
        with patch("time.sleep"), patch.object(update, "urlopen", side_effect=[
                update.HTTPError(url, 404, "Not Found", {}, None), io.BytesIO(b"recovered")]) as fetch:
            self.assertEqual(client.get(url), "previous")
            self.assertTrue(client.errors)
            self.assertEqual(path.stat().st_mtime, stamp)
            self.assertEqual(update.HTTPClient(self.cache, daily=True).get(url), "recovered")
            self.assertEqual(update.HTTPClient(self.cache, daily=True).get(url), "recovered")
            self.assertEqual(fetch.call_count, 2)
