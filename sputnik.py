"""Public Sputnikmusic post-rock / post-metal listings and catalog metadata."""

import calendar
from collections import defaultdict
from datetime import date, datetime
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
import re
import sys
from urllib.parse import parse_qs, urljoin, urlsplit


BASE = "https://www.sputnikmusic.com"
LISTING_URL = BASE + "/newreleases.php?t=6"
GENRES = {"post-rock": ("6", "Post Rock"), "post-metal": ("38", "Post Metal")}
MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
MONTH_ABBREVIATIONS = {name.lower(): i for i, name in enumerate(calendar.month_abbr) if name}
MAX_INDEX_AGE_DAYS = 7
INDEX_HEADING = re.compile(r"^[ \t]*\|?[ \t]*#{1,6}[ \t]+(.+)$", re.M)
INDEX_CARD = re.compile(
    r'\[((?:\\.|[^\]\\\r\n])+)\]\((https://[^\s)]+)(?: +"(?:\\.|[^"\\])*")?\)'
)
SECTIONS = {"LPs": "album", "EPs": "ep", "Live Albums": "live", "Compilations": "compilation",
            "Singles": "single", "Demos": "demo", "Remixes": "remix"}


def native_path(href):
    parts = urlsplit(urljoin(BASE + "/", href))
    if parts.scheme not in {"http", "https"} or parts.hostname not in {"www.sputnikmusic.com", "sputnikmusic.com"}:
        return None
    return parts


def album_id(href):
    parts = native_path(href)
    if not parts:
        return None
    match = re.fullmatch(r"/(?:album|album-ratings)/([1-9]\d*)(?:/.*)?", parts.path)
    if match:
        return int(match[1])
    if parts.path == "/soundoff.php":
        values = parse_qs(parts.query).get("albumid", [])
        if len(values) == 1 and re.fullmatch(r"[1-9]\d*", values[0]):
            return int(values[0])
    return None


class Page(HTMLParser):
    def __init__(self, document):
        super().__init__(convert_charrefs=True)
        self.text, self.links, self.styles = [], [], []
        self.selected_genre = None
        self.canonical, self.current_genres = None, set()
        self.divs, self.month_divs = 0, []
        self.spans, self.label_level, self.metadata_label, self.metadata_key = 0, None, [], ""
        self.release_level, self.release_text = None, []
        self.month, self.kind = "", "album"
        self.hidden = self.tables = self.strong = self.lists = 0
        self.discography, self.genre_lists = [], []
        self.selects = []
        self.group, self.option, self.anchor = "", None, None
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"script", "style"}:
            self.hidden += 1
        if self.hidden:
            return
        if tag == "link" and "canonical" in (attrs.get("rel") or "").split():
            self.canonical = native_path(attrs.get("href", ""))
        if "ch-on" in (attrs.get("class") or "").split() and attrs.get("aria-current") == "page":
            self.current_genres.add(attrs.get("data-g"))
        if tag == "div":
            self.divs += 1
            if "ag-v" in (attrs.get("class") or "").split():
                if self.metadata_key == "Released":
                    self.release_level = self.divs
                self.metadata_key = ""
            if "nr-month" in (attrs.get("class") or "").split():
                match = re.fullmatch(r"m(\d{4}-(?:0[1-9]|1[0-2]))", attrs.get("id", ""))
                if match:
                    self.month_divs.append((self.divs, self.month))
                    self.month = match[1]
        if tag == "span":
            self.spans += 1
            if "ag-k" in (attrs.get("class") or "").split():
                self.label_level, self.metadata_label = self.spans, []
        if tag == "table":
            self.tables += 1
            if "plaincontentbox" in (attrs.get("class") or "").split():
                self.discography.append(self.tables)
        if tag == "ul":
            self.lists += 1
            if "tags" in (attrs.get("class") or "").split():
                self.genre_lists.append(self.lists)
        if tag == "strong":
            self.strong += 1
        if tag == "select":
            self.selects.append(attrs)
        if tag == "optgroup":
            self.group = attrs.get("label", "").upper()
        if tag == "option":
            self.option = {"attrs": attrs, "group": self.group, "text": []}
        if tag == "a":
            self.anchor = {"href": attrs.get("href", ""), "text": [], "month": self.month,
                           "kind": self.kind, "discography": bool(self.discography),
                           "genre_tag": bool(self.genre_lists),
                           "release_tile": "nr-tile" in (attrs.get("class") or "").split()}
        if tag == "img" and self.anchor is not None and self.anchor["release_tile"]:
            parts = native_path(attrs.get("src", ""))
            match = re.fullmatch(r"/images/albums/([1-9]\d*)\.jpg(?:-thumbl?)?", parts.path) if parts else None
            if match:
                self.anchor["image_album_id"] = int(match[1])

    def handle_data(self, value):
        if self.hidden or not value.strip():
            return
        value = " ".join(value.split())
        if self.label_level is not None:
            self.metadata_label.append(value)
        if self.release_level is not None:
            self.release_text.append(value)
        if self.anchor is not None:
            self.anchor["text"].append(value)
        if self.option is not None:
            self.option["text"].append(value)
        if not self.selects:
            self.text.append(value)
            match = re.fullmatch(r"([A-Za-z]+) ([1-9]\d{3})", value)
            if match and match[1].lower() in MONTHS and self.anchor is None:
                self.month = f"{int(match[2]):04d}-{MONTHS[match[1].lower()]:02d}"
            if self.discography and self.strong and value in SECTIONS:
                self.kind = SECTIONS[value]

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        if self.hidden:
            return
        if tag == "div":
            if self.release_level == self.divs:
                self.release_level = None
            if self.month_divs and self.month_divs[-1][0] == self.divs:
                _, self.month = self.month_divs.pop()
            self.divs = max(0, self.divs - 1)
        if tag == "span":
            if self.label_level == self.spans:
                self.metadata_key = " ".join(self.metadata_label)
                self.label_level = None
            self.spans = max(0, self.spans - 1)
        if tag == "a" and self.anchor is not None:
            self.anchor["text"] = " ".join(self.anchor["text"])
            self.links.append(self.anchor)
            self.anchor = None
        if tag == "option" and self.option is not None:
            option = self.option
            label = " ".join(option["text"])
            if option["group"] == "EXISTING TAGS" and option["attrs"].get("value"):
                self.styles.append(re.sub(r"\s*\(\d+ votes?\)$", "", label).strip())
            if self.selects and self.selects[-1].get("id") == "genreselect" and "selected" in option["attrs"]:
                self.selected_genre = (parse_qs(urlsplit(option["attrs"].get("value", "")).query).get("t"), label)
            self.option = None
        if tag == "optgroup":
            self.group = ""
        if tag == "select" and self.selects:
            self.selects.pop()
        if tag == "strong":
            self.strong = max(0, self.strong - 1)
        if tag == "table":
            self.discography = [level for level in self.discography if level < self.tables]
            self.tables = max(0, self.tables - 1)
        if tag == "ul":
            self.genre_lists = [level for level in self.genre_lists if level < self.lists]
            self.lists = max(0, self.lists - 1)


def listing_data(page, genre, month=None):
    identifier, label = GENRES[genre]
    expected_path = f"/newreleases/{genre}/" + (f"{month}/" if month else "")
    modern = (page.canonical is not None and page.canonical.path == expected_path and
              page.current_genres == {genre})
    if not modern and (month or page.selected_genre != ([identifier], label)):
        raise ValueError(f"Sputnikmusic listing is not the selected {label} genre")
    found = {}
    for link in page.links:
        identifier = album_id(link["href"])
        parts = native_path(link["href"])
        if not identifier and link["release_tile"] and parts and re.fullmatch(r"/review/[1-9]\d*/.*", parts.path):
            identifier = link.get("image_album_id")
        if link["release_tile"] and link["month"] and not identifier:
            raise ValueError("Sputnikmusic release tile lacks a native album identifier")
        if identifier and link["month"] and (month is None or link["month"] == month):
            found.setdefault(identifier, set()).add(link["month"])
    if not found:
        raise ValueError("Sputnikmusic listing exposes no dated release links; markup may have changed")
    return found


def parse_listing(document, genre="post-rock"):
    return listing_data(Page(document), genre)


def title_release_type(title):
    for kind, pattern in (("ep", r"\bEP\b|\bE\.P\."), ("single", r"\(single\)|\[single\]"),
                          ("demo", r"[\[(]demo\b"),
                          ("live", r"\(live\)|\blive (?:at|in|from)\b"),
                          ("reissue", r"\b(?:reissue|repress|remastered|re-?recordings|anniversary edition|deluxe edition)\b")):
        if re.search(pattern, title, re.I):
            return kind
    return "album"


def indexed_sections(document, label, indexed_on):
    month_heading = re.compile(
        rf"(?:All )?New {label} Albums (?:Released in|of) ([A-Za-z]+) (\d{{4}})", re.I
    )
    week_heading = re.compile(
        r"Out Last Week\s+([A-Za-z]{3}) (\d{1,2})\s*[-–—]\s*([A-Za-z]{3}) (\d{1,2})", re.I
    )
    sections = INDEX_HEADING.split(document)
    for heading, content in zip(sections[1::2], sections[2::2]):
        heading = heading.strip().rstrip("|").strip()
        monthly = month_heading.fullmatch(heading)
        if monthly and (month := MONTHS.get(monthly[1].lower())):
            year = int(monthly[2])
            if (year, month) <= (indexed_on.year, indexed_on.month):
                yield year, f"{year:04d}-{month:02d}", False, content
        weekly = week_heading.fullmatch(heading)
        if weekly:
            start_month = MONTH_ABBREVIATIONS.get(weekly[1].lower())
            end_month = MONTH_ABBREVIATIONS.get(weekly[3].lower())
            if start_month is None or end_month is None:
                continue
            end_year = indexed_on.year - (end_month > indexed_on.month)
            end = date(end_year, end_month, int(weekly[4]))
            start = date(end_year - (start_month > end_month), start_month, int(weekly[2]))
            if (end - start).days not in (6, 7) or not 0 <= (indexed_on - end).days <= 14:
                continue
            if start.year == end.year:
                month = end.isoformat()[:7] if start.month == end.month else ""
                yield end.year, month, True, content


def indexed_cards(page, label, indexed_on):
    """Use the listing's card labels and month headings as published."""
    monthly_cards, weekly_cards = {}, {}
    for year, month, weekly, content in indexed_sections(page["full_content"], label, indexed_on):
        for card in INDEX_CARD.finditer(content):
            parts = native_path(card[2])
            review = parts and re.fullmatch(r"/review/([1-9]\d*)(?:/.*)?", parts.path)
            identifier = album_id(card[2])
            if not identifier and not review:
                continue
            href = BASE + parts.path
            if parts.path == "/soundoff.php":
                href += f"?albumid={identifier}"
            text = unescape(re.sub(r"\\([^\w\s])", r"\1", card[1]))
            caption, marker, details = text.partition(" album cover")
            if not marker:
                continue
            names = [(caption[:m.start()].strip(), caption[m.end():].strip())
                     for m in re.finditer(r" - ", caption)]
            if len(names) != 1:
                names = [(artist, album) for artist, album in names if f"{artist} {album}" in details]
            if len(names) != 1 or not all(names[0]):
                continue
            artist, album = names[0]
            key = (artist.casefold(), album.casefold(), year)
            entry = (artist, album, year, month, identifier, href)
            if weekly:
                weekly_cards[key] = entry
            else:
                monthly_cards[key, month] = entry
    monthly_names = {key for key, _ in monthly_cards}
    return list(monthly_cards.values()) + [
        entry for key, entry in weekly_cards.items() if key not in monthly_names
    ]


def collect_indexed_sputnik(client, years, existing, genres, excluded=()):
    from update import album_key, prepare

    urls = {genre: f"{BASE}/newreleases/{genre}/" for genre in genres}
    try:
        pages = client.fetch_indexed_sputnik(list(urls.values()))
    except (ValueError, KeyError, TypeError, OSError) as error:
        return [], [f"Sputnikmusic index: {error}"]

    saved_by_name, saved_by_id = defaultdict(list), {}
    for row in existing:
        saved_by_name[album_key(row["artist"], row["album"])].append(row)
        for identifier in row.get("source_ids", ()):
            saved_by_id[identifier] = row
    excluded_names = {album_key(row["artist"], row["album"]) for row in excluded}
    excluded_ids = {source_id for row in excluded for source_id in row.get("source_ids", ())}
    rows, warnings = [], []
    today = date.today()
    for genre, url in urls.items():
        try:
            page = pages.get(url)
            if not page or not isinstance(page.get("full_content"), str):
                raise ValueError("the index returned no full listing")
            timestamp = page.get("acquired_at")
            if not isinstance(timestamp, str):
                raise ValueError("the indexed copy has no acquisition date")
            indexed_on = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).date()
            if not -1 <= (today - indexed_on).days <= MAX_INDEX_AGE_DAYS:
                raise ValueError(f"indexed copy from {indexed_on} is outside the {MAX_INDEX_AGE_DAYS}-day window")
            label = GENRES[genre][1]
            cards = indexed_cards(page, label, indexed_on)
            if not cards:
                raise ValueError(f"indexed copy from {indexed_on} has no readable release cards")
        except (ValueError, KeyError, TypeError) as error:
            warnings.append(f"Sputnikmusic {genre}: {error}")
            continue
        start = len(rows)
        for artist, album, year, month, identifier, href in cards:
            name = album_key(artist, album)
            digest = sha256(name.encode()).hexdigest()[:16]
            source_id = f"sputnikmusic:{identifier}" if identifier else f"sputnikmusic-list:{genre}:{digest}"
            saved = saved_by_name[name]
            match = saved_by_id.get(source_id) or (saved[0] if len(saved) == 1 else None)
            if match:
                year = match["year"]
            if (year not in years or source_id in excluded_ids or title_release_type(album) != "album"
                    or (not match and (saved or name in excluded_names))
                    or (match and match.get("release_type", "album") != "album")):
                continue
            row = prepare(match or {"artist": artist, "album": album, "year": year,
                                    "release_date": month, "date_status": "reported" if month else "unknown"})
            row["source_ids"] = sorted(set(row["source_ids"]) | {source_id})
            row["source_urls"] = sorted(set(row["source_urls"]) | {url, href})
            row["styles"] = sorted(set(row["styles"]) | {label})
            rows.append(row)
        print(f"Sputnikmusic {genre}: index {indexed_on}, {len(cards)} cards, {len(rows) - start} release observations",
              file=sys.stderr, flush=True)
    print(f"Sputnikmusic: {len(rows)} release observations", file=sys.stderr, flush=True)
    return rows, warnings


def discover_listings(client, genre, years):
    """Read the public genre page and the linked month archive within the requested years."""
    root = BASE + f"/newreleases/{genre}/"
    legacy = BASE + "/newreleases.php?t=" + GENRES[genre][0]
    errors = []
    try:
        page = Page(client.get(root))
        rolling = listing_data(page, genre)
        url = root
    except (ValueError, KeyError, TypeError, OSError) as error:
        if getattr(error.__cause__, "code", None) in {401, 403, 429} or "Access challenge at" in str(error):
            return [], [f"Sputnikmusic {genre} listing: {error}"]
        try:
            page = Page(client.get(legacy))
            rolling = listing_data(page, genre)
            url = legacy
        except (ValueError, KeyError, TypeError, OSError) as legacy_error:
            return [], [f"Sputnikmusic {genre} listing: {error}; legacy listing: {legacy_error}"]
    listings = [(url, rolling)]
    covered = {month for months in rolling.values() for month in months}
    visited = set(covered)
    pending = set()

    def collect_month_links(document):
        for link in document.links:
            parts = native_path(link["href"])
            match = re.fullmatch(rf"/newreleases/{genre}/([1-9]\d{{3}}-(?:0[1-9]|1[0-2]))/", parts.path) if parts else None
            if match and int(match[1][:4]) in years and match[1] not in visited:
                pending.add(match[1])

    collect_month_links(page)
    while pending:
        month = max(pending)
        pending.remove(month)
        visited.add(month)
        url = root + month + "/"
        try:
            page = Page(client.get(url))
            listings.append((url, listing_data(page, genre, month)))
            collect_month_links(page)
        except (ValueError, KeyError, TypeError, OSError) as error:
            errors.append(f"Sputnikmusic {genre} archive {month}: {error}")
            if getattr(error.__cause__, "code", None) in {401, 403, 429} or "Access challenge at" in str(error):
                break
    return listings, errors


def parse_album(document, identifier):
    page = Page(document)
    identity, band_url = None, None
    for link in page.links:
        parts = native_path(link["href"])
        if not parts:
            continue
        if re.fullmatch(r"/bands/[^/]+/[1-9]\d*/?", parts.path) and band_url is None:
            band_url = BASE + parts.path
        if parts.path == "/digging.php":
            query = parse_qs(parts.query)
            if query.get("a") == [str(identifier)] and query.get("band_name") and query.get("album_name"):
                identity = (query["band_name"][0], query["album_name"][0])
    text = " ".join(page.text)
    match = (re.fullmatch(r"(?:[A-Za-z]+\s+(?:\d{1,2},?\s+)?)?([1-9]\d{3})", " ".join(page.release_text))
             if page.release_text else re.search(r"\bRelease Date:\s*([1-9]\d{3})\b", text))
    if not identity or not all(value.strip() for value in identity) or not band_url or not match:
        raise ValueError("Sputnikmusic album lacks matching identity, artist link or release year")
    year = int(match[1])
    date(year, 1, 1)
    return {"artist": identity[0], "album": identity[1], "year": year, "band_url": band_url}


def parse_band(document):
    page = Page(document)
    styles, types = list(page.styles), {}
    for link in page.links:
        parts = native_path(link["href"])
        if parts and link["genre_tag"] and re.fullmatch(r"/genre/[1-9]\d*/[^/]+/?", parts.path) and link["text"]:
            styles.append(link["text"])
        identifier = album_id(link["href"])
        if identifier and link["discography"] and link["text"]:
            types[identifier] = link["kind"]
    if not types:
        raise ValueError("Sputnikmusic artist page exposes no discography entries")
    return sorted(set(styles)), types


def collect_sputnik(client, years, existing=(), genres=("post-rock",)):
    rows, errors, candidates, bands, saved_years = [], [], {}, {}, {}
    listing_urls, listing_styles = {}, {}
    for genre in genres:
        _, label = GENRES[genre]
        listings, warnings = discover_listings(client, genre, years)
        errors.extend(warnings)
        for url, listed in listings:
            for identifier, months in listed.items():
                if any(int(month[:4]) in years for month in months):
                    candidates.setdefault(identifier, set()).update(months)
                    listing_urls.setdefault(identifier, set()).add(url)
                    listing_styles.setdefault(identifier, set()).add(label)
    for row in existing:
        if int(row["year"]) in years:
            for source_id in row.get("source_ids", []):
                match = re.fullmatch(r"sputnikmusic:([1-9]\d*)", source_id)
                if match:
                    identifier = int(match[1])
                    candidates.setdefault(identifier, set())
                    saved_years[identifier] = int(row["year"])
                    for genre, (number, label) in GENRES.items():
                        root = BASE + f"/newreleases/{genre}/"
                        legacy = BASE + "/newreleases.php?t=" + number
                        for url in row.get("source_urls", []):
                            if url == legacy or url == root or re.fullmatch(re.escape(root) + r"\d{4}-\d{2}/", url):
                                listing_urls.setdefault(identifier, set()).add(url)
                                listing_styles.setdefault(identifier, set()).add(label)
    for identifier, months in sorted(candidates.items()):
        url = BASE + "/soundoff.php?albumid=" + str(identifier)
        try:
            record = parse_album(client.get(url), identifier)
            if record["year"] not in years and identifier not in saved_years:
                continue
            band_url = record.pop("band_url")
            if band_url not in bands:
                bands[band_url] = parse_band(client.get(band_url))
            styles, types = bands[band_url]
            if identifier not in types:
                raise ValueError("Album ID is absent from its artist's discography")
            value = str(record["year"])
            if len(months) == 1 and next(iter(months)).startswith(value + "-"):
                value = next(iter(months))
            kind = types[identifier]
            if kind == "album":
                for label, pattern in (("ep", r"\bEP\b|\bE\.P\."), ("single", r"\(single\)|\[single\]"),
                                       ("live", r"\(live\)|\blive (?:at|in|from)\b"),
                                       ("reissue", r"\b(?:reissue|repress|remastered)\b")):
                    if re.search(pattern, record["album"], re.I):
                        kind = label
                        break
            record.update(release_date=value, date_candidates=[str(record["year"]), value],
                          date_status="reported", release_type=kind,
                          styles=sorted(set(styles) | listing_styles.get(identifier, set())), source_ids=[f"sputnikmusic:{identifier}"],
                          source_urls=[url, band_url] + sorted(listing_urls.get(identifier, set())), notes="Sputnikmusic genres are artist-level tags.")
            # Keep the discovery bucket when an upstream year changes, and let the
            # shared merger retain the contradictory original-date claim.
            record["year"] = saved_years.get(identifier, record["year"])
            rows.append(record)
        except (ValueError, KeyError, TypeError, OSError) as error:
            errors.append(f"Sputnikmusic album {identifier}: {error}")
    print(f"Sputnikmusic: {len(rows)} release observations", file=sys.stderr, flush=True)
    return rows, errors
