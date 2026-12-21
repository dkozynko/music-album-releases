import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import discogs_snapshot as snapshot
import update
from test_update import observation


def saved(**overrides):
    row = observation("Glacier", "Far Away", date="2026", added_date="2026-02-01",
                      source_ids=["discogs-master:10", "discogs-release:2"])
    row.update(overrides)
    return update.merge_catalog([row])[0]


def edition(identifier, day, formats="Album", master="10", method="master"):
    return dict(edition=str(identifier), released=day, formats=formats, master=master, matched_by=method)


class FirstEditionTests(unittest.TestCase):
    def test_scans_every_version_and_checks_exact_artist_for_unlinked_records(self):
        xml = b"""<releases>
          <release id="2"><title>Far Away</title><released>2026-04-04</released>
          <master_id is_main_release="true">10</master_id></release>
          <release id="9"><title>Other spelling</title><released>2026-02-03</released>
          <master_id is_main_release="false">10</master_id></release>
          <release id="8"><artists><artist><name>Stranger</name></artist></artists><title>Far Away</title></release>
          <release id="7"><artists><artist><name>Glacier (2)</name></artist></artists><title>Far Away</title>
          <formats><format><descriptions><description>Album</description><description>Repress</description></descriptions></format></formats>
          </release></releases>"""
        rows = [dict(zip(snapshot.FIELDS, item)) for item in snapshot.extract(io.BytesIO(xml), [saved()], "20261201")]
        self.assertEqual({r["edition"] for r in rows}, {"2", "7", "9"})
        self.assertEqual(next(r for r in rows if r["edition"] == "7")["formats"], "Album | Repress")
        self.assertEqual(snapshot.earliest(rows), ("2026-02-03", "9"))
        with self.assertRaises(ValueError):
            list(snapshot.extract(io.BytesIO(xml[:-14]), [saved()], "20261201"))

    def test_main_release_reissue_and_promo_are_not_shortcuts(self):
        examples = [edition(2, "2026-06-02"), edition(3, "2026-05-01"), edition(4, "2026-05-01")]
        for flag in ("Reissue", "Repress", "Remastered", "Promo", "Test Pressing", "Unofficial Release",
                     "EP", "Single", "Compilation", "Advance"):
            self.assertEqual(snapshot.earliest([edition(1, "2026-01-03", "Album | " + flag), *examples]),
                             ("2026-05-01", "3"))
        self.assertEqual(snapshot.earliest([edition(5, "2026-01-32")]), ("", ""))
        self.assertEqual(snapshot.earliest([edition(6, "2026-00-00")]), ("2026", "6"))

    def test_respects_month_precision_and_earlier_year(self):
        dates = [edition(2, "2026-02-21"), edition(1, "2026-01-00"), edition(3, "2026")]
        self.assertEqual(snapshot.earliest(dates), ("2026-01", "1"))
        self.assertEqual(snapshot.earliest(dates + [edition(7, "2025")]), ("2025", "7"))
        self.assertEqual(snapshot.earliest([edition(5, "2026"), edition(1, "2026-11-13")]), ("2026-11-13", "1"))

    def test_publishes_only_same_year_unconflicted_new_dates_and_preserves_added(self):
        row = saved()
        evidence = [edition(3, "2026-01-15"), edition(2, "2026-02-01")]
        decision = snapshot.decide(row, evidence, [])
        self.assertEqual(decision["result"], "use")
        self.assertEqual(decision["date"], "2026-01-15")
        self.assertTrue(snapshot.apply(row, decision, "2026-12-01"))
        self.assertEqual(row["added_date"], "2026-12-01")
        self.assertEqual(row["date_candidates"], ["2026", "2026-01-15"])
        self.assertIn("https://www.discogs.com/release/3", row["source_urls"])
        self.assertFalse(snapshot.apply(row, decision, "2026-12-02"))
        self.assertEqual(row["added_date"], "2026-12-01")
        with tempfile.TemporaryDirectory() as td:
            update.write_catalog(Path(td), [row], [2026])
            again = update.merge_catalog([observation("Glacier", "Far Away", date="2026")], update.read_catalog(Path(td)))
            self.assertEqual(again[0], row)

    def test_report_keeps_conflicts_earlier_editions_and_sourced_corrections_out_of_catalog(self):
        for status, day, prior in [("conflict", "2026-06-22", []), ("reported", "2016-01-01", []),
                                   ("corrected", "2026-06-22", []), ("reported", "2026", []),
                                   ("reported", "2026-06-22", [("2018-05-15", "example")])]:
            row = saved()
            row["date_status"] = status
            before = row.copy()
            decision = snapshot.decide(row, [edition(2, day)], prior)
            self.assertNotEqual(decision["result"], "use")
            self.assertFalse(snapshot.apply(row, decision, "2026-12-03"))
            self.assertEqual(row, before)

    def test_no_match_and_unrelated_edition_cannot_supply_a_date(self):
        row = saved()
        self.assertNotEqual(snapshot.decide(row, [], [])["result"], "use")
        evidence = [edition(5, "2026-03-16", master="20", method="artist + title")]
        self.assertNotEqual(snapshot.decide(row, evidence, [])["result"], "use")

    def test_zero_master_is_not_a_second_master(self):
        evidence = [edition(5, "2026-03-16"), edition(2, "2026-04-04", master="0", method="edition")]
        self.assertEqual(snapshot.decide(saved(), evidence, [])["result"], "use")
        evidence.append(edition(9, "2006-01-02", master="11", method="artist + title"))
        conflict = snapshot.decide(saved(), evidence, [])
        self.assertEqual(conflict["result"], "multiple masters")
        self.assertEqual(conflict["date"], "2006-01-02")

    def test_incomplete_stream_and_missing_report_never_change_catalog(self):
        with self.assertRaises(ValueError):
            list(snapshot.records(io.BytesIO(b'<releases><release id="1">broken')))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            update.write_catalog(root, [saved()], [2026])
            before = (root / "2026.csv").read_bytes()
            with self.assertRaises(FileNotFoundError):
                snapshot.publish(root, root / "missing.csv", root / "report.csv", Mock())
            self.assertEqual(before, (root / "2026.csv").read_bytes())

    def test_report_and_catalog_stay_identical_on_repeat(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            client = Mock()
            client.get.return_value = json.dumps({"count": 1, "release-groups": [{
                "id": "prior", "artist-credit": [{"name": "Older"}], "title": "Another",
                "primary-type": "Album", "first-release-date": "2021-10-12"}]})
            evidence = root / "editions.csv"
            summary = root / "report.csv"
            updated = saved()
            other = saved(artist="Older", album="Another", source_ids=["discogs-release:7"])
            update.write_catalog(root, [updated, other], [2026])
            with evidence.open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(snapshot.FIELDS)
                for row, rid in ((updated, 2), (other, 7)):
                    writer.writerow(["20261201", row["id"], row["artist"], row["album"], 2026,
                                     "10" if rid == 2 else "", rid, "2026-05-01", "Album", "edition"])
            snapshot.publish(root, evidence, summary, client)
            rows = {r["artist"]: r for r in update.read_catalog(root)}
            self.assertEqual(rows["Glacier"]["release_date"], "2026-05-01")
            self.assertEqual(rows["Older"]["release_date"], "2026")
            self.assertIn("earlier MusicBrainz release", summary.read_text())
            before = {f.name: f.read_bytes() for f in root.iterdir()}
            snapshot.publish(root, evidence, summary, client)
            self.assertEqual(before, {f.name: f.read_bytes() for f in root.iterdir()})
