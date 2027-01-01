"""Last.fm artist tags and listener counts."""

from contextlib import contextmanager
import hashlib
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unicodedata
from urllib.parse import parse_qs, quote_plus, unquote, unquote_plus, urljoin, urlsplit

from cache_policy import fresh


BASE = 'https://www.last.fm'
VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}
EMPTY = re.compile(r'(?:this artist has no tags(?: yet)?|no tags (?:have been added|yet)|be the first to tag this artist)', re.I)


class Unavailable(ValueError):
    """Service/network/challenge failure, rather than an unknown artist."""


class InvalidAPIKey(Unavailable):
    """A rejected API credential must stop the batch immediately."""


def artist_key(artist):
    return ' '.join(unicodedata.normalize('NFKC', artist).split()).casefold()


def listener_count(value):
    text = str(value).strip() if type(value) in {int, str} else ''
    return int(text) if re.fullmatch(r'[0-9]{1,15}', text) else None


def artist_url(artist):
    return BASE + '/music/' + quote_plus(artist.strip(), safe='') + '/+tags'


def tag_list(values):
    if isinstance(values, str):
        values = json.loads(values) if values else []
    if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
        raise ValueError('Expected a list of Last.fm tag strings')
    result = {}
    for value in sorted({' '.join(html.unescape(v).split()) for v in values}, key=lambda v: (v.casefold(), v)):
        if value:
            result.setdefault(value.casefold(), value)
    return list(result.values())


def checked_artist_url(value, artist, page=None, allow_root=False):
    parts = urlsplit(urljoin(artist_url(artist), value))
    path = parts.path.strip('/').split('/')
    if (parts.scheme != 'https' or parts.hostname not in {'www.last.fm', 'last.fm'} or
            parts.username or parts.password or parts.port not in {None, 443} or
            not (len(path) == 3 and unquote(path[2]) == '+tags' or allow_root and len(path) == 2) or
            path[0] != 'music' or
            artist_key(unquote_plus(path[1])) != artist_key(artist)):
        raise ValueError('Last.fm response is not the requested artist tags page')
    number = parse_qs(parts.query).get('page', ['1'])
    if len(number) != 1 or not number[0].isdigit() or int(number[0]) < 1:
        raise ValueError('Invalid Last.fm pagination')
    if page is not None and int(number[0]) != page:
        raise ValueError('Last.fm pagination did not advance')
    return artist_url(artist) + ('?page=' + number[0] if int(number[0]) > 1 else '')


class TagPage(HTMLParser):
    def __init__(self, document):
        super().__init__(convert_charrefs=True)
        self.stack, self.tags, self.text, self.next = [], [], [], []
        self.title, self.headings = [], []
        self.canonical = ''
        self.anchor = None
        self.hidden = 0
        self.feed(document)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        classes = set((attrs.get('class') or '').split())
        if tag not in VOID:
            self.stack.append((tag, classes))
        if tag in {'script', 'style'}:
            self.hidden += 1
        if self.hidden:
            return
        rel = (attrs.get('rel') or '').split()
        if tag == 'link' and 'canonical' in rel:
            self.canonical = attrs.get('href', '')
        if tag in {'a', 'link'} and ('next' in rel or any('pagination-next' in labels for _, labels in self.stack)):
            if attrs.get('href') and not any('disabled' in labels for _, labels in self.stack):
                self.next.append(attrs['href'])
        if tag == 'a' and any('tags-list--global' in labels for _, labels in self.stack):
            target = urlsplit(urljoin(BASE, attrs.get('href', '')))
            if target.hostname in {'www.last.fm', 'last.fm'} and re.fullmatch(r'/tag/[^/]+/?', target.path):
                self.anchor = []

    def handle_data(self, value):
        if not self.hidden and value.strip():
            self.text.append(value.strip())
            if any(name == 'title' for name, _ in self.stack):
                self.title.append(value.strip())
            if any(name == 'h1' for name, _ in self.stack):
                self.headings.append(value.strip())
            if self.anchor is not None:
                self.anchor.append(value)

    def handle_endtag(self, tag):
        if tag in {'script', 'style'}:
            self.hidden = max(0, self.hidden - 1)
        if tag == 'a' and self.anchor is not None:
            self.tags.append(''.join(self.anchor))
            self.anchor = None
        positions = [i for i, (name, _) in enumerate(self.stack) if name == tag]
        if positions:
            self.stack = self.stack[:positions[-1]]


def page_details(page, status):
    title = ' '.join(page.title)[:160] or '(missing)'
    return f'HTTP {status if status is not None else "unknown"}; title={json.dumps(title, ensure_ascii=False)}'


def blocking_error(page, status=None, include_challenge=True):
    title = ' '.join(page.title)
    details = page_details(page, status)
    if include_challenge and re.fullmatch(r'Client Challenge|Just a moment\.*|Prove your humanity|Access Denied', title, re.I):
        return Unavailable(f'Last.fm access challenge ({details})')
    if status in {403, 429}:
        reason = 'access denied' if status == 403 else 'rate limited'
        return Unavailable(f'Last.fm {reason} ({details})')
    error = re.search(r'\bError\s+(5\d\d)\b', ' '.join(page.text), re.I) if not page.canonical else None
    unavailable = not page.canonical and re.search(r'temporarily unavailable', title + ' '.join(page.headings), re.I)
    if error or unavailable or status is not None and status >= 500:
        code = error[1] if error else str(status) if status is not None and status >= 500 else 'unknown'
        return Unavailable(f'Last.fm service error {code} ({details})')
    return None


def parse_tags(document, artist, page_number):
    page = TagPage(document)
    error = blocking_error(page)
    if error:
        raise error
    if not page.canonical:
        raise ValueError('Last.fm artist-page identity is missing')
    checked_artist_url(page.canonical, artist, allow_root=True)
    tags = tag_list(page.tags)
    if not tags and not EMPTY.search(' '.join(page.text)):
        raise ValueError('Last.fm did not expose artist tags or an explicit empty result')
    following = {checked_artist_url(url, artist, page_number + 1) for url in page.next}
    if len(following) > 1:
        raise ValueError('Conflicting Last.fm next-page links')
    return tags, next(iter(following), None)


def read_artist(page, artist, timeout=20, *, render_timeout=None):
    from playwright.sync_api import Error
    render_timeout = timeout if render_timeout is None else render_timeout
    url, number, tags, seen = artist_url(artist), 1, [], set()
    while url:
        status, stage = None, 'navigation'
        try:
            response = page.goto(url, wait_until='domcontentloaded', timeout=timeout * 1000)
            status = response.status if response else None
            stage = 'rendering'
            initial = TagPage(page.content())
            error = blocking_error(initial, status, include_challenge=False)
            if error:
                raise error
            if status is not None and status >= 400:
                raise ValueError(f'Last.fm artist page unavailable ({page_details(initial, status)})')
            page.wait_for_function("""() => document.querySelector('.tags-list--global .tag a') ||
                /this artist has no tags|no tags (?:have been added|yet)|be the first to tag this artist/i.test(document.body.innerText)""", timeout=render_timeout * 1000)
            checked_artist_url(page.url, artist, number)
            document = page.content()
        except Error as error:
            try:
                current = TagPage(page.content())
            except Error:
                current = TagPage('')
            blocked = blocking_error(current, status)
            if blocked:
                raise blocked from error
            details = page_details(current, status)
            if stage == 'navigation' or page.is_closed():
                raise Unavailable(f'Last.fm browser navigation failed ({details})') from error
            raise ValueError(f'Last.fm artist tags missing from rendered page ({details})') from error
        if len(document.encode('utf-8')) > 10_000_000:
            raise ValueError('Last.fm artist page exceeds 10 MB')
        batch, following = parse_tags(document, artist, number)
        fingerprint = tuple(batch)
        if fingerprint in seen:
            raise ValueError('Last.fm pagination repeated a tag page')
        seen.add(fingerprint)
        tags.extend(batch)
        url, number = following, number + 1
        if url:
            time.sleep(1.1)
    return tag_list(tags)


def cache_path(cache_dir, artist, metric='tags'):
    folder = 'lastfm-artists' if metric == 'tags' else 'lastfm-listeners'
    return Path(cache_dir) / folder / (hashlib.sha256(artist_key(artist).encode()).hexdigest() + '.json')


def save_cache(cache_dir, artist, value, metric='tags'):
    path = cache_path(cache_dir, artist, metric)
    path.parent.mkdir(parents=True, exist_ok=True)
    value = tag_list(value) if metric == 'tags' else listener_count(value)
    payload = {'artist': artist, 'url': artist_url(artist), metric: value}
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(payload, stream, ensure_ascii=False)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def collect_metric(artists, cache_dir, metric, reader, errors, offline, refresh, interval=0, *, weekly=False):
    description = 'tags' if metric == 'tags' else 'listener counts'
    normalize = tag_list if metric == 'tags' else listener_count
    results, pending = {}, []
    for key, artist in sorted(artists.items()):
        path = cache_path(cache_dir, artist, metric)
        try:
            snapshot = json.loads(path.read_text(encoding='utf-8'))
            if artist_key(snapshot['artist']) != key or snapshot['url'] != artist_url(snapshot['artist']):
                raise ValueError('Cached Last.fm artist identity differs')
            cached = normalize(snapshot[metric])
            if cached is not None and (offline or not refresh and fresh(path, weekly=weekly)):
                results[key] = cached
                continue
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if reader is not None:
            pending.append((key, artist))
        elif offline and metric == 'tags':
            errors.append(f'Last.fm artist {artist}: no valid cached artist tags; kept previous tags')
    if not pending:
        return results, True

    try:
        with reader() as fetch:
            failures = 0
            for index, (key, artist) in enumerate(pending):
                try:
                    value = fetch(artist)
                    save_cache(cache_dir, artist, value, metric)
                    results[key] = value
                    detail = f'{len(value)} tags' if metric == 'tags' else f'{value} listeners'
                    failures = 0
                except (ValueError, OSError) as error:
                    errors.append(f'Last.fm artist {artist}: {error}; kept previous {description}')
                    detail = str(error)
                    if isinstance(error, InvalidAPIKey):
                        errors.append('Last.fm: stopped because the API key was rejected')
                        print('Last.fm: API key rejected; stopped artist refresh', file=sys.stderr, flush=True)
                        return results, False
                    failures = failures + 1 if isinstance(error, Unavailable) else 0
                print(f'Last.fm: checked {index + 1}/{len(pending)} artists; {artist}: {detail}', file=sys.stderr, flush=True)
                if failures >= 3:
                    errors.append(f'Last.fm: stopped after 3 service failures; kept previous {description} for {len(pending) - index - 1} remaining artists')
                    return results, False
                if interval:
                    time.sleep(interval)
    except (ValueError, OSError) as error:
        errors.append(f'Last.fm source: {error}; kept previous artist {description}')
        return results, False
    return results, True


@contextmanager
def browser_tags():
    from reddit_browser import RedditBrowser
    with tempfile.TemporaryDirectory(prefix='music-album-releases-lastfm-') as profile:
        with RedditBrowser(profile, headless=True) as browser:
            yield lambda artist: read_artist(browser.page, artist)


def fill_known_artists(rows):
    """Share unambiguous artist metadata across albums, including offline imports."""
    for field in ('lastfm_artist_tags', 'lastfm_listeners'):
        values = {}
        for row in rows:
            value = row.get(field)
            if value is not None and value != []:
                key = artist_key(row['artist'])
                if values.setdefault(key, value) != value:
                    values[key] = None
        for row in rows:
            value = values.get(artist_key(row['artist']))
            if value is not None and row.get(field) in (None, []):
                row[field] = list(value) if field == 'lastfm_artist_tags' else value


def enrich(rows, years, cache_dir, offline=False, refresh=False, *, missing_only=False, weekly=False):
    if missing_only:
        fill_known_artists(rows)
    selected = [r for r in rows if r['year'] in years]
    tag_artists = {artist_key(r['artist']): r['artist'] for r in selected
                   if not missing_only or not r.get('lastfm_artist_tags')}
    listener_artists = {artist_key(r['artist']): r['artist'] for r in selected
                        if not missing_only or r.get('lastfm_listeners') is None}
    if missing_only:
        print(f'Last.fm: missing tags for {len(tag_artists)} artists, counts for {len(listener_artists)}', flush=True)
    errors = []
    api_key = os.environ.get('LASTFM_API_KEY', '').strip()
    client = None

    @contextmanager
    def api_reader(method, read):
        nonlocal client
        if client is None:
            from lastfm_api import ArtistTagsClient
            client = ArtistTagsClient(api_key)
        print(f'Last.fm: using {method} API', file=sys.stderr, flush=True)
        yield getattr(client, read)

    tag_reader = None
    if not offline:
        tag_reader = (lambda: api_reader('artist.getTopTags', 'get_tags')) if api_key else browser_tags
    tags, available = collect_metric(tag_artists, cache_dir, 'tags', tag_reader, errors, offline, refresh,
                                     interval=1.1 if tag_reader is browser_tags else 0, weekly=weekly or missing_only)
    listeners_reader = None
    if not offline and api_key and available:
        listeners_reader = lambda: api_reader('artist.getInfo', 'get_listeners')
    listeners, _ = collect_metric(listener_artists, cache_dir, 'listeners', listeners_reader, errors, offline, refresh,
                                  weekly=weekly or missing_only)
    for row in rows:
        key = artist_key(row['artist'])
        if key in tags and (not missing_only or not row.get('lastfm_artist_tags')):
            row['lastfm_artist_tags'] = list(tags[key])
        if key in listeners and (not missing_only or row.get('lastfm_listeners') is None):
            row['lastfm_listeners'] = listeners[key]
    return errors
