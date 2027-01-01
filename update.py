#!/usr/bin/env python3
"""Update a personal post-rock / post-metal catalog; optional Playwright for Reddit HTML."""

import argparse
import base64
import calendar
import csv
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit, quote
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from cache_policy import fresh, is_metadata
from lastfm import artist_key as lastfm_artist_key, fill_known_artists, listener_count, tag_list as lastfm_tag_list


ROOT = Path(__file__).resolve().parent
USER_AGENT = "music-album-releases/0.1 (https://github.com/dkozynko/music-album-releases)"
TAGS_FIRST_FIELDS = ["id", "year", "artist", "album", "lastfm_artist_tags", "styles", "release_date", "added_date",
                     "date_status", "release_type", "date_candidates", "source_ids", "source_urls", "notes"]
LISTENER_FIELDS = [*TAGS_FIRST_FIELDS[:5], "lastfm_listeners", *TAGS_FIRST_FIELDS[5:]]
FIELDS = [*LISTENER_FIELDS, "artist_location", "location_source", "discogs_countries"]
STYLE_FIRST_FIELDS = TAGS_FIRST_FIELDS.copy()
STYLE_FIRST_FIELDS[4:6] = ["styles", "lastfm_artist_tags"]
PREVIOUS_FIELDS = [field for field in STYLE_FIRST_FIELDS if field != "added_date"]
STYLE_FIELDS = [field for field in PREVIOUS_FIELDS if field != "lastfm_artist_tags"]
LEGACY_FIELDS = [field for field in STYLE_FIELDS if field != "styles"]
LIST_FIELDS = {"styles", "lastfm_artist_tags", "date_candidates", "source_ids", "source_urls", "discogs_countries"}
STATUSES = {"unknown", "reported", "primary", "corrected", "conflict"}
NON_ALBUMS = {"ep", "single", "live", "compilation", "remix", "demo", "reissue", "excluded"}
DISCOGS_STYLES = {"post-rock": "Post Rock", "post-metal": "Post-Metal"}
BANDCAMP_DISCOVERY_DAYS = 90
BANDCAMP_DISCOVERY_ALBUMS = 12
BANDCAMP_SEARCH_DAYS = 30
BANDCAMP_FEED_ITEMS = 20
BANDCAMP_FEED_PLAYERS = 20
PARALLEL_SEARCH = "https://mcp.parallel.ai/mcp?tools=web_search"
PARALLEL_FETCH = "https://mcp.parallel.ai/mcp?tools=web_fetch"


def normalize_date(value):
    """ISO dates with unknown components remain year/month precision."""
    value = str(value or "").strip()
    if not value:
        return ""
    if not re.fullmatch(r"\d{4}(?:-\d{2})?(?:-\d{2})?", value):
        raise ValueError(f"Invalid ISO release date: {value!r}")
    parts = value.split("-")
    year = int(parts[0])
    date(year, 1, 1)
    if len(parts) == 1 or parts[1] == "00":
        if len(parts) == 3 and parts[2] != "00":
            raise ValueError(f"Day without a month: {value!r}")
        return parts[0]
    month = int(parts[1])
    date(year, month, 1)
    if len(parts) == 2 or parts[2] == "00":
        return "-".join(parts[:2])
    date(year, month, int(parts[2]))
    return value


def normalized(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def selected_genres(config):
    values = config.get("genres", ["post-rock"])
    if not isinstance(values, list) or not values or any(not isinstance(v, str) or v not in DISCOGS_STYLES for v in values):
        raise ValueError("genres must be a nonempty list containing post-rock and/or post-metal")
    return tuple(dict.fromkeys(values))


def matches_genres(tags, genres):
    return bool({normalized(tag) for tag in tags} & {normalized(genre) for genre in genres})


RUSSIA = {"russia", "russian federation", "россия", "російська федерація", "росія", "российская федерация"}
RUSSIA_CODES = RUSSIA | {"ru", "rus", "рф", "🇷🇺"}
LOCATION_PRIORITY = {"Reddit": 1, "Post-Rock Nation": 2, "MusicBrainz": 3, "Bandcamp": 4, "Correction": 5}


def russia_evidence(row):
    """Keep the original editions' markets separate from the artist's location."""
    location = row.get("artist_location", "").strip().casefold()
    if location.rsplit(",", 1)[-1].strip() in RUSSIA_CODES:
        return row.get("location_source") or "artist location"
    markets = {v.strip().casefold() for v in string_list(row.get("discogs_countries", []))}
    markets -= {"", "unknown", "worldwide"}
    if markets and markets <= RUSSIA_CODES:
        return "Discogs"
    if location in {"", "unknown", "n/a", "-", "—"}:
        for field in ("styles", "lastfm_artist_tags"):
            if any(tag.strip().casefold() in RUSSIA | {"russian"} for tag in string_list(row.get(field, []))):
                return field
    return ""


def from_russia(row):
    return bool(russia_evidence(row))


def normalize_added_date(value):
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("added_date must be a full ISO date (YYYY-MM-DD)")
    return date.fromisoformat(value).isoformat()


def album_key(artist, album):
    artist_key, title_key = normalized(artist), normalized(album)
    if title_key in {"st", "selftitled"}:
        title_key = artist_key
    return artist_key + ":" + title_key


def string_list(value):
    if isinstance(value, str):
        value = json.loads(value) if value else []
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ValueError("Expected a list of strings")
    return value


def style_list(value):
    labels = {" ".join(html.unescape(v).split()) for v in string_list(value)}
    unique = {}
    for label in sorted(labels, key=lambda v: (v.casefold(), v)):
        if label:
            unique.setdefault(normalized(label) or label.casefold(), label)
    return list(unique.values())


def checked_url(value):
    parts = urlsplit(value)
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password:
        raise ValueError(f"Invalid public source URL: {value!r}")
    return value


def bandcamp_url(value):
    parts = urlsplit(checked_url(value))
    if not parts.hostname.endswith(".bandcamp.com") or parts.port not in {None, 443}:
        raise ValueError(f"Expected a Bandcamp artist/label URL: {value!r}")
    return urlunsplit(("https", parts.hostname, parts.path.rstrip("/"), "", ""))


def prepare(record):
    if not isinstance(record, dict):
        raise ValueError("Each album observation must be an object")
    row = dict(record)
    for field in ("artist", "album"):
        if not isinstance(row.get(field), str) or not row[field].strip():
            raise ValueError(f"An observation needs a nonempty {field}")
        row[field] = html.unescape(row[field]).strip()
    row["release_date"] = normalize_date(row.get("release_date", ""))
    row["added_date"] = normalize_added_date(row.get("added_date", ""))
    row["year"] = int(row.get("year") or row["release_date"][:4])
    date(row["year"], 1, 1)
    row["date_status"] = row.get("date_status", "reported")
    if row["date_status"] not in STATUSES:
        raise ValueError(f"Unknown date status: {row['date_status']}")
    row["release_type"] = str(row.get("release_type", "album")).strip().lower()
    if row["release_type"] not in NON_ALBUMS | {"album"}:
        raise ValueError(f"Unknown release type: {row['release_type']}")
    row["styles"] = style_list(string_list(row.get("styles", [])) + string_list(row.get("tags", [])))
    row["lastfm_artist_tags"] = lastfm_tag_list(row.get("lastfm_artist_tags", []))
    row["lastfm_listeners"] = listener_count(row.get("lastfm_listeners"))
    row["source_ids"] = sorted({v for v in string_list(row.get("source_ids", []))
                                if v.partition(":")[2] and v.partition(":")[2] not in {"0", "null", "None"}})
    row["source_urls"] = sorted({checked_url(v) for v in string_list(row.get("source_urls", []))})
    row["date_candidates"] = sorted({normalize_date(v) for v in string_list(row.get("date_candidates", [])) if v})
    if row["release_date"] and (row["date_status"] != "conflict" or not row["date_candidates"]):
        row["date_candidates"] = sorted(set(row["date_candidates"] + [row["release_date"]]))
    row["notes"] = str(row.get("notes", ""))
    row["artist_location"] = " ".join((row.get("artist_location") or "").split())
    row["location_source"] = (row.get("location_source") or "") if row["artist_location"] else ""
    row["discogs_countries"] = style_list(row.get("discogs_countries", []))
    return row


def validate_corrections(corrections):
    for correction in corrections:
        if "id" in correction or not (correction.get("source_id") or
                                      correction.get("artist") and correction.get("album")):
            raise ValueError("Match corrections with source_id or artist + album; CSV id is read-only")
        for field in ("source_id", "artist", "album", "canonical_artist", "canonical_album", "artist_location"):
            if field in correction and (not isinstance(correction[field], str) or not correction[field].strip()):
                raise ValueError(f"A correction needs a nonempty {field}")
        if "release_type" in correction and str(correction["release_type"]).strip().lower() not in NON_ALBUMS | {"album"}:
            raise ValueError(f"Unknown correction release type: {correction['release_type']}")
        if "exclude" in correction and not isinstance(correction["exclude"], bool):
            raise ValueError("Correction exclude must be true or false")
        if "artist_location" in correction:
            checked_url(correction.get("source_url", ""))
        if "release_date" in correction:
            if not normalize_date(correction["release_date"]):
                raise ValueError("A date correction must provide an original release date")
            checked_url(correction["source_url"])


def matches(row, correction):
    if correction.get("source_id"):
        return correction["source_id"] in row["source_ids"]
    key = album_key(row["artist"], row["album"])
    return key in {
        album_key(correction["artist"], correction["album"]),
        album_key(correction.get("canonical_artist", correction["artist"]),
                  correction.get("canonical_album", correction["album"])),
    }


def apply_corrections(row, corrections):
    for correction in corrections:
        if not matches(row, correction):
            continue
        artist = correction.get("canonical_artist", row["artist"])
        if lastfm_artist_key(artist) != lastfm_artist_key(row["artist"]):
            row["lastfm_artist_tags"] = []
            row["lastfm_listeners"] = None
            row["artist_location"] = row["location_source"] = ""
        row["artist"] = artist
        row["album"] = correction.get("canonical_album", row["album"])
        if "canonical_artist" in correction or "canonical_album" in correction:
            row["_canonical_corrected"] = True
        if "release_date" in correction:
            value = normalize_date(correction["release_date"])
            source = checked_url(correction["source_url"])
            if not value:
                raise ValueError("A date correction must provide an original release date")
            row.update(release_date=value, year=int(value[:4]), date_status="corrected",
                       date_candidates=sorted(set(row["date_candidates"] + [value])))
            row["source_urls"] = sorted(set(row["source_urls"] + [source]))
        if "release_type" in correction:
            row["release_type"] = correction["release_type"].strip().lower()
            row["_type_corrected"] = True
        if correction.get("artist_location"):
            row.update(artist_location=correction["artist_location"], location_source="Correction")
        if correction.get("exclude"):
            row["_excluded"] = True
        if correction.get("note"):
            row["notes"] += "\n" + correction["note"]
    return row


def resolve_dates(rows):
    candidates = sorted({v for r in rows for v in r["date_candidates"] if v})
    pinned = sorted({r["release_date"] for r in rows if r["date_status"] == "corrected" and r["release_date"]})
    active = pinned or candidates
    if not active:
        return "", "unknown", candidates
    # A compatible year/month-only claim adds no disagreement to more precise claims.
    active = [v for v in active if not any(other != v and other.startswith(v) for other in active)]
    longest = max(active, key=len)
    if all(longest.startswith(v) for v in active):
        status = "corrected" if pinned else "primary" if any(r["date_status"] == "primary" for r in rows) else "reported"
        return longest, status, candidates
    shared = []
    for pieces in zip(*(v.split("-") for v in active)):
        if len(set(pieces)) != 1:
            break
        shared.append(pieces[0])
    return "-".join(shared), "conflict", candidates


def reconcile_wiki_tracks(rows):
    """A wiki album cell can link to an unrelated track, even in saved exclusions."""
    confirmed = {
        (album_key(row["artist"], row["album"]), day)
        for row in rows
        if row["release_type"] == "album" and (row.get("_saved") or row.get("bandcamp_track_count", 0) > 1)
        and any(value.startswith("bandcamp:") for value in row["source_ids"])
        for day in row["date_candidates"] if len(day) == 10
    }
    for row in rows:
        if row["release_type"] != "single" or row.get("_type_corrected"):
            continue
        if not any(value.startswith("reddit-wiki:") for value in row["source_ids"]):
            continue
        if (album_key(row["artist"], row["album"]), row["release_date"]) not in confirmed:
            continue
        tracks = [url for url in row["source_urls"] if re.match(r"https?://[\w-]+\.bandcamp\.com/track/", url)]
        if len(tracks) != 1:
            continue
        slug = urlsplit(tracks[0]).path.rstrip("/").split("/")[-1]
        if normalized(slug.removesuffix("-single")) == normalized(row["album"]):
            continue
        row["release_type"] = "album"
        row["source_urls"].remove(tracks[0])


def merge_catalog(observations, existing=(), corrections=(), *, added_on=None):
    validate_corrections(corrections)
    added_on = normalize_added_date(added_on or datetime.now(timezone.utc).date().isoformat())
    saved = [dict(r, _saved=True) for r in existing]
    rows = [apply_corrections(prepare(r), corrections) for r in saved + list(observations)]
    reconcile_wiki_tracks(rows)
    parents = list(range(len(rows)))
    seen = {}

    def find(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    prn_singles = {i for i, row in enumerate(rows) if row["release_type"] == "single" and
                   any(value.startswith("postrocknation:") for value in row["source_ids"])}

    def link_rows(separate_formats=(), isolate_singles=False):
        for i, row in enumerate(rows):
            private_single = isolate_singles and i in prn_singles and i not in separate_formats
            suffix = (":album" if row["release_type"] == "album" else ":nonalbum") if i in separate_formats else ":prn-single" if private_single else ""
            name = "native-single:" + "|".join(v for v in row["source_ids"] if v.startswith("postrocknation:")) if private_single else "name:" + album_key(row["artist"], row["album"]) + suffix
            identities = [name]
            identities += [value + suffix if value.startswith(("reddit-wiki:", "bandcamp-url:")) else value
                           for value in row["source_ids"]]
            if row.get("id"):
                identities.append("saved:" + row["id"])
            for identity in identities:
                if identity in seen:
                    parents[find(i)] = find(seen[identity])
                else:
                    seen[identity] = i

    link_rows()
    tentative = {}
    for i in range(len(rows)):
        tentative.setdefault(find(i), []).append(i)
    separate = set()
    for indices in tentative.values():
        formats = {}
        for i in indices:
            for value in rows[i]["source_ids"]:
                provider = value.partition(":")[0]
                if provider in {"postrocknation", "sputnikmusic", "bandcamp", "musicbrainz"}:
                    bins = formats.setdefault(provider, [set(), set()])
                    bins[rows[i]["release_type"] != "album"].add(value)
        # Distinct native release IDs can prove that an album and its title-track
        # single are separate releases. Synthetic wiki/URL keys must respect that.
        if any(albums and other and albums.isdisjoint(other) for albums, other in formats.values()):
            separate.update(indices)
    if separate or prn_singles:
        parents[:] = range(len(rows))
        seen.clear()
        # PRN's single object can be an album's title track. It can reclassify a
        # saved native PRN ID, but its name alone must not erase another album.
        link_rows(separate, isolate_singles=True)
    grouped = {}
    for i, row in enumerate(rows):
        grouped.setdefault(find(i), []).append(row)
    output = []
    reserved_ids = {row["id"] for row in rows if row.get("id")}
    assigned_ids = set()
    ranks = {"corrected": 4, "primary": 3, "conflict": 2, "reported": 1, "unknown": 0}
    for group in grouped.values():
        corrected_types = {r["release_type"] for r in group if r.get("_type_corrected")}
        types = corrected_types or {r["release_type"] for r in group}
        if any(r.get("_excluded") for r in group) or types.intersection(NON_ALBUMS):
            continue
        preferred = min(group, key=lambda r: (not r.get("_canonical_corrected", False), -ranks[r["date_status"]],
                        normalized(r["album"]) in {"st", "selftitled"},
                        r["artist"].isupper(), r["artist"].casefold(), r["artist"], r["album"].casefold(), r["album"]))
        value, status, candidates = resolve_dates(group)
        notes = {line.strip() for r in group for line in r["notes"].splitlines()
                 if line.strip() and not line.startswith(("Date conflict: ", "Other dates: "))}
        if status == "conflict":
            notes.add("Date conflict: " + " / ".join(candidates))
        elif status == "corrected" and any(not (v.startswith(value) or value.startswith(v)) for v in candidates):
            notes.add("Other dates: " + " / ".join(candidates))
        saved_ids = sorted({r["id"] for r in group if r.get("id")})
        identifier = saved_ids[0] if saved_ids else "pr_" + hashlib.sha256(album_key(preferred["artist"], preferred["album"]).encode()).hexdigest()[:16]
        suffix = 0
        while not saved_ids and identifier in reserved_ids | assigned_ids:
            suffix += 1
            key = album_key(preferred["artist"], preferred["album"]) + "\0" + str(suffix)
            identifier = "pr_" + hashlib.sha256(key.encode()).hexdigest()[:16]
        assigned_ids.add(identifier)
        lastfm_artist = lastfm_artist_key(preferred["artist"])
        artist_rows = [r for r in group if lastfm_artist_key(r["artist"]) == lastfm_artist]
        location = max((r for r in artist_rows if r["artist_location"]), default=None,
                       key=lambda r: (LOCATION_PRIORITY.get(r["location_source"], 0), not r.get("_saved")))
        output.append({
            "id": identifier, "year": int(value[:4]) if value else preferred["year"],
            "artist": preferred["artist"], "album": preferred["album"],
            "artist_location": location["artist_location"] if location else "",
            "location_source": location["location_source"] if location else "",
            "discogs_countries": style_list([v for r in group for v in r["discogs_countries"]]),
            "styles": style_list([v for r in group for v in r["styles"]]),
            "lastfm_artist_tags": lastfm_tag_list([v for r in artist_rows for v in r["lastfm_artist_tags"]]),
            "lastfm_listeners": next((r["lastfm_listeners"] for r in reversed(artist_rows)
                                      if r["lastfm_listeners"] is not None), None),
            "release_date": value, "date_status": status, "release_type": "album",
            "added_date": min((r["added_date"] for r in group if r["added_date"]),
                              default="" if any(r.get("_saved") for r in group) else added_on),
            "date_candidates": candidates,
            "source_ids": sorted({v for r in group for v in r["source_ids"]}),
            "source_urls": sorted({v for r in group for v in r["source_urls"]}),
            "notes": "\n".join(sorted(notes)),
        })
    fill_known_artists(output)
    return sorted(output, key=lambda r: (r["year"], r["release_date"] or "9999", r["artist"].casefold(), r["album"].casefold(), r["id"]))


def reconcile_bandcamp_references(observations, existing, corrections=()):
    """Reject cross-artist community links; split only fully refreshed false aliases."""
    fresh = [prepare(row) for row in observations]
    views = [apply_corrections(prepare(row), corrections) for row in fresh]
    by_id, bandcamp = {}, {}
    for raw, row in zip(fresh, views):
        for source_id in row["source_ids"]:
            by_id.setdefault(source_id, []).append(row)
        if any(re.fullmatch(r"bandcamp:[1-9]\d*", value) for value in row["source_ids"]):
            for value in row["source_ids"]:
                if value.startswith("bandcamp-url:"):
                    bandcamp[value] = (raw, row)
    mismatches = []
    for raw, row in zip(fresh, views):
        artist_alias = any("canonical_artist" in correction and matches(row, correction) for correction in corrections)
        if artist_alias or any(re.fullmatch(r"bandcamp:[1-9]\d*", v) for v in row["source_ids"]):
            continue
        for source_id in list(row["source_ids"]):
            pair = bandcamp.get(source_id)
            if pair and normalized(row["artist"]) != normalized(pair[1]["artist"]):
                primary_raw, primary = pair
                other_ids = set(row["source_ids"]) - {source_id}
                mismatches.append((source_id, other_ids, primary_raw, primary))
                url = source_id.removeprefix("bandcamp-url:")
                for target in (raw, row):
                    target["source_ids"].remove(source_id)
                    target["source_urls"] = [value for value in target["source_urls"] if value != url]
                    target["notes"] += "\nIgnored a Bandcamp link to a different artist: " + url
    retained = []
    for original in existing:
        old = apply_corrections(prepare(original), corrections)
        old_ids = set(old["source_ids"])
        for source_id, other_ids, primary_raw, primary in mismatches:
            if (source_id not in old_ids or not old_ids.intersection(other_ids) or
                    normalized(old["artist"]) != normalized(primary["artist"]) or
                    not all(value in by_id for value in old_ids)):
                continue
            claims = [row for value in old_ids for row in by_id[value]]
            dates = {value for row in claims for value in row["date_candidates"]}
            styles = {normalized(value) for row in claims for value in row["styles"]}
            urls = {value for row in claims for value in row["source_urls"]}
            if (not set(old["date_candidates"]).issubset(dates) or
                    not {normalized(v) for v in old["styles"]}.issubset(styles) or
                    not set(old["source_urls"]).issubset(urls)):
                continue
            replacement = dict(primary_raw, id=old["id"], added_date=old["added_date"])
            notes = [line for line in old["notes"].splitlines() if not line.startswith(("Date conflict: ", "Other dates: "))]
            replacement["notes"] = "\n".join(notes + [primary_raw["notes"], "Previously combined with a different artist through a community Bandcamp link."])
            retained.append(replacement)
            break
        else:
            retained.append(original)
    return fresh, retained


class BandcampPage(HTMLParser):
    def __init__(self, document):
        super().__init__(convert_charrefs=True)
        self.data = None
        self.client_items = []
        self.links = []
        self.tags = []
        self.owner = self.location = ""
        self.in_location = False
        self.is_catalog = False
        self._tag = False
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "data-tralbum" in attrs:
            self.data = json.loads(attrs["data-tralbum"])
        if (attrs.get("data-band") or "").lstrip().startswith("{"):
            band = json.loads(attrs["data-band"])
            if isinstance(band, dict):
                self.owner = band.get("name") or ""
        if tag == "span" and "location" in (attrs.get("class") or "").split():
            self.in_location = True
        if "data-client-items" in attrs:
            items = json.loads(attrs["data-client-items"])
            if not isinstance(items, list):
                raise ValueError("Unexpected Bandcamp catalog structure")
            self.client_items.extend(items)
            self.is_catalog = True
        if attrs.get("id") == "music-grid":
            self.is_catalog = True
        if tag == "a":
            self._tag = "tag" in attrs.get("class", "").split()
            if "/album/" in attrs.get("href", ""):
                self.links.append(attrs["href"])

    def handle_data(self, data):
        if self.in_location and data.strip():
            self.location = data.strip()
        if self._tag and data.strip():
            self.tags.append(data.strip())

    def handle_endtag(self, tag):
        if tag == "span":
            self.in_location = False
        if tag == "a":
            self._tag = False


def parse_bandcamp_catalog(document, url, *, limit=None):
    page = BandcampPage(document)
    if not page.is_catalog:
        # Bandcamp redirects a one-album artist's /music page straight to that album.
        data = page.data or {}
        if data.get("current", {}).get("type") == "album" and data.get("url"):
            candidate = bandcamp_url(data["url"])
            if urlsplit(candidate).hostname == urlsplit(url).hostname and urlsplit(candidate).path.startswith("/album/"):
                return [candidate]
        raise ValueError("Bandcamp catalog markup missing (possibly a challenge/error page)")
    links = page.links + [item["page_url"] for item in page.client_items
                          if item.get("type") == "album" and item.get("page_url")]
    output = {}
    for link in links:
        try:
            candidate = bandcamp_url(urljoin(url, link))
        except ValueError:
            continue
        if urlsplit(candidate).path.startswith("/album/"):
            output[candidate] = None
    if limit is not None:
        return list(output)[:limit]
    return sorted(output)


def parse_bandcamp_album(document, url):
    page = BandcampPage(document)
    data = page.data or {}
    current = data.get("current", {})
    if not current or current.get("type") != "album":
        raise ValueError("Bandcamp album data missing (not an album or an access challenge)")
    raw_date = current.get("release_date") or data.get("album_release_date")
    value = parsedate_to_datetime(raw_date).date().isoformat() if raw_date else ""
    title = current["title"]
    kind = "album"
    tags = {normalized(t) for t in page.tags}
    if data.get("trackinfo") == [] and value and value <= date.today().isoformat():
        kind = "excluded"
    elif re.search(r"(?:^|\s|[([])e\.?p\.?(?:$|\s|[)\]])", title, re.I) or "ep" in tags:
        kind = "ep"
    elif (re.search(r"\blive\s*(?:@|at\b|in\b|from\b)", title, re.I) or "livealbum" in tags or
          re.match(r"\s*live set\b", current.get("about") or "", re.I)):
        kind = "live"
    elif re.search(r"\bdemos?\b", title, re.I) or tags & {"demo", "demos"}:
        kind = "demo"
    elif "compilation" in tags or normalized(current.get("artist") or data.get("artist", "")) in {"various", "variousartists"}:
        kind = "compilation"
    artist = current.get("artist") or data.get("artist")
    location = page.location if artist and normalized(page.owner) == normalized(artist) else ""
    return {
        "artist": artist, "album": title,
        "artist_location": location, "location_source": "Bandcamp" if location else "",
        "year": int(value[:4]) if value else None,
        "release_date": value, "date_status": "primary" if value else "unknown",
        "bandcamp_track_count": len(data.get("trackinfo") or []),
        "release_type": kind, "source_ids": [f"bandcamp:{current['id']}", "bandcamp-url:" + bandcamp_url(url)],
        "source_urls": [bandcamp_url(url)], "notes": "", "tags": page.tags, "styles": style_list(page.tags),
    }


class BandcampReviewLinks(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.albums = set()
        self.catalogs = set()
        self.players = {}
        self.feed(document)
        self.close()

    def handle_starttag(self, tag, attributes):
        if tag not in {"a", "iframe"}:
            return
        link = dict(attributes).get("href" if tag == "a" else "src")
        if not link or not link.startswith(("https://", "http://", "//")):
            return
        url = urljoin("https://bandcamp.com/", link)
        try:
            parts = urlsplit(checked_url(url))
            if tag == "iframe":
                if (parts.hostname == "bandcamp.com" and parts.port in {443, None}
                        and parts.path.startswith("/EmbeddedPlayer/")
                        and re.search(r"/(?:album|track)=\d+(?:/|$)", parts.path)):
                    player = urlunsplit(("https", "bandcamp.com", parts.path, "", ""))
                    self.players[player] = None
                return
            candidate = bandcamp_url(url)
        except ValueError:
            return
        if parts.path.startswith("/album/"):
            self.albums.add(candidate)
        elif parts.path in {"", "/", "/music", "/music/"} or parts.path.startswith("/track/"):
            self.catalogs.add(urljoin(candidate, "/music"))


def collect_bandcamp_review_links(feed_urls, client, warnings):
    albums, catalogs, players = set(), set(), {}
    for url in feed_urls:
        try:
            channel = ElementTree.fromstring(client.get(url)).find("channel")
            if channel is None:
                raise ValueError("expected an RSS channel")
        except (ElementTree.ParseError, ValueError, OSError) as error:
            warnings.append(f"Bandcamp review feed {url}: {error}")
            continue
        for item in channel.findall("item")[:BANDCAMP_FEED_ITEMS]:
            body = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or item.findtext("description", "")
            links = BandcampReviewLinks(body)
            albums.update(links.albums)
            catalogs.update(links.catalogs)
            players.update(links.players)
    for url in list(players)[:BANDCAMP_FEED_PLAYERS]:
        try:
            links = BandcampReviewLinks(client.get(url))
        except (ValueError, OSError) as error:
            warnings.append(f"Bandcamp review player {url}: {error}")
            continue
        albums.update(links.albums)
        catalogs.update(links.catalogs)
    return albums, catalogs


def parse_musicbrainz(payload, year=None, genres=("post-rock",)):
    if not isinstance(payload, dict) or not isinstance(payload.get("release-groups"), list):
        raise ValueError("MusicBrainz release-group response has an unexpected structure")
    output = []
    for group in payload["release-groups"]:
        if not matches_genres((t["name"] for t in group.get("tags", [])), genres):
            continue
        primary = str(group.get("primary-type", "")).lower()
        secondary = {str(v).lower() for v in group.get("secondary-types", [])} - {"soundtrack"}
        # Keep explicit exclusions until the merge so an existing album can be reclassified.
        kind = "album" if primary == "album" else primary if primary in NON_ALBUMS else "excluded"
        if secondary:
            kind = next(iter(sorted(secondary & NON_ALBUMS)), "excluded")
        value = normalize_date(group.get("first-release-date", ""))
        artist = "".join(c.get("name", c.get("artist", {}).get("name", "")) + c.get("joinphrase", "")
                         for c in group.get("artist-credit", [])).strip()
        credits = group.get("artist-credit", [])
        country = credits[0].get("artist", {}).get("country") if len(credits) == 1 else ""
        output.append({
            "artist": artist, "album": group["title"], "year": int(value[:4]) if value else year,
            "artist_location": country or "", "location_source": "MusicBrainz" if country else "",
            "release_date": value, "date_status": "reported" if value else "unknown", "release_type": kind,
            "styles": style_list([tag["name"] for tag in group.get("tags", [])]),
            "source_ids": ["musicbrainz:" + group["id"]],
            "source_urls": ["https://musicbrainz.org/release-group/" + group["id"]], "notes": "",
        })
    return output


def musicbrainz_date_url(rows):
    def quoted(value):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    terms = [f'(artist:{quoted(r["artist"])} AND releasegroup:{quoted(r["album"])})' for r in rows]
    return "https://musicbrainz.org/ws/2/release-group/?" + urlencode(
        {"query": " OR ".join(terms), "fmt": "json", "limit": 100})


def date_match_key(artist, album):
    # Store credits vary in accent marks and in how collaborating acts are joined.
    artist = re.sub(r"\s+and\s+", " & ", artist, flags=re.I)
    return tuple("".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if c.isalnum())
                 for text in (artist, album))


def apple_album_date(row, client):
    query = urlencode({"term": row["artist"] + " " + row["album"], "entity": "album", "limit": 10})
    payload = json.loads(client.get("https://itunes.apple.com/search?" + query))
    if not isinstance(payload["results"], list) or not all(isinstance(item, dict) for item in payload["results"]):
        raise ValueError("Invalid Apple Music search response")
    key = date_match_key(row["artist"], row["album"])
    matches = [item for item in payload["results"] if item.get("collectionType") == "Album"
               and date_match_key(item["artistName"], item["collectionName"]) == key]
    if len(matches) != 1 or matches[0].get("trackCount", 0) < 2:
        return None
    item = matches[0]
    identifier = str(item["collectionId"])
    link = urlsplit(item["collectionViewUrl"])
    if not identifier.isdigit() or link.hostname != "music.apple.com" or not link.path.endswith("/" + identifier):
        raise ValueError("Unexpected Apple Music album link")
    day = normalize_date(item["releaseDate"].split("T")[0])
    return day, "apple-music:" + identifier, "https://music.apple.com" + link.path


def lookup_date(row, groups, client):
    key = date_match_key(row["artist"], row["album"])
    if not all(key):
        return None
    matches = []
    for group in groups:
        artist = "".join(c.get("name", c.get("artist", {}).get("name", "")) + c.get("joinphrase", "")
                         for c in group.get("artist-credit", []))
        if artist and date_match_key(artist, group["title"]) == key:
            matches.append(group)
    if not matches:
        return apple_album_date(row, client)
    # An ambiguous match or an earlier original is not permission to use a store reissue.
    albums = [g for g in matches if g.get("primary-type") == "Album"
              and not set(g.get("secondary-types", [])) - {"Soundtrack"}]
    if len(albums) != 1:
        return None
    group = albums[0]
    day = normalize_date(group.get("first-release-date"))
    if not day or day == str(row["year"]):
        return apple_album_date(row, client)
    identifier = group["id"]
    if not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", identifier):
        raise ValueError("Invalid MusicBrainz release group ID")
    return day, "musicbrainz:" + identifier, "https://musicbrainz.org/release-group/" + identifier


def refine_dates(rows, years, client):
    """Look up already identified albums independently of source genre tags."""
    pending = [r for r in rows if r["year"] in years and len(r["release_date"]) <= 4
               and r["date_status"] in {"reported", "unknown"} and not from_russia(r)]
    owners = {key: r["id"] for r in rows for key in r["source_ids"]}
    errors = []
    changed = 0
    for start in range(0, len(pending), 12):
        batch = pending[start:start + 12]
        try:
            result = json.loads(client.get(musicbrainz_date_url(batch)))
            groups = result["release-groups"]
            if not isinstance(groups, list) or result["count"] != len(groups) or not all(isinstance(g, dict) for g in groups):
                raise ValueError("Incomplete MusicBrainz date search")
        except (ValueError, KeyError, TypeError, OSError) as exc:
            errors.append(f"MusicBrainz dates, batch {start // 12 + 1}: {exc}")
            continue
        for row in batch:
            try:
                match = lookup_date(row, groups, client)
                if not match:
                    continue
                day, key, url = match
                if not day.startswith(str(row["year"]) + "-") or owners.get(key, row["id"]) != row["id"]:
                    continue
                owners[key] = row["id"]
                row.update(release_date=day, date_status="reported")
                row["date_candidates"] = sorted(set(row["date_candidates"] + [day]))
                row["source_ids"] = sorted(set(row["source_ids"] + [key]))
                row["source_urls"] = sorted(set(row["source_urls"] + [url]))
                changed += 1
            except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
                errors.append(f"Date lookup for {row['artist']} — {row['album']}: {exc}")
    print(f"Release dates: refined {changed} of {len(pending)} albums", flush=True)
    return errors


def update_added_dates(rows, previous, today):
    """Surface newly dated albums once, when they enter a month of the calendar."""
    for row in rows:
        old = previous.get(row["id"])
        if old is not None and len(old) <= 4 and len(row["release_date"]) > 4 and row["date_status"] != "conflict":
            row["added_date"] = today
    rows.sort(key=lambda r: (r["year"], r["release_date"] or "9999", r["artist"].casefold(), r["album"].casefold(), r["id"]))


def discogs_formats(payload):
    values = list(payload.get("format", []))
    for item in payload.get("formats", []):
        values += [item["name"]] + item.get("descriptions", [])
    return {normalized(value) for value in values}


def discogs_non_album(payload):
    kinds = discogs_formats(payload)
    title = payload.get("title", "")
    return bool(kinds & {"ep", "single", "compilation", "mixed", "unofficialrelease", "demo", "remix", "live"} or
                any(normalized(v.get("name", "")) in {"various", "variousartists"} for v in payload.get("artists", [])) or
                re.search(r"\blive\s*(?:$|@|at\b|in\b|from\b|session\b)|\(live\)|"
                          r"(?:^|[\s([])e\.?p\.?(?:\d+|$|[\s)\]])|\b(?:demos|remixes)\b", title, re.I))


def discogs_countries(editions):
    return style_list([item["country"] for item in editions if item.get("country")
                       and not discogs_formats(item) & {"reissue", "repress", "remastered", "unofficialrelease"}])


def discogs_observation(payload, value, identifiers, url):
    credits = []
    for item in payload["artists"]:
        name = re.sub(r"\s+\(\d+\)$", "", item["name"]).strip()
        join = item.get("join", "").strip()
        credits.append(name + (" " + join + " " if join else " "))
    return prepare({"artist": "".join(credits).strip(), "album": payload["title"],
                    "release_date": value, "year": int(value[:4]), "date_status": "reported",
                    "release_type": "album", "styles": payload.get("styles") or [],
                    "discogs_countries": discogs_countries([payload]),
                    "source_ids": identifiers, "source_urls": [url], "notes": ""})


def parse_discogs_master(payload, year, release_ids=()):
    original_year = int(payload["year"])
    if not 1 <= original_year <= 9999 or int(payload["id"]) <= 0:
        raise ValueError("Discogs master has no valid original year or identifier")
    if original_year != year or discogs_non_album(payload):
        return None
    identifier = int(payload["id"])
    ids = [f"discogs-master:{identifier}"] + [f"discogs-release:{v}" for v in release_ids if int(v) > 0]
    # A main release is a representative edition, not evidence of the first day.
    return discogs_observation(payload, str(original_year), ids, f"https://www.discogs.com/master/{identifier}")


def parse_discogs_release(payload, year, genres=("post-rock",)):
    kinds = discogs_formats(payload)
    if "album" not in kinds or kinds & {"reissue", "repress", "remastered"} or discogs_non_album(payload):
        return None
    if not matches_genres(payload.get("styles", []), genres):
        return None
    value = normalize_date(payload.get("released") or payload.get("year"))
    if not value or int(value[:4]) != year:
        return None
    identifier = int(payload["id"])
    if identifier <= 0:
        raise ValueError("Discogs release has no valid identifier")
    return discogs_observation(payload, value, [f"discogs-release:{identifier}"],
                               f"https://www.discogs.com/release/{identifier}")


class DiscogsAuthenticationError(ValueError):
    """One rejected credential affects all Discogs endpoints and years."""


def collect_discogs(client, years, genres=("post-rock",)):
    rows, errors = [], []
    for year in sorted(years):
        releases = {}
        for genre in genres:
            seen, page, pages = set(), 1, 1
            while page <= pages:
                try:
                    query = urlencode({"type": "release", "style": DISCOGS_STYLES[genre], "format": "Album",
                                       "year": year, "per_page": 100, "page": page})
                    payload = json.loads(client.get("https://api.discogs.com/database/search?" + query))
                    results, pagination = payload["results"], payload["pagination"]
                    if not isinstance(results, list) or int(pagination["page"]) != page:
                        raise ValueError("Unexpected Discogs search page structure")
                    pages = int(pagination["pages"])
                    ids = {int(item["id"]) for item in results}
                    if ids and min(ids) <= 0 or page > 1 and not ids.difference(seen) or not results and int(pagination["items"]):
                        raise ValueError("Discogs pagination did not advance")
                    seen.update(ids)
                    for item in results:
                        if item.get("type") != "release" or str(item.get("year")) != str(year):
                            continue
                        if not matches_genres(item.get("style", []), genres):
                            continue
                        if "album" in discogs_formats(item) and not discogs_non_album(item):
                            old = releases.get(int(item["id"]), {})
                            item["style"] = style_list(old.get("style", []) + item.get("style", []))
                            releases[int(item["id"])] = item
                    items, per_page = int(pagination["items"]), int(pagination["per_page"])
                    if items < 0 or per_page <= 0 or pages < 0:
                        raise ValueError("Invalid Discogs pagination metadata")
                    expected_pages = (items + per_page - 1) // per_page
                    if items and (pages != expected_pages or page > pages) or not items and (results or pages not in {0, 1}):
                        raise ValueError("Inconsistent Discogs pagination; source may be incomplete")
                    if page == 1 or page % 5 == 0 or page == pages:
                        print(f"Discogs {year} {genre}: search page {page}/{pages}, {len(releases)} candidate editions", file=sys.stderr, flush=True)
                    page += 1
                except DiscogsAuthenticationError as error:
                    return rows, errors + [str(error)]
                except (ValueError, KeyError, TypeError) as error:
                    errors.append(f"Discogs {year} {genre} search page {page}: {error}")
                    break
        masters, standalone = {}, []
        for identifier, item in releases.items():
            try:
                master_id = int(item.get("master_id") or 0)
                if master_id < 0:
                    raise ValueError("Negative master identifier")
                if master_id > 0:
                    masters.setdefault(master_id, set()).add(identifier)
                else:
                    standalone.append(identifier)
            except (ValueError, TypeError) as error:
                errors.append(f"Discogs {year} release {identifier} master association: {error}")
        for index, identifier in enumerate(sorted(standalone), 1):
            try:
                payload = json.loads(client.get(f"https://api.discogs.com/releases/{identifier}"))
                if int(payload["id"]) != identifier:
                    raise ValueError("Discogs returned a different release")
                master_id = int(payload.get("master_id") or 0)
                if master_id < 0:
                    raise ValueError("Negative master identifier")
                if payload.get("country"):
                    releases[identifier]["country"] = payload["country"]
                releases[identifier]["format"] = list(discogs_formats(releases[identifier]) | discogs_formats(payload))
                if master_id > 0:
                    releases[identifier]["style"] = style_list(releases[identifier].get("style", []) + (payload.get("styles") or []))
                    masters.setdefault(master_id, set()).add(identifier)
                else:
                    row = parse_discogs_release(payload, year, genres)
                    if row:
                        row["discogs_countries"] = discogs_countries([releases[identifier]])
                        row["styles"] = style_list(row["styles"] + releases[identifier].get("style", []))
                        rows.append(row)
            except DiscogsAuthenticationError as error:
                return rows, errors + [str(error)]
            except (ValueError, KeyError, TypeError) as error:
                errors.append(f"Discogs {year} release {identifier}: {error}")
            if index % 25 == 0:
                print(f"Discogs {year}: checked {index}/{len(standalone)} masterless releases", file=sys.stderr, flush=True)
        for index, (identifier, editions) in enumerate(sorted(masters.items()), 1):
            try:
                payload = json.loads(client.get(f"https://api.discogs.com/masters/{identifier}"))
                if int(payload["id"]) != identifier:
                    raise ValueError("Discogs returned a different master")
                row = parse_discogs_master(payload, year, sorted(editions))
                if row:
                    row["discogs_countries"] = discogs_countries(releases[rid] for rid in editions)
                    row["styles"] = style_list(row["styles"] + [v for rid in editions for v in releases[rid].get("style", [])])
                    rows.append(row)
            except DiscogsAuthenticationError as error:
                return rows, errors + [str(error)]
            except (ValueError, KeyError, TypeError) as error:
                errors.append(f"Discogs {year} master {identifier}: {error}")
            if index % 25 == 0:
                print(f"Discogs {year}: checked {index}/{len(masters)} masters", file=sys.stderr, flush=True)
    return rows, errors


class WikiTables(HTMLParser):
    """Read actual cells and anchors, including nested formatting and literal pipes."""
    def __init__(self, document):
        super().__init__(convert_charrefs=True)
        self.tables, self.table, self.row, self.cell = [], [], [], None
        self.depth = 0
        self.anchor = None
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "table":
            self.depth += 1
            if self.depth == 1:
                self.table = []
        if self.depth != 1:
            return
        if tag == "tr":
            self.row = []
        elif tag in {"th", "td"}:
            self.cell = {"text": [], "links": []}
        elif tag == "a" and self.cell is not None:
            self.anchor = (attrs.get("href", ""), len(self.cell["text"]))
        elif tag == "br" and self.cell is not None:
            self.cell["text"].append(" ")

    def handle_data(self, value):
        if self.depth == 1 and self.cell is not None:
            self.cell["text"].append(value)

    def handle_endtag(self, tag):
        if self.depth == 1:
            if tag == "a" and self.anchor is not None and self.cell is not None:
                url, start = self.anchor
                self.cell["links"].append((url, "".join(self.cell["text"][start:]).strip()))
                self.anchor = None
            elif tag in {"th", "td"} and self.cell is not None:
                self.cell["text"] = " ".join("".join(self.cell["text"]).split())
                self.row.append(self.cell)
                self.cell = None
            elif tag == "tr" and self.row:
                self.table.append(self.row)
            elif tag == "table":
                self.tables.append(self.table)
        if tag == "table":
            self.depth = max(0, self.depth - 1)


def reddit_date(raw, year):
    raw = " ".join(raw.split())
    if re.fullmatch(r"\d{4}(?:-\d{2}){0,2}", raw):
        value = normalize_date(raw)
    else:
        months = {name.casefold(): i for i in range(1, 13)
                  for name in (calendar.month_name[i], calendar.month_abbr[i])}
        exact = re.fullmatch(r"([A-Za-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", raw, re.I)
        if exact and exact[1].casefold() in months:
            value = normalize_date(f"{int(exact[3] or year):04d}-{months[exact[1].casefold()]:02d}-{int(exact[2]):02d}")
        else:
            known = {months[word.casefold()] for word in re.findall(r"[A-Za-z]+", raw) if word.casefold() in months}
            stated_years = {int(v) for v in re.findall(r"\b\d{4}\b", raw)}
            if stated_years and stated_years != {year}:
                raise ValueError(f"Reddit date outside requested year {year}: {raw!r}")
            value = f"{year:04d}-{next(iter(known)):02d}" if len(known) == 1 else str(year)
    if int(value[:4]) != year:
        raise ValueError(f"Reddit date outside requested year {year}: {raw!r}")
    return value


def parse_reddit(payload, year, warnings=None):
    if not isinstance(payload, dict) or payload.get("kind") != "wikipage" or not isinstance(payload.get("data"), dict):
        raise ValueError("Reddit returned no wiki page (authentication or API access may be required)")
    document = payload["data"].get("content_html")
    if not isinstance(document, str) or not document.strip():
        raise ValueError("Reddit wiki content_html is missing")
    if not re.search(r"<table\b", document, re.I):
        document = html.unescape(document)
    wiki_url = f"https://www.reddit.com/r/postrock/wiki/albums/{year}/"
    rows, found_table = [], False
    for table in WikiTables(document).tables:
        if not table or len(table[0]) < 3:
            continue
        header = [normalized(c["text"]) for c in table[0][:3]]
        if header[0] != "releasedate" or header[1] not in {"band", "artist"} or not header[2].startswith("album"):
            continue
        found_table = True
        location_col = next((i for i, c in enumerate(table[0])
                             if normalized(c["text"]) in {"hailsfrom", "country", "origin", "location"}), None)
        for number, cells in enumerate(table[1:], 1):
            if not any(c["text"] for c in cells):
                continue
            if len(cells) < 3 or not cells[1]["text"] or not cells[2]["text"]:
                if warnings is None:
                    raise ValueError("Malformed Reddit album table row")
                warnings.append(f"Reddit {year} row {number}: missing artist or album")
                continue
            raw_date, artist, album_cell = cells[0]["text"], cells[1]["text"], cells[2]
            try:
                urls = [checked_url(urljoin(wiki_url, url)) for url, _ in album_cell["links"] if url]
                value = reddit_date(raw_date, year)
            except ValueError as error:
                if warnings is None:
                    raise
                warnings.append(f"Reddit {year} row {number} ({artist}): {error}")
                continue
            album = next((label for _, label in album_cell["links"] if label), album_cell["text"])
            kind, markers = "album", album_cell["text"]
            annotation_pattern = r"\((?:\d{4}\s+)?(single|ep|live|compilation|demos?|remix(?:es)?|reissue|re-release|remastered)\)"
            annotation = re.search(annotation_pattern, markers, re.I)
            if annotation:
                label = annotation[1].lower()
                kind = {"demos": "demo", "remixes": "remix", "re-release": "reissue", "remastered": "reissue"}.get(label, label)
            elif urls and all("/track/" in u for u in urls):
                kind = "single"
            elif re.search(r"(?:^|[\s([])e\.?p\.?(?:\d+|$|[\s)\]])", markers, re.I):
                kind = "ep"
            elif re.search(r"\blive\s*(?:$|@|at\b|in\b|from\b|session\b|ritual\b)", markers, re.I):
                kind = "live"
            elif re.search(r"\breissues?\b|\bre-?releases?\b|\bremaster(?:ed)?\b", markers, re.I):
                kind = "reissue"
            elif re.search(r"\bcompilation\b", markers, re.I) or normalized(artist) in {"various", "variousartists"}:
                kind = "compilation"
            elif re.fullmatch(r"demos?", markers, re.I) or re.search(r"\(demos?\)", markers, re.I):
                kind = "demo"
            album = re.sub(r"\s*" + annotation_pattern + r"\s*$", "", album, flags=re.I).strip()
            if not album:
                if warnings is None:
                    raise ValueError("Reddit row has a type annotation but no album title")
                warnings.append(f"Reddit {year} row {number} ({artist}): missing album title after type annotation")
                continue
            identifiers = [f"reddit-wiki:{year}:" + hashlib.sha256(album_key(artist, album).encode()).hexdigest()[:16]]
            # Only the wiki's album cell identifies an album page. Generic source links
            # may describe several works and must never become identity keys.
            for url in urls:
                try:
                    primary_url = bandcamp_url(url)
                except ValueError:
                    continue
                if urlsplit(primary_url).path.startswith("/album/"):
                    identifiers.append("bandcamp-url:" + primary_url)
            location = cells[location_col]["text"] if location_col is not None and location_col < len(cells) else ""
            rows.append({
                "artist": artist, "album": album, "year": year, "release_date": value,
                "artist_location": location, "location_source": "Reddit" if location else "",
                "date_status": "reported", "release_type": kind,
                "source_ids": identifiers,
                "source_urls": sorted(set(urls + [wiki_url])),
                "notes": "Reddit date: " + raw_date if len(value) < 10 else "",
            })
    if not found_table:
        raise ValueError("Reddit album table missing (possibly a login/challenge page or changed markup)")
    if not rows:
        raise ValueError("Reddit wiki contains no readable release rows")
    return rows


def read_reddit_snapshot(path, year, warnings):
    document = path.read_text(encoding="utf-8")
    return parse_reddit({"kind": "wikipage", "data": {"content_html": document}}, year, warnings)


def reddit_access_token(offline=False):
    token = os.environ.get("REDDIT_ACCESS_TOKEN", "").strip()
    if token:
        return token
    client_id = os.environ.get("REDDIT_CLIENT_ID", "").strip()
    secret = os.environ.get("REDDIT_CLIENT_SECRET", "").strip()
    if not client_id and not secret:
        return ""
    if not client_id or not secret:
        raise ValueError("Set both REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET")
    if offline:
        return ""
    request = Request("https://www.reddit.com/api/v1/access_token",
                      data=urlencode({"grant_type": "client_credentials", "scope": "wikiread"}).encode(),
                      headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                               "Content-Type": "application/x-www-form-urlencoded"})
    credentials = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    request.add_unredirected_header("Authorization", "Basic " + credentials)
    with urlopen(request, timeout=30) as response:
        payload = json.loads(response.read(100_000))
    token = payload.get("access_token")
    if not isinstance(token, str) or not token or payload.get("token_type", "").lower() != "bearer":
        raise ValueError("Reddit OAuth returned no bearer token; verify app credentials and Data API access")
    return token


def collect_reddit_browser(years, cache_dir, offline=False, refresh=False, headless=True, timeout=45):
    rows, errors, pending = [], [], []
    cache_dir = Path(cache_dir)

    def failed(year, cached, error):
        suffix = "; using stale wiki cache" if cached is not None else ""
        errors.append(f"Reddit browser {year}: {error}{suffix}")
        if cached is not None:
            rows.extend(cached)

    for year in sorted(years):
        path = cache_dir / "reddit-wiki" / f"{year}.json"
        url = f"https://www.reddit.com/r/postrock/wiki/albums/{year}/"
        cached = None
        try:
            if path.exists():
                snapshot = json.loads(path.read_text(encoding="utf-8"))
                if snapshot["url"] != url or not isinstance(snapshot["observations"], list):
                    raise ValueError("Invalid browser wiki cache")
                cached = [prepare(r) for r in snapshot["observations"]]
                if any(r["year"] != year for r in cached):
                    raise ValueError("Browser wiki cache contains another year")
        except (ValueError, KeyError, TypeError, OSError):
            cached = None
        if cached is not None and (offline or not refresh and time.time() - path.stat().st_mtime < 86400):
            rows.extend(cached)
        elif offline:
            failed(year, None, "No valid cached browser wiki; run --reddit-login online first")
        else:
            pending.append((year, path, url, cached))
    if not pending:
        return rows, errors
    try:
        from reddit_browser import RedditBrowser
        with RedditBrowser(cache_dir.parent / "reddit-browser", headless=headless) as browser:
            for year, path, url, cached in pending:
                try:
                    print(f"Reddit browser {year}: opening wiki ({'headless' if headless else 'visible session setup'})", file=sys.stderr, flush=True)
                    document = browser.read_wiki(year, timeout=timeout)
                    warnings = []
                    batch = parse_reddit({"kind": "wikipage", "data": {"content_html": document}}, year, warnings)
                    # Persist parsed public release facts only, never full-page HTML or session state.
                    if not warnings:
                        atomic_write(path, json.dumps({"url": url, "observations": batch}, ensure_ascii=False))
                    errors.extend(warnings)
                    rows.extend(batch)
                    print(f"Reddit browser {year}: {len(batch)} release observations", file=sys.stderr, flush=True)
                except (ValueError, KeyError, TypeError, OSError) as error:
                    failed(year, cached, error)
    except (ImportError, ValueError, OSError) as error:
        for year, _, _, cached in pending:
            failed(year, cached, error)
    return rows, errors


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def parallel_rpc(message, headers, key, *, endpoint=PARALLEL_SEARCH):
    request = Request(endpoint, data=json.dumps({"jsonrpc": "2.0", **message}).encode(), headers=headers)
    if key:
        request.add_unredirected_header("Authorization", "Bearer " + key)
    with urlopen(request, timeout=30) as response:
        session_id = response.headers.get("Mcp-Session-Id")
        if response.status == 202 and "id" not in message:
            return {}, session_id
        if "text/event-stream" in response.headers.get("Content-Type", ""):
            remaining = 1_000_000
            chunks = []
            while line := response.readline(remaining + 1):
                remaining -= len(line)
                if remaining < 0:
                    raise ValueError("Parallel response exceeds 1 MB")
                if line.startswith(b"data:"):
                    chunks.append(line[5:].strip())
                elif not line.strip() and chunks:
                    result = json.loads(b"\n".join(chunks))
                    if isinstance(result, dict) and result.get("id") == message.get("id"):
                        return result, session_id
                    chunks.clear()
            raise ValueError("Parallel response did not contain the requested event")
        raw = response.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError("Parallel response exceeds 1 MB")
        result = json.loads(raw)
        if not isinstance(result, dict) or result.get("id") != message.get("id"):
            raise ValueError("Unexpected Parallel response")
        return result, session_id


def start_parallel_session(rpc, key):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json, text/event-stream",
               "Content-Type": "application/json"}
    protocol = "2025-03-26"
    reply, session = rpc({
        "id": 1, "method": "initialize", "params": {
            "protocolVersion": protocol, "capabilities": {},
            "clientInfo": {"name": "music-album-releases", "version": "0.1.0"}}}, headers, key)
    if "result" not in reply:
        raise ValueError("Parallel could not initialize the search session")
    headers["MCP-Protocol-Version"] = reply["result"].get("protocolVersion", protocol)
    if session:
        headers["Mcp-Session-Id"] = session
    rpc({"method": "notifications/initialized"}, headers, key)
    return headers


class HTTPClient:
    def __init__(self, cache_dir, offline=False, refresh=False, *, daily=False):
        self.cache_dir = cache_dir
        self.offline, self.refresh = offline, refresh
        self.daily = daily
        self.metadata_hits = self.metadata_fetches = 0
        self.last_request = 0.0
        self.errors = []
        self.parallel_headers = None
        self.parallel_request_id = 1
        self.reddit_token = os.environ.get("REDDIT_ACCESS_TOKEN", "").strip()
        self.discogs_token = os.environ.get("DISCOGS_TOKEN", "").strip()
        if any(not 33 <= ord(c) <= 126 for c in self.discogs_token):
            raise ValueError("DISCOGS_TOKEN contains invalid characters")

    def get(self, url):
        checked_url(url)
        parts = urlsplit(url)
        host = parts.hostname
        bandcamp = host.endswith(".bandcamp.com") or (host == "bandcamp.com" and parts.path.startswith("/EmbeddedPlayer/"))
        path = self.cache_dir / (hashlib.sha256(url.encode()).hexdigest() + ".json")
        cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        # Discovery needs current page boundaries, even after a same-day retry.
        if host == "api.discogs.com" and parts.path == "/database/search" and not self.offline:
            cached = None
        if cached and self.is_challenge(cached["body"]):
            cached = None
        metadata = self.daily and is_metadata(parts)
        if cached and self.offline:
            return cached["body"]
        if self.offline:
            raise ValueError(f"No cached response for {url}")
        if cached and not self.refresh and (metadata or not self.daily):
            if fresh(path, weekly=metadata or host == "itunes.apple.com"):
                if metadata:
                    self.metadata_hits += 1
                return cached["body"]
        if metadata:
            self.metadata_fetches += 1
        failure = None
        for attempt in range(3):
            interval = 2.5 if urlsplit(url).hostname == "api.discogs.com" and not self.discogs_token else 1.1
            if host == "itunes.apple.com":
                interval = 3.2
            time.sleep(max(0, interval - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            try:
                if bandcamp and shutil.which("curl"):
                    result = subprocess.run([
                        "curl", "--silent", "--show-error", "--location", "--max-redirs", "5", "--max-time", "30",
                        "--max-filesize", "10000000", "--user-agent", USER_AGENT,
                        "--header", "Accept: application/json,text/html;q=0.9",
                        "--write-out", "\n%{http_code}", "--url", url,
                    ], capture_output=True, text=True, encoding="utf-8")
                    if result.returncode:
                        raise URLError(result.stderr.strip() or "curl failed")
                    body, separator, status = result.stdout.rpartition("\n")
                    if not separator or not status.isdigit():
                        raise ValueError("curl returned no HTTP status")
                    if int(status) != 200:
                        raise HTTPError(url, int(status), "HTTP source error", {}, None)
                else:
                    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,text/html;q=0.9"})
                    if urlsplit(url).hostname == "oauth.reddit.com" and self.reddit_token:
                        # Never carry the token to a redirect target or persist it in cache metadata.
                        request.add_unredirected_header("Authorization", "Bearer " + self.reddit_token)
                    if urlsplit(url).hostname == "api.discogs.com" and self.discogs_token:
                        request.add_unredirected_header("Authorization", "Discogs token=" + self.discogs_token)
                    with urlopen(request, timeout=30) as response:
                        raw = response.read(10_000_001)
                        if len(raw) > 10_000_000:
                            raise ValueError("Source response exceeds 10 MB")
                        body = raw.decode("utf-8")
                if self.is_challenge(body):
                    raise ValueError(f"Access challenge at {url}; response was not cached")
                atomic_write(path, json.dumps({"url": url, "body": body}, ensure_ascii=False))
                return body
            except HTTPError as error:
                if host == "api.discogs.com" and error.code == 401:
                    reason = "was rejected" if self.discogs_token else "is missing"
                    raise DiscogsAuthenticationError(
                        f"Discogs: HTTP 401. DISCOGS_TOKEN {reason}. Set a valid personal token to resume imports."
                    ) from error
                failure = error
                if error.code not in {429, 500, 502, 503, 504}:
                    break
                wait = error.headers.get("Retry-After", "")
                time.sleep(min(30, int(wait)) if wait.isdigit() else 2 ** (attempt + 1))
            except (URLError, TimeoutError, OSError) as error:
                failure = error
                time.sleep(2 ** attempt)
        if cached:
            self.errors.append(f"Using stale cache for {url}: {failure}")
            return cached["body"]
        raise ValueError(f"Could not fetch {url}: {failure}") from failure

    def fetch_indexed_sputnik(self, urls):
        key = os.environ.get("PARALLEL_API_KEY", "").strip()

        def rpc(message, headers, key):
            return parallel_rpc(message, headers, key, endpoint=PARALLEL_FETCH)

        headers = start_parallel_session(rpc, key)
        reply, _ = rpc({
            "id": 2, "method": "tools/call",
            "params": {"name": "web_fetch", "arguments": {
                "urls": urls, "full_content": True, "allow_live_fetch": False}},
        }, headers, key)
        result = reply.get("result", {})
        data = result.get("structuredContent", {})
        results = data.get("results") if isinstance(data, dict) else None
        if result.get("isError") or not isinstance(results, list):
            raise ValueError("Parallel returned no indexed pages")
        return {page["url"]: page for page in results
                if isinstance(page, dict) and isinstance(page.get("url"), str) and page["url"] in urls}

    def search_bandcamp_albums(self, genre):
        if genre not in DISCOGS_STYLES:
            raise ValueError(f"Unknown Bandcamp search genre: {genre}")
        path = self.cache_dir / f"parallel-bandcamp-{genre}.json"
        if path.exists() and (self.offline or not self.refresh and time.time() - path.stat().st_mtime < 12 * 3600):
            return set(json.loads(path.read_text(encoding="utf-8")))
        if self.offline:
            raise ValueError(f"No cached Parallel search for {genre}")

        key = os.environ.get("PARALLEL_API_KEY", "").strip()
        access = "authenticated" if key else "keyless"
        cooldown = self.cache_dir / f".parallel-{access}-retry-after"
        if cooldown.exists() and time.time() < float(cooldown.read_text(encoding="utf-8")):
            raise ValueError("Parallel rate limit remains active; waiting for Retry-After")
        today = date.today()
        month = today.strftime("%B")
        period = f"{month} 1–{today.day}, {today.year}"
        if genre == "post-metal":
            objective = (f"Find original albums on band artist Bandcamp pages released {period}. "
                         "The tag post-metal must appear in the album's Tags section. "
                         "Include experimental, atmospheric and sludge releases, exclude generic metal, EPs and reissues.")
            queries = [f"site:bandcamp.com post-metal {term} {month} {today.year}"
                       for term in ("released", "sludge", "experimental")]
        else:
            objective = (f"Find digital album pages on Bandcamp with tag {genre}, released {period}. "
                         "Return album pages, including independent artists and labels.")
            queries = [f"site:bandcamp.com {genre} {term} {month} {today.year}" for term in ("album", "released")]
        try:
            if self.parallel_headers is None:
                self.parallel_headers = start_parallel_session(parallel_rpc, key)
            self.parallel_request_id += 1
            reply, _ = parallel_rpc({
                "id": self.parallel_request_id, "method": "tools/call",
                "params": {"name": "web_search", "arguments": {"objective": objective, "search_queries": queries}},
            }, self.parallel_headers, key)
        except HTTPError as error:
            if error.code == 429:
                wait = error.headers.get("Retry-After", "")
                atomic_write(cooldown, str(time.time() + (int(wait) if wait.isdigit() else 86400)))
            raise ValueError(f"Parallel HTTP {error.code}") from error
        result = reply.get("result", {})
        results = result.get("structuredContent", {}).get("results")
        if result.get("isError") or not isinstance(results, list):
            raise ValueError("Parallel returned no search results array")
        albums = set()
        for result in results:
            if not isinstance(result, dict) or not isinstance(result.get("url"), str):
                continue
            try:
                url = bandcamp_url(result["url"])
            except ValueError:
                continue
            if urlsplit(url).path.startswith("/album/"):
                albums.add(url)
        atomic_write(path, json.dumps(sorted(albums)))
        return albums

    @staticmethod
    def is_challenge(body):
        return bool(re.search(r"<title[^>]*>[^<]*(?:Client Challenge|Just a moment|Prove your humanity)|"
                              r"name=[\"']js_challenge[\"']|you've been blocked by network security", body, re.I))


def collect_sources(config, years, client, seeds, existing=(), excluded=()):
    genres = selected_genres(config)
    rows, errors = list(seeds), []
    if config.get("postrocknation", False):
        from postrocknation import collect_postrocknation
        batch, warnings = collect_postrocknation(client, years, existing)
        rows.extend(batch)
        errors.extend(warnings)
    if config.get("sputnikmusic", False):
        if getattr(client, "offline", False):
            from sputnik import collect_sputnik
            batch, warnings = collect_sputnik(client, years, existing, genres=genres)
        else:
            from sputnik import collect_indexed_sputnik
            batch, warnings = collect_indexed_sputnik(client, years, existing, genres, excluded)
        rows.extend(batch)
        errors.extend(warnings)
    if config.get("discogs", False):
        batch, warnings = collect_discogs(client, years, genres)
        print(f"Discogs: {len(batch)} album observations, {len(warnings)} warnings", file=sys.stderr, flush=True)
        rows.extend(batch)
        errors.extend(warnings)
    reddit_mode = config.get("reddit_mode", "api")
    if reddit_mode == "auto":
        reddit_mode = "api" if os.environ.get("REDDIT_ACCESS_TOKEN") or os.environ.get("REDDIT_CLIENT_ID") else "browser"
    if config.get("reddit", False) and reddit_mode == "browser":
        batch, warnings = collect_reddit_browser(years, client.cache_dir,
                                                 offline=getattr(client, "offline", False),
                                                 refresh=getattr(client, "refresh", False) or getattr(client, "daily", False),
                                                 timeout=config.get("reddit_timeout", 45))
        rows.extend(batch)
        errors.extend(warnings)
    elif config.get("reddit", False) and reddit_mode == "api":
        try:
            client.reddit_token = reddit_access_token(offline=getattr(client, "offline", False))
        except (ValueError, KeyError, TypeError, OSError) as error:
            errors.append(f"Reddit authentication: {error}")
            reddit_years = []
        else:
            reddit_years = sorted(years)
        for year in reddit_years:
            try:
                host = "oauth.reddit.com" if client.reddit_token or os.environ.get("REDDIT_CLIENT_ID") else "www.reddit.com"
                suffix = "" if host == "oauth.reddit.com" else ".json"
                url = f"https://{host}/r/postrock/wiki/albums/{year}{suffix}?raw_json=1"
                batch = parse_reddit(json.loads(client.get(url)), year, errors)
                rows.extend(batch)
                print(f"Reddit {year}: {len(batch)} release observations", file=sys.stderr, flush=True)
            except (ValueError, KeyError, TypeError) as error:
                errors.append(f"Reddit {year}: {error}. Configure REDDIT_CLIENT_ID + REDDIT_CLIENT_SECRET or REDDIT_ACCESS_TOKEN with wikiread access if anonymous reads are blocked.")
    elif config.get("reddit", False):
        errors.append("Reddit: reddit_mode must be auto, browser or api")
    if config.get("musicbrainz", True):
        for year in sorted(years):
            offset, count = 0, 1
            ids = set()
            try:
                while offset < count:
                    tags = " OR ".join(f'tag:"{genre}"' for genre in genres)
                    query = ("(" + tags + ")" if len(genres) > 1 else tags) + f' AND primarytype:album AND firstreleasedate:[{year:04d}-01-01 TO {year:04d}-12-31]'
                    url = "https://musicbrainz.org/ws/2/release-group/?" + urlencode({"query": query, "fmt": "json", "limit": 100, "offset": offset})
                    payload = json.loads(client.get(url))
                    batch = parse_musicbrainz(payload, year, genres)
                    page_ids = {g["id"] for g in payload["release-groups"]}
                    count = int(payload["count"])
                    if offset < count and not page_ids.difference(ids):
                        raise ValueError("MusicBrainz pagination did not advance")
                    ids.update(page_ids)
                    rows.extend(batch)
                    offset += 100
            except (ValueError, KeyError, TypeError) as error:
                errors.append(f"MusicBrainz {year}: {error}")
    if not config.get("bandcamp", True):
        return rows, errors
    explicit = {bandcamp_url(v) for v in config.get("bandcamp_albums", [])}
    catalogs = {}
    for url in config.get("bandcamp_catalogs", []):
        try:
            catalogs[bandcamp_url(url)] = None
        except ValueError as error:
            errors.append(f"Bandcamp catalog {url}: {error}")
    discovery_cutoff = (date.today() - timedelta(days=BANDCAMP_DISCOVERY_DAYS)).isoformat()
    discovered = set()
    known_years = {}
    selected = list(rows) + [r for r in existing if int(r["year"]) in years]
    for row in selected:
        if row.get("release_type", "album") in NON_ALBUMS:
            continue
        discover = (config.get("bandcamp_discovery", False) and
                    (row.get("release_date") or "") >= discovery_cutoff and
                    matches_genres(row.get("styles", []), genres))
        for url in row.get("source_urls", []):
            try:
                url = bandcamp_url(url)
            except ValueError:
                continue
            if urlsplit(url).path.startswith("/album/"):
                explicit.add(url)
                known_years[url] = int(row.get("year") or row["release_date"][:4])
                if discover:
                    discovered.add(urljoin(url, "/music"))
    if config.get("bandcamp_discovery", False):
        print(f"Bandcamp discovery: {len(discovered)} artist or label catalogs", file=sys.stderr, flush=True)
    for url in sorted(discovered):
        catalogs.setdefault(url, BANDCAMP_DISCOVERY_ALBUMS)
    review_albums, review_catalogs = collect_bandcamp_review_links(config.get("bandcamp_review_feeds", []), client, errors)
    review_only_catalogs = review_catalogs.difference(catalogs)
    catalogs.update(dict.fromkeys(sorted(review_only_catalogs), BANDCAMP_DISCOVERY_ALBUMS))
    if config.get("bandcamp_review_feeds"):
        print(f"Bandcamp review feeds: {len(review_albums)} album links, {len(review_catalogs)} artist/label catalogs",
              file=sys.stderr, flush=True)
    albums = set(explicit)
    search_genres, search_latest = {}, {}
    if config.get("bandcamp_tag_search", False):
        for genre in genres:
            try:
                links = client.search_bandcamp_albums(genre)
                search_latest[genre] = ""
                for url in links:
                    search_genres.setdefault(url, set()).add(genre)
                print(f"Bandcamp tag search {genre}: {len(links)} album links", file=sys.stderr, flush=True)
            except (ValueError, KeyError, TypeError, OSError) as error:
                errors.append(f"Bandcamp tag search {genre}: {error}")
    for url, limit in catalogs.items():
        try:
            candidates = review_albums if url in review_only_catalogs else albums
            candidates.update(parse_bandcamp_catalog(client.get(url), url, limit=limit))
        except (ValueError, KeyError, TypeError, OSError) as error:
            errors.append(f"Bandcamp catalog {url}: {error}")
    candidates = albums.union(search_genres, review_albums)
    search_cutoff = (date.today() - timedelta(days=BANDCAMP_SEARCH_DAYS)).isoformat()
    for index, url in enumerate(sorted(candidates), 1):
        try:
            row = parse_bandcamp_album(client.get(url), url)
            is_album = row["release_type"] == "album"
            for genre in search_genres.get(url, ()):
                if is_album and matches_genres(row["tags"], (genre,)):
                    search_latest[genre] = max(search_latest[genre], row["release_date"])
            recent_search_album = is_album and row["release_date"] >= search_cutoff
            if url in known_years:
                # A contradictory original year must reach the merge, not vanish at this filter.
                row["year"] = known_years[url]
                rows.append(row)
            elif (row["year"] in years and (url in albums or recent_search_album) and
                  (url in explicit or matches_genres(row["tags"], genres))):
                rows.append(row)
            elif url in explicit and row["year"] is None:
                raise ValueError("Selected album has no release date; import an observation with its discovery year")
        except (ValueError, KeyError, TypeError) as error:
            errors.append(f"Bandcamp album {url}: {error}")
        if index % 25 == 0:
            print(f"Bandcamp: checked {index}/{len(candidates)} album pages", file=sys.stderr, flush=True)
    for genre, latest in search_latest.items():
        if not latest:
            errors.append(f"Bandcamp tag search {genre}: no verified releases with a date")
        elif latest < search_cutoff:
            errors.append(f"Bandcamp tag search {genre}: no albums released since {search_cutoff}; "
                          f"newest verified release is {latest}")
    return rows, errors


def read_catalog(output_dir):
    rows = []
    for path in sorted(output_dir.glob("[0-9][0-9][0-9][0-9].csv")):
        with path.open(encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames not in (FIELDS, LISTENER_FIELDS, TAGS_FIRST_FIELDS, STYLE_FIRST_FIELDS, PREVIOUS_FIELDS, STYLE_FIELDS, LEGACY_FIELDS):
                raise ValueError(f"Unexpected CSV columns in {path}; use --input to import other formats")
            rows.extend(prepare(r) for r in reader)
    return rows


def backfill_added_dates(rows, output_dir):
    """Recover first recorded dates by stable CSV ID, never from source/upload dates."""
    missing = {row["id"] for row in rows if row.get("id") and not row["added_date"]}
    if not missing:
        return

    def git(*args):
        result = subprocess.run(["git", "-C", str(output_dir), *args], capture_output=True,
                                text=True, encoding="utf-8", timeout=60, check=True)
        return result.stdout.strip()

    found = {}
    try:
        root = Path(git("rev-parse", "--show-toplevel"))
        if git("rev-parse", "--is-shallow-repository") != "false":
            return  # A truncated history cannot prove when an album first appeared.
        relative = output_dir.resolve().relative_to(root).as_posix()
        history = git("log", "--reverse", "--format=%H%x09%cI", "--name-only", "--no-renames", "--diff-filter=AM",
                      "--", ":(top)" + relative + "/*.csv")
        commit, recorded = "", ""
        for line in history.splitlines():
            if "\t" in line:
                commit, stamp = line.split("\t", 1)
                recorded = datetime.fromisoformat(stamp).astimezone(timezone.utc).date().isoformat()
            elif line and commit and re.fullmatch(re.escape(relative) + r"/\d{4}\.csv", line):
                for row in csv.DictReader(io.StringIO(git("show", commit + ":" + line))):
                    identifier = row.get("id")
                    if identifier in missing:
                        value = normalize_added_date(row.get("added_date", "")) or recorded
                        found[identifier] = min(found.get(identifier, value), value)
    except (OSError, ValueError, subprocess.SubprocessError):
        return  # No complete local history: legacy dates stay explicitly unknown.
    for row in rows:
        if not row["added_date"]:
            row["added_date"] = found.get(row.get("id"), "")


def enrich_cached_discogs_styles(rows, cache_dir):
    """Reuse styles of known records even when discovery filters no longer match."""
    errors = []
    for row in rows:
        labels = list(row["styles"])
        for source_id in row["source_ids"]:
            match = re.fullmatch(r"discogs-(master|release):([1-9][0-9]*)", source_id)
            if not match:
                continue
            kind, identifier = match.groups()
            url = f"https://api.discogs.com/{'masters' if kind == 'master' else 'releases'}/{identifier}"
            path = cache_dir / (hashlib.sha256(url.encode()).hexdigest() + ".json")
            if not path.exists():
                continue
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
                payload = json.loads(cached["body"])
                if cached["url"] != url or int(payload["id"]) != int(identifier):
                    raise ValueError("Cached Discogs source identity mismatch")
                labels += string_list(payload.get("styles") or [])
                if kind == "release":
                    row["discogs_countries"] = style_list(row.get("discogs_countries", []) + discogs_countries([payload]))
            except (ValueError, KeyError, TypeError, OSError) as error:
                errors.append(f"Discogs styles {source_id}: {error}")
        row["styles"] = style_list(labels)
    return errors


def retained_exclusions(existing, observations):
    """Keep source-reported non-albums from returning after a partial refresh."""
    records = {}
    for record in list(existing) + list(observations):
        row = prepare(record)
        if row["release_type"] not in NON_ALBUMS:
            continue
        key = (album_key(row["artist"], row["album"]), row["release_type"], tuple(row["source_ids"]))
        records[key] = {field: row[field] for field in LISTENER_FIELDS
                        if field not in {"id", "lastfm_artist_tags", "lastfm_listeners", "added_date"}}
    return [records[key] for key in sorted(records)]


def table_text(value):
    return html.escape(str(value), quote=False).replace("\r", " ").replace("\n", " ")


def source_link(url):
    checked_url(url)
    host = urlsplit(url).hostname
    name = "Bandcamp" if host.endswith(".bandcamp.com") else "MusicBrainz" if host == "musicbrainz.org" else "Discogs" if host.endswith("discogs.com") else "AOTY" if host.endswith("albumoftheyear.org") else "Reddit" if host.endswith("reddit.com") else "Sputnikmusic" if host == "www.sputnikmusic.com" else "Post-Rock Nation" if host == "postrocknation.com" or host.endswith(".postrocknation.com") else host
    if host == "music.apple.com":
        name = "Apple Music"
    href = html.escape(quote(url, safe=':/?=&%#@+~.-_'), quote=True)
    return f'<a href="{href}">{table_text(name)}</a>'


TABLE_HEADINGS = ["Date", "Added", "Release", "Last.fm artist tags", "Last.fm listeners", "Styles", "Date status", "Sources", "Notes"]
RELEASE_PREVIEW_LENGTH = 40
TAG_PREVIEW_LENGTH = 100


def clipped(value, limit):
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def month_groups(year, rows):
    buckets = {}
    for row in rows:
        if int(row["year"]) != year:
            continue
        value = row["release_date"]
        month = int(value[5:7]) if len(value) >= 7 else 0
        buckets.setdefault(month, []).append(row)
    for month in sorted(buckets, key=lambda m: m or 13):
        title = calendar.month_name[month] if month else "Month unknown / needs review"
        yield title, sorted(buckets[month], key=lambda r: (r["release_date"], r["artist"].casefold(), r["album"].casefold()))


def album_table_row(row, compact=False, small_text=False):
    artist = row["artist"].replace("\r", " ").replace("\n", " ")
    album = row["album"].replace("\r", " ").replace("\n", " ")
    release = f"{artist} — {album}"
    tags = ", ".join(lastfm_tag_list(row.get("lastfm_artist_tags", [])))
    styles = ", ".join(style_list(row.get("styles", [])))
    listeners = listener_count(row.get("lastfm_listeners"))
    cells = [row["release_date"] or "Unresolved", row.get("added_date") or "—", release,
             tags or "—", f"{listeners:,}" if listeners is not None else "—",
             styles or "—", row["date_status"]]
    links = " ".join(source_link(u) for u in string_list(row["source_urls"]))
    values = [*(table_text(v) for v in cells), links, table_text(row["notes"])]
    preview = release
    if not compact and len(preview) > RELEASE_PREVIEW_LENGTH:
        available = RELEASE_PREVIEW_LENGTH - len(" — ")
        artist_limit = min(len(artist), available // 2)
        album_limit = min(len(album), available - artist_limit)
        artist_limit = min(len(artist), available - album_limit)
        preview = clipped(artist, artist_limit) + " — " + clipped(album, album_limit)
    identity_class = ' class="identity"' if compact else ''
    values[2] = f'<span{identity_class} title="{html.escape(release, quote=True)}">{table_text(preview)}</span>'
    for column, text, css_class in ((3, tags, "lastfm-tags"), (5, styles, "style-tags")):
        if text and (compact or len(text) > TAG_PREVIEW_LENGTH):
            span_class = f' class="{css_class}"' if compact else ''
            preview = text if compact else clipped(text, TAG_PREVIEW_LENGTH)
            values[column] = f'<span{span_class} title="{html.escape(text, quote=True)}">{table_text(preview)}</span>'
    if small_text:
        values = [f"<sub>{value}</sub>" for value in values]
    return "<tr>" + "".join(f"<td nowrap>{value}</td>" for value in values) + "</tr>"


def render_html(year, rows, years=()):
    from browser_view import render
    rows = [r for r in rows if not from_russia(r)]
    groups = [(month, [album_table_row(row, compact=True) for row in selected]) for month, selected in month_groups(year, rows)]
    return render(year, groups, TABLE_HEADINGS, years)


def render_markdown(year, rows):
    rows = [r for r in rows if int(r["year"]) == year and not from_russia(r)]
    lines = [f"# Post-rock / post-metal albums — {year}", "", f"{len(rows)} albums. [Download CSV]({year}.csv).", "",
             f"[Open compact browser view](https://dkozynko.github.io/music-album-releases/releases/post-rock/{year:04d}.html).", "",
             "Generated from the CSV. An evolving catalog, not an exhaustive census.", "",
             "Each album stays on one line. Hover over shortened Last.fm tags or styles for the full list.", "",
             "Added shows the date of entry or the day an undated or year-only album first gained a month (UTC). A dash means unknown.", "",
             "Artist tags and listener counts are supplied by [Last.fm](https://www.last.fm).", "",
             "Dates stay partial when the day/month is unknown. Future dates are announced releases and may change.", "",
             "Date status: **primary** = artist/label page; **reported** = catalog; **corrected** = sourced manual correction; **conflict** = sources disagree.", ""]
    for month, selected in month_groups(year, rows):
        # GitHub strips CSS and <small>, but preserves compact <sub> formatting.
        lines += ["## " + month, "",
                  "<table>", "<thead><tr>" + "".join(f'<th nowrap align="left"><sub>{heading}</sub></th>' for heading in TABLE_HEADINGS) + "</tr></thead>",
                  "<tbody>"]
        lines.extend(album_table_row(row, small_text=True) for row in selected)
        lines += ["</tbody>", "</table>", ""]
    return "\n".join(lines).rstrip() + "\n"


def write_catalog(output_dir, rows, years, *, excluded=None):
    from browser_view import index
    years = set(years) | {r["year"] for r in rows} | {int(p.stem) for p in output_dir.glob("[0-9][0-9][0-9][0-9].csv")}
    # Partial imports may have no origin metadata. Remember excluded releases
    # by their existing identities, just like other out-of-scope releases.
    kept, blocked = [], []
    for row in rows:
        evidence = russia_evidence(row)
        if evidence:
            blocked.append(dict(row, release_type="excluded", notes=f"Russia ({evidence})"))
        else:
            kept.append(row)
    path = output_dir / "excluded.json"
    if blocked:
        if excluded is None:
            excluded = load_list(path) if path.exists() else []
        excluded = retained_exclusions(excluded, blocked)
        print(f"Excluded {len(blocked)} albums from Russia")
    if excluded is not None:
        atomic_write(path, json.dumps(excluded, ensure_ascii=False, indent=2) + "\n")
    for year in sorted(years):
        selected = [r for r in kept if r["year"] == year]
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        for row in selected:
            writer.writerow({key: json.dumps(row[key], ensure_ascii=False, separators=(",", ":")) if key in LIST_FIELDS else row[key] for key in FIELDS})
        csv_text = stream.getvalue()
        # Render the serialized CSV, so its contents are the single output truth.
        round_tripped = [prepare(r) for r in csv.DictReader(io.StringIO(csv_text))]
        markdown = render_markdown(year, round_tripped)
        browser = render_html(year, round_tripped, years)
        atomic_write(output_dir / f"{year:04d}.csv", csv_text)
        atomic_write(output_dir / f"{year:04d}.md", markdown)
        atomic_write(output_dir / f"{year:04d}.html", browser)
        conflicts = sum(r["date_status"] == "conflict" for r in selected)
        print(f"{year}: {len(selected)} albums, {conflicts} date conflicts → {output_dir / f'{year:04d}.csv'}")
    if years:
        atomic_write(output_dir / "index.html", index(years))


def load_list(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise ValueError(f"{path} must contain a JSON array of objects")
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", nargs="+", type=int, default=[date.today().year])
    parser.add_argument("--input", type=Path, help="Import observations from JSON instead of fetching configured sources")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "releases/post-rock")
    parser.add_argument("--config", type=Path, default=ROOT / "sources.json")
    parser.add_argument("--corrections", type=Path, default=ROOT / "corrections.json")
    parser.add_argument("--cache-dir", type=Path, default=ROOT / ".cache/http")
    parser.add_argument("--offline", action="store_true", help="Use cached source data only; no browser or network")
    parser.add_argument("--daily", action="store_true", help="Fetch discovery lists now and reuse metadata for seven calendar days")
    parser.add_argument("--refresh", action="store_true", help="Ignore the 24-hour source cache lifetime")
    parser.add_argument("--render-only", action="store_true", help="Regenerate Markdown and browser HTML from CSV without changing CSV")
    parser.add_argument("--lastfm-only", action="store_true", help="Refresh Last.fm artist tags and listeners on saved albums without fetching release sources")
    parser.add_argument("--dates-only", action="store_true", help="Look up missing release dates for saved albums only")
    parser.add_argument("--reddit-browser", action="store_true", help="Read Reddit wiki with headless Chrome instead of the API")
    parser.add_argument("--reddit-wiki", action="append", default=[], metavar="YEAR=HTML",
                        help="Backfill from a saved public release wiki table, without fetching other sources. Repeat for more years.")
    parser.add_argument("--reddit-login", action="store_true", help="Open dedicated visible Chrome for sign-in and cache the wiki; do not edit catalogs")
    parser.add_argument("--reddit-timeout", type=int, help="Seconds per browser wiki (default 45; session setup 300)")
    args = parser.parse_args(argv)
    try:
        for year in args.year:
            date(year, 1, 1)
        if args.dates_only and (args.lastfm_only or args.input or args.reddit_wiki or args.render_only
                                or args.reddit_login or args.reddit_browser):
            raise ValueError("--dates-only cannot be combined with other import or render modes")
        if args.lastfm_only and (args.input or args.reddit_wiki or args.render_only or args.reddit_login):
            raise ValueError("--lastfm-only cannot be combined with --input, --reddit-wiki, --render-only or --reddit-login")
        if args.reddit_wiki and (args.reddit_login or args.render_only):
            raise ValueError("--reddit-wiki cannot be combined with --reddit-login or --render-only")
        if args.reddit_timeout is not None and not 1 <= args.reddit_timeout <= 600:
            raise ValueError("--reddit-timeout must be between 1 and 600 seconds")
        if args.reddit_login:
            if args.offline or args.input or args.render_only:
                raise ValueError("--reddit-login cannot be combined with --offline, --input or --render-only")
            print("A separate Chrome profile will open. Sign in or complete any access check yourself, then return to the wiki tab.", flush=True)
            _, errors = collect_reddit_browser(set(args.year), args.cache_dir, refresh=True,
                                               headless=False, timeout=args.reddit_timeout or 300)
            for error in errors:
                print("Warning: " + error, file=sys.stderr)
            if not errors:
                print("Reddit browser session and public wiki cache are ready; run --reddit-browser to update catalogs.")
            return 1 if errors else 0
        existing = read_catalog(args.output_dir)
        previous = {r["id"]: r["release_date"] for r in existing}
        today = datetime.now(timezone.utc).date().isoformat()
        if args.dates_only:
            if not any(r["year"] in args.year for r in existing):
                raise ValueError("No saved albums for the requested years")
            client = HTTPClient(args.cache_dir, args.offline, args.refresh)
            errors = refine_dates(existing, set(args.year), client) + client.errors
            update_added_dates(existing, previous, today)
            write_catalog(args.output_dir, existing, args.year)
            for error in errors:
                print("Warning: " + error, file=sys.stderr)
            return 1 if errors else 0
        if args.lastfm_only:
            from lastfm import enrich
            backfill_added_dates(existing, args.output_dir)
            errors = enrich(existing, set(args.year), args.cache_dir, args.offline, args.refresh)
            write_catalog(args.output_dir, existing, args.year)
            for error in errors:
                print("Warning: " + error, file=sys.stderr)
            return 1 if errors else 0
        if args.render_only:
            from browser_view import index
            years = {int(p.stem) for p in args.output_dir.glob("[0-9][0-9][0-9][0-9].csv")}
            for year in args.year:
                if not (args.output_dir / f"{year:04d}.csv").exists():
                    raise ValueError(f"No CSV for {year}")
                atomic_write(args.output_dir / f"{year:04d}.md", render_markdown(year, existing))
                atomic_write(args.output_dir / f"{year:04d}.html", render_html(year, existing, years))
            if years:
                atomic_write(args.output_dir / "index.html", index(years))
            return 0
        backfill_added_dates(existing, args.output_dir)
        corrections = load_list(args.corrections)
        validate_corrections(corrections)
        exclusions_path = args.output_dir / "excluded.json"
        excluded = load_list(exclusions_path) if exclusions_path.exists() else []
        errors = []
        input_only = args.input or args.reddit_wiki
        if input_only:
            observations = load_list(args.input) if args.input else []
            for entry in args.reddit_wiki:
                year, separator, path = entry.partition("=")
                if not separator or not year.isdigit() or int(year) not in args.year or not path:
                    raise ValueError("--reddit-wiki must be YEAR=HTML for a requested year")
                observations.extend(read_reddit_snapshot(Path(path), int(year), errors))
        else:
            config = json.loads(args.config.read_text(encoding="utf-8"))
            if args.reddit_browser:
                config.update(reddit=True, reddit_mode="browser")
            if args.reddit_timeout is not None:
                config["reddit_timeout"] = args.reddit_timeout
            seeds = load_list(args.config.parent / config.get("seed_file", "seeds.json"))
            seeds = [r for r in seeds if int(r.get("year") or r["release_date"][:4]) in args.year]
            client = HTTPClient(args.cache_dir, args.offline, args.refresh, daily=args.daily)
            observations, errors = collect_sources(config, set(args.year), client, seeds, existing, excluded)
        observations, existing = reconcile_bandcamp_references(observations, existing, corrections)
        rows = merge_catalog(list(observations) + excluded, existing, corrections)
        errors += enrich_cached_discogs_styles(rows, args.cache_dir)
        if not input_only:
            if config.get("release_dates", False):
                errors += refine_dates(rows, set(args.year), client)
            if args.daily:
                print(f"Metadata: {client.metadata_hits} cached responses, {client.metadata_fetches} lookups", flush=True)
            errors += client.errors
        update_added_dates(rows, previous, today)
        if not input_only and config.get("lastfm_artist_tags", False):
            from lastfm import enrich
            errors += enrich(rows, set(args.year), args.cache_dir, args.offline, args.refresh,
                             missing_only=config.get("lastfm_missing_only", False), weekly=args.daily)
        if not rows and errors and not existing and not observations:
            raise ValueError("All sources failed and there is no existing catalog to preserve")
        excluded = retained_exclusions(excluded, observations)
        write_catalog(args.output_dir, rows, args.year, excluded=excluded)
        for error in errors:
            print("Warning: " + error, file=sys.stderr)
        return 1 if errors else 0
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
