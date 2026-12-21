"""Extract editions for year-only albums from the official monthly Discogs release XML."""

import argparse
from collections import defaultdict
import csv
from datetime import datetime
from html import unescape
from pathlib import Path
import re
import sys
import time
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import update


REPORT = Path("reports/discogs-editions.csv")
FIELDS = ["snapshot", "id", "artist", "album", "year", "master", "edition", "released", "formats", "matched_by"]


def download(snapshot):
    """Fetch bounded ranges. A failed transfer can be retried before decompression."""
    url = f"https://data.discogs.com/?download=data%2F{snapshot[:4]}%2Fdiscogs_{snapshot}_releases.xml.gz"
    offset, length = 0, None
    size = 32 * 1024 * 1024
    while length is None or offset < length:
        end = offset + size - 1 if length is None else min(offset + size, length) - 1
        req = Request(url, headers={"User-Agent": update.USER_AGENT, "Range": f"bytes={offset}-{end}"})
        for attempt in range(4):
            try:
                with urlopen(req, timeout=90) as response:
                    header = response.headers.get("Content-Range", "")
                    if not header.startswith(f"bytes {offset}-{end}/"):
                        raise ValueError(f"Discogs returned HTTP {response.status}, unexpected range {header!r} at byte {offset}")
                    total = int(header.split("/")[-1])
                    if length is not None and length != total:
                        raise ValueError("Discogs archive size changed during transfer")
                    data = response.read(size + 1)
                    if len(data) != end - offset + 1:
                        raise OSError(f"Short Discogs transfer at byte {offset}")
                    length = total
                    break
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
        sys.stdout.buffer.write(data)
        offset += len(data)
        if offset == size or offset % (1024 ** 3) == 0:
            print(f"::notice::Streamed {offset:,} / {length:,} compressed bytes", file=sys.stderr, flush=True)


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
            print(f"::notice::Checked {total:,} editions, matched {len(matches)} albums", flush=True)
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
    parser.add_argument("--download", action="store_true", help="Write the compressed XML to standard output")
    parser.add_argument("--snapshot", required=True, help="Discogs dump date YYYYMMDD")
    args = parser.parse_args()
    datetime.strptime(args.snapshot, "%Y%m%d")
    if args.download:
        download(args.snapshot)
        return
    albums = [r for r in update.read_catalog(Path("releases/post-rock")) if len(r["release_date"]) == 4]
    evidence = list(extract(sys.stdin.buffer, albums, args.snapshot))
    REPORT.parent.mkdir(exist_ok=True)
    with REPORT.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(FIELDS)
        writer.writerows(evidence)


if __name__ == "__main__":
    main()
