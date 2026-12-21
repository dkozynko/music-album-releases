"""Extract editions for year-only albums from the official monthly Discogs release XML."""

import argparse
from collections import defaultdict
import csv
from datetime import datetime
from html import unescape
from pathlib import Path
import re
import sys
from xml.etree import ElementTree as ET

import update


REPORT = Path("reports/discogs-editions.csv")
FIELDS = ["snapshot", "id", "artist", "album", "year", "master", "edition", "released", "formats", "matched_by"]


def records(stream):
    """Split only at release boundaries. Verify the root ends before publishing."""
    tail = b""
    while chunk := stream.read(2 ** 20):
        *items, tail = (tail + chunk).split(b"</release>")
        if len(tail) > 32 * 2 ** 20:
            raise ValueError("Unexpected Discogs XML record size")
        for item in items:
            yield item
    if tail.strip() != b"</releases>":
        raise ValueError("Incomplete Discogs release archive")


def extract(stream, albums, snapshot):
    ids, masters, titles = {}, {}, defaultdict(dict)
    for row in albums:
        for key in row["source_ids"]:
            source, _, value = key.partition(":")
            if source == "discogs-release":
                ids[value.encode()] = row["id"]
            if source == "discogs-master":
                masters[value.encode()] = row["id"]
        titles[update.normalized(row["album"])][update.normalized(row["artist"])] = row["id"]

    matches = defaultdict(list)
    total = 0
    for total, data in enumerate(records(stream), 1):
        if total % 1_000_000 == 0:
            print(f"Checked {total:,} editions, matched {len(matches)} albums", flush=True)
        start = data.index(b'<release id="') + len(b'<release id="')
        edition = data[start:data.index(b'"', start)]
        pos = data.find(b"<master_id")
        master = b""
        if pos != -1:
            left = data.index(b">", pos) + 1
            master = data[left:data.index(b"<", left)]
        target = masters.get(master) or ids.get(edition)
        method = "master" if master in masters else "edition"
        if not target:
            left = data.find(b"<title>")
            if left == -1:
                continue
            title = data[left + 7:data.index(b"</title>", left)].decode("utf-8")
            candidates = titles.get(update.normalized(unescape(title)))
            if not candidates:
                continue
        xml = ET.fromstring(data[data.index(b'<release id="'):] + b"</release>")
        if not target:
            artist = "".join(re.sub(r"\s+\(\d+\)$", "", a.findtext("name", "")) + a.findtext("join", "")
                             for a in xml.findall("artists/artist"))
            target = candidates.get(update.normalized(artist))
            if not target:
                continue
            method = "artist + title"
        formats = sorted({item.text for item in xml.findall("formats/format/descriptions/description") if item.text})
        matches[target].append([master.decode(), edition.decode(), xml.findtext("released", ""), " | ".join(formats), method])
    if not total:
        raise ValueError("Empty Discogs archive")
    print(f"Checked {total:,} editions, matched {len(matches)} of {len(albums)} albums")
    for row in albums:
        prefix = [snapshot, row["id"], row["artist"], row["album"], row["year"]]
        for edition in sorted(matches.get(row["id"], [["", "", "", "", "no match"]]), key=lambda v: (v[2], v[1])):
            yield prefix + edition


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, help="Discogs dump date YYYYMMDD")
    args = parser.parse_args()
    datetime.strptime(args.snapshot, "%Y%m%d")
    albums = [r for r in update.read_catalog(Path("releases/post-rock")) if len(r["release_date"]) == 4]
    evidence = list(extract(sys.stdin.buffer, albums, args.snapshot))
    REPORT.parent.mkdir(exist_ok=True)
    with REPORT.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(FIELDS)
        writer.writerows(evidence)


if __name__ == "__main__":
    main()
