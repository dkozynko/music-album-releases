"""Publish Last.fm metadata from GitHub Actions against the latest main CSVs."""

import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

import lastfm
import update


CATALOG = "releases/post-rock"


def refresh(output, cache, *, missing_only):
    rows = update.read_catalog(output)
    if not rows:
        raise ValueError("No catalog rows found")
    before = [(r["lastfm_artist_tags"], r["lastfm_listeners"]) for r in rows]
    warnings = lastfm.enrich(rows, {r["year"] for r in rows}, cache, missing_only=missing_only)
    for warning in warnings:
        print("Warning:", warning)
    changed = [r for r, old in zip(rows, before) if (r["lastfm_artist_tags"], r["lastfm_listeners"]) != old]
    years = {r["year"] for r in changed} | {r["year"] for r in rows if update.from_russia(r)}
    print(f"Last.fm: updated {len(changed)} albums across {len(years)} years")
    if years:
        update.write_catalog(output, rows, years)
    return years, warnings


def git(*args, index=None):
    env = dict(os.environ)
    env.pop("LASTFM_API_KEY", None)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.check_output(["git", *args], env=env).decode().rstrip("\n")


def publish(*, missing_only):
    """Retry a rejected push by applying the cached API results to newer CSVs."""
    for attempt in range(3):
        git("fetch", "--no-tags", "origin", "refs/heads/main")
        parent = git("rev-parse", "FETCH_HEAD")
        with TemporaryDirectory() as folder:
            output = Path(folder)
            index = output / "index"
            for name in git("ls-tree", "--name-only", parent + ":" + CATALOG).splitlines():
                if name == "excluded.json" or re.fullmatch(r"[0-9]{4}\.csv", name):
                    (output / name).write_text(git("show", f"{parent}:{CATALOG}/{name}") + "\n", encoding="utf-8")
            years, warnings = refresh(output, Path(".cache/http"), missing_only=missing_only)
            if not years:
                return warnings
            git("read-tree", parent, index=index)
            files = [f"{year}.{ext}" for year in sorted(years) for ext in ("csv", "md", "html")]
            if (output / "excluded.json").exists():
                files.append("excluded.json")
            for name in files:
                blob = git("hash-object", "-w", "--no-filters", str(output / name))
                git("update-index", "--add", "--cacheinfo", f"100644,{blob},{CATALOG}/{name}", index=index)
            tree = git("write-tree", index=index)
            commit = git("commit-tree", tree, "-p", parent, "-m", "Update Last.fm artist tags and listeners")
        try:
            git("push", "origin", commit + ":refs/heads/main")
            print("Published Last.fm metadata", commit)
            return warnings
        except subprocess.CalledProcessError:
            if attempt == 2 or git("ls-remote", "origin", "refs/heads/main").split()[0] == parent:
                raise
            print("main advanced during Last.fm lookup. Reapplying results to the latest catalog.")


if __name__ == "__main__":
    if os.environ.get("GITHUB_REF") != "refs/heads/main" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("This publisher runs only on main in GitHub Actions")
    if not os.environ.get("LASTFM_API_KEY", "").strip():
        raise SystemExit("LASTFM_API_KEY is missing")
    warnings = publish(missing_only=os.environ.get("GITHUB_EVENT_NAME") == "push")
    if any(warning.startswith("Last.fm: stopped") for warning in warnings):
        raise SystemExit("Last.fm stopped before completing the artist refresh")
