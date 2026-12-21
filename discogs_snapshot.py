"""Extract editions for year-only albums from the official monthly Discogs release XML."""

import argparse
from collections import defaultdict
import csv
from datetime import datetime, timezone
from html import unescape
import io
import json
from pathlib import Path
import re
import sys
import time
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import update


REPORT = Path(".cache/discogs-editions.csv")
SUMMARY = Path("reports/discogs-first-editions.csv")
FIELDS = ["snapshot", "id", "artist", "album", "year", "master", "edition", "released", "formats", "matched_by"]
SKIP = update.NON_ALBUMS | {"repress", "remastered", "promo", "testpressing", "advance",
                            "unofficialrelease", "sampler", "mixed", "partiallyunofficial"}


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
            print(f"Streamed {offset:,} / {length:,} compressed bytes", file=sys.stderr, flush=True)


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


def earliest(editions):
    """Take the first dated original, never the main, oldest ID or upload timestamp."""
    dates = []
    for edition in editions:
        flags = {update.normalized(v) for v in edition["formats"].split("|")}
        if flags & SKIP or not edition["edition"].isdigit():
            continue
        try:
            day = update.normalize_date(edition["released"])
        except ValueError:
            continue
        if day:
            dates.append((day, edition["edition"]))
    if not dates:
        return "", ""
    # A year alone cannot precede a known month within it. Never skip an older year.
    year = min(value[:4] for value, _ in dates)
    dated = [(d, i) for d, i in dates if d.startswith(year) and len(d) > 4]
    return min(dated or dates, key=lambda pair: (pair[0], int(pair[1])))


def decide(row, editions, prior):
    matches = [e for e in editions if e["edition"]]
    known = {key.split(":")[1] for key in row["source_ids"] if key.startswith("discogs-master:")}
    # Discogs uses 0 for an edition with no master. Preserve earlier title
    # matches for review even if the catalog links to a different master.
    masters = {e["master"] for e in matches if e["master"] not in ("", "0")}
    day, edition = earliest(matches)
    linked = any(e["edition"] == edition and e["matched_by"] != "artist + title" for e in matches)
    earlier = min(prior, default=("", ""))
    if not matches:
        result = "no match"
    elif len(masters | known) > 1:
        result = "multiple masters"
    elif not day:
        result = "no dated original"
    elif day[:4] != str(row["year"]):
        result = "different year"
    elif earlier[0] and earlier[0][:4] < day[:4]:
        result = "earlier MusicBrainz release"
    elif len(day) == 4:
        result = "year only"
    elif row["date_status"] != "reported" or (len(row["release_date"]) != 4 and row["release_date"] != day):
        result = "keep " + row["date_status"]
    elif not linked and any(key.startswith("discogs-") for key in row["source_ids"]):
        result = "unlinked edition"
    else:
        result = "use"
    return {"artist": row["artist"], "album": row["album"], "year": row["year"], "date": day,
            "discogs": "https://www.discogs.com/release/" + edition if edition else "",
            "result": result, "editions": len(matches), "earlier_date": earlier[0],
            "musicbrainz": "https://musicbrainz.org/release-group/" + earlier[1] if earlier[1] else "",
            "id": row["id"]}


def apply(row, decision, today):
    if decision["result"] != "use" or row["id"] != decision["id"] or row["date_status"] != "reported":
        return False
    day = update.normalize_date(decision["date"])
    url = decision["discogs"]
    if (row["release_date"] != str(row["year"]) or not day.startswith(row["release_date"] + "-")
            or not re.fullmatch(r"https://www\.discogs\.com/release/[1-9][0-9]*", url)):
        return False
    key = "discogs-release:" + url.rsplit("/", 1)[1]
    row.update(release_date=day, added_date=today, date_candidates=sorted(set(row["date_candidates"] + [day])),
               source_ids=sorted(set(row["source_ids"] + [key])), source_urls=sorted(set(row["source_urls"] + [url])))
    return True


def earlier_releases(rows, client):
    """A later pressing is sometimes the first Discogs entry for an older album."""
    prior = defaultdict(list)
    for start in range(0, len(rows), 12):
        batch = rows[start:start + 12]
        data = json.loads(client.get(update.musicbrainz_date_url(batch)))
        if data["count"] != len(data["release-groups"]):
            raise ValueError("Incomplete MusicBrainz results")
        for g in data["release-groups"]:
            if g.get("primary-type") != "Album" or set(g.get("secondary-types", [])) - {"Soundtrack"}:
                continue
            artist = "".join(c.get("name", c.get("artist", {}).get("name", "")) + c.get("joinphrase", "")
                             for c in g.get("artist-credit", []))
            day = update.normalize_date(g.get("first-release-date"))
            for row in batch:
                if (day and day[:4] < str(row["year"]) and update.date_match_key(artist, g["title"])
                        == update.date_match_key(row["artist"], row["album"])):
                    prior[row["id"]].append((day, g["id"]))
    return prior


def publish(output, evidence, summary, client):
    rows = update.read_catalog(output)
    existing = {r["id"]: r for r in rows}
    previous_dates = {r["id"]: r["release_date"] for r in rows}
    by_id = defaultdict(list)
    with evidence.open(encoding="utf-8", newline="") as stream:
        for item in csv.DictReader(stream):
            if item["id"] in existing:
                row = existing[item["id"]]
                if (update.album_key(item["artist"], item["album"]) != update.album_key(row["artist"], row["album"])
                        or int(item["year"]) != row["year"]):
                    raise ValueError(f"Album identity changed since extraction: {item['id']}")
            by_id[item["id"]].append(item)
    # Keep extraction order when an earlier run has moved albums into dated months.
    targets = [existing[uid] for uid in by_id if uid in existing]
    if not targets:
        return
    prior = earlier_releases(targets, client)
    owners = {key: row["id"] for row in rows for key in row["source_ids"] if key.startswith("discogs-release:")}
    results = []
    today = datetime.now(timezone.utc).date().isoformat()
    changed = 0
    for row in targets:
        group = by_id[row["id"]]
        result = decide(row, group, prior[row["id"]])
        result["snapshot"] = group[0]["snapshot"]
        key = "discogs-release:" + result["discogs"].rsplit("/", 1)[-1]
        if key in owners and owners[key] != row["id"]:
            result["result"] = "edition belongs to another album"
        if apply(row, result, today):
            owners[key] = row["id"]
            changed += 1
        results.append(result)
    data = io.StringIO(newline="")
    writer = csv.DictWriter(data, fieldnames=list(results[0]), lineterminator="\n")
    writer.writeheader()
    for result in results:
        writer.writerow({**result, "result": "updated"} if result["result"] == "use" else result)
    update.atomic_write(summary, data.getvalue())
    if changed:
        update.update_added_dates(rows, previous_dates, today)
        update.write_catalog(output, rows, {r["year"] for r in targets})
    print(f"Discogs: refined {changed} of {len(results)} albums")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--download", action="store_true", help="Write the compressed XML to standard output")
    mode.add_argument("--apply", action="store_true", help="Check the extracted editions and update the calendar")
    parser.add_argument("--snapshot", help="Discogs dump date YYYYMMDD")
    parser.add_argument("--output-dir", type=Path, default=Path("releases/post-rock"))
    parser.add_argument("--editions", type=Path, default=REPORT)
    parser.add_argument("--report", type=Path, default=SUMMARY)
    parser.add_argument("--cache-dir", type=Path, default=Path(".cache/http"))
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    if args.apply:
        publish(args.output_dir, args.editions, args.report, update.HTTPClient(args.cache_dir, args.offline))
        return
    if not args.snapshot:
        parser.error("--snapshot is required to download or extract editions")
    datetime.strptime(args.snapshot, "%Y%m%d")
    if args.download:
        download(args.snapshot)
        return
    albums = [r for r in update.read_catalog(args.output_dir) if len(r["release_date"]) == 4]
    evidence = list(extract(sys.stdin.buffer, albums, args.snapshot))
    args.editions.parent.mkdir(exist_ok=True, parents=True)
    with args.editions.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(FIELDS)
        writer.writerows(evidence)


if __name__ == "__main__":
    main()
