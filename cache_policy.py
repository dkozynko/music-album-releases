"""Cache intervals for public release data and Last.fm artist metrics."""

from datetime import date
import time
from urllib.parse import parse_qs


def fresh(path, *, weekly=False):
    saved = path.stat().st_mtime
    if weekly:
        # A late Actions start should not push the next refresh to day eight.
        return 0 <= (date.today() - date.fromtimestamp(saved)).days < 7
    return time.time() - saved < 86400


def is_metadata(parts):
    """Keep discovery live by default, including new sources and pagination."""
    host, path = parts.hostname, parts.path
    if host == "api.discogs.com":
        return path.startswith(("/masters/", "/releases/"))
    if host.endswith(".bandcamp.com"):
        return path.startswith("/album/")
    if host == "postrocknation.com" or host.endswith(".postrocknation.com"):
        return path.startswith(("/bands/", "/albums/")) or path in ("", "/")
    if host == "musicbrainz.org":
        return parse_qs(parts.query).get("query", [""])[0].startswith("(artist:")
    return host == "itunes.apple.com"
