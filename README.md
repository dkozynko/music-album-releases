# Music album releases

A personal post-rock / post-metal album calendar: **one album per row**, a script-owned CSV for each year, and Markdown and browser HTML rendered from that CSV.

**[Open the compact browser view](https://dkozynko.github.io/music-album-releases/).** It uses the full browser width, smaller 13px table text and sticky column headings. Last.fm artist tags appear before Styles in CSV, Markdown and HTML. Artist and album share one **Release** column (`Artist — Album`): a 40-character preview on GitHub, or a fixed 300px column in the browser view, with full text on hover. Date, Added and Release stay visible while scrolling horizontally on desktop; tags remain complete on one line. The CSV keeps separate artist and album fields. Year links and CSV downloads are at the top of each page.

`"genres": ["post-rock", "post-metal"]` in [`sources.json`](sources.json) discovers either style, including albums tagged with both. Discogs searches each style separately and combines editions before fetching masters; MusicBrainz searches with OR; Bandcamp accepts either tag; Sputnikmusic reads both genre listings. Shared albums keep one row. Older configurations without `genres` retain post-rock discovery. The shared files stay in `releases/post-rock/` to preserve existing links.

The updater excludes Russian releases from CSV, Markdown and HTML before publication. It checks [Discogs markets](https://support.discogs.com/hc/en-us/articles/360005006754-Database-Guidelines-7-Country) across original editions. A Russia-only market qualifies, ignoring unknown and worldwide entries, reissues, represses and remasters. A Russian edition alongside a different national market is insufficient by itself. Artist locations from Bandcamp, MusicBrainz, Post-Rock Nation and Reddit also qualify, even on foreign labels. When the location is unknown, exact country tags such as `Russia` and `russian` are fallback evidence. Names, titles, language and partial tag matches are ignored. Unknown origins remain visible.

The CSV keeps `discogs_countries` separate from `artist_location` and `location_source`. A sourced `artist_location` in `corrections.json` can disambiguate artists who share Last.fm tags. The updater records excluded identities and reasons in `excluded.json` so that partial updates cannot bring the same albums back. A mistaken exclusion can be cleared by removing its entry there after correcting the source data.

The CSV column `added_date` (**Added**) uses UTC dates. New albums get their date of entry. When an album with only a year or no release date first gains a release month or day, **Added** changes to the date of that update so the album resurfaces in the calendar. Routine refreshes, day corrections and Last.fm updates leave it alone. Older CSVs can recover their original entry dates from Git history. Unrecoverable dates remain empty.

### Finding missing release dates

Daily imports run the date lookup after merging sources when `"release_dates": true`. To run just that step on existing albums, use `python3 update.py --dates-only --year 2025 2026`. No keys are required. The lookup searches [MusicBrainz release groups](https://musicbrainz.org/doc/MusicBrainz_API/Search/ReleaseGroupSearch) by artist and album without genre restrictions. It uses the earliest release of one matching album and ignores title-track singles. If no match or precise date exists, it checks [Apple Music via the iTunes Search API](https://developer.apple.com/library/archive/documentation/AudioVideo/Conceptual/iTuneSearchAPI/Searching.html) for a unique, multi-track album. Apple searches are spaced at least 3.2 seconds apart and cached for a week.

The script compares normalized artist and title credits, requires the same year, and records the source link and date in the CSV. It skips competing matches, earlier originals, non-albums, existing date conflicts and corrected dates. Store dates describe digital releases and can differ from physical editions. `--offline` reuses cached responses and `--refresh` requests fresh data.

Markdown tables keep wrapping disabled so each album occupies one visual line on GitHub. They use supported `<sub>` formatting as a compact-text workaround (12px with GitHub's current default styling), preserving all values and source links. GitHub [strips custom CSS](https://github.com/github/markup#github-markup) and still limits the surrounding article width; use the compact browser view for the full-width layout and fixed headings. The generated `YYYY.html` files are self-contained and can also be opened directly in a browser without a server or extra dependencies.

The `styles` column includes available Discogs styles, MusicBrainz tags, Bandcamp tags, Post-Rock Nation artist tags and Sputnikmusic listing genres. Tags from matching albums and editions are combined, sorted and deduplicated across case/spacing/hyphen variations. Already-cached Discogs metadata also supplies tags for saved albums that no longer match discovery filters. Source labels are preserved. Bandcamp's free-form tags can also be descriptive or geographic. Missing tags remain `[]` in CSV and `—` in Markdown. Earlier CSV files without this column are read and upgraded automatically on the next update.

The separate `lastfm_artist_tags` column contains **only the artist/band's Last.fm tags**. With `LASTFM_API_KEY` configured, the updater uses Last.fm's official `artist.getTopTags` API; otherwise it can read public artist tag pages using headless Chrome. These are not album tags and are never mixed into `styles`. No Last.fm user login is needed. Earlier CSV schemas are upgraded automatically.

- [2026 browser view](https://dkozynko.github.io/music-album-releases/releases/post-rock/2026.html) · [Markdown](releases/post-rock/2026.md) · [CSV](releases/post-rock/2026.csv)
- [2025 browser view](https://dkozynko.github.io/music-album-releases/releases/post-rock/2025.html) · [Markdown](releases/post-rock/2025.md) · [CSV](releases/post-rock/2025.csv)

## Run

Requires **Python 3.10+**. The core updater uses the standard library, with no database or server. Bandcamp uses the system **curl** when available; otherwise Python's HTTP client is used and may receive access challenges. Reddit's browser mode additionally needs **Playwright and Google Chrome**; see the setup below. An API mode is also available.

```sh
python3 update.py --year 2026
```

Several years in one run:

```sh
python3 update.py --year 2025 2026
```

Without `--year`, the updater uses the current year. Run it again to discover releases and refresh metadata. It writes `releases/post-rock/YYYY.csv`, `YYYY.md` and `YYYY.html`, plus an index pointing to the latest available year. Previous albums survive when a source disappears. Older style-first CSV headers are read automatically and reordered without changing their values on the next write.

```sh
python3 update.py --year 2026 --offline       # Cached source responses only
python3 update.py --year 2026 --refresh       # Refresh source caches now
python3 update.py --year 2026 --render-only   # Markdown/HTML from CSV; no network or CSV edits
.venv/bin/python update.py --year 2025 2026 --lastfm-only  # Refresh only saved artists' Last.fm tags
python3 -m unittest discover -s tests -v
```

The first online run takes longer because it reads individual Discogs records and Bandcamp album pages. The local default caches most public responses in the ignored `.cache/http/` directory for 24 hours. Use `--daily` to apply the schedule below. Requests are sequential, at least 1.1 seconds apart; unauthenticated Discogs requests are spaced 2.5 seconds apart to stay below 25/minute. Temporary rate limits are retried. A 403 is reported, never bypassed.

If a source fails, existing albums remain, successful sources can still update the files, and the command exits **1** with warnings. A clean update exits **0**. Malformed local input or a missing corrections file aborts before outputs are written. Source-reported exclusions persist in script-owned `releases/post-rock/excluded.json`, so an EP cannot return from an old seed when Reddit later fails. Individual output files are replaced atomically. Run one updater at a time.

## Daily automatic updates

The [GitHub Actions workflow](.github/workflows/update-releases.yml) runs daily at **07:17 Europe/Warsaw**, including daylight-saving changes. It updates the current and previous years (2025 and 2026 during 2026), then commits changed CSV, Markdown, HTML and exclusion state directly to `main` as `github-actions[bot]`. Unchanged files produce no commit. The repository's built-in `GITHUB_TOKEN` supplies write access; no personal token or local computer is required. You can also start it with **Actions → Update album releases → Run workflow** on `main`.

GitHub Pages serves the static browser view from `main` / repository root, with `.nojekyll`. The updater explicitly requests a Pages build after publication using the built-in token's `pages: write` permission, because [pushes made with `GITHUB_TOKEN` do not trigger Pages builds](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site#troubleshooting-publishing-from-a-branch). A Pages refresh failure is reported separately and does not discard catalog updates.

A direct push to `main` that changes a yearly CSV or `lastfm_sync.py` starts a browser-free Last.fm update. Configure the repository secret `LASTFM_API_KEY` for this job. It checks all years for missing tags and listener counts. The normal scheduled import and Bandcamp checks already enrich artists before publishing through the workflow token. The manual `lastfm_only` option refreshes the whole catalog using the same API and 24-hour cache. If another push lands during a Last.fm update, the job reads the latest CSVs and reapplies the results before retrying. Unknown artists and artists without public tags can still have empty fields.

The scheduled and default manual workflows use `--daily`. Each run checks release listings, genre searches, feeds and artist catalogs for new albums. Uncached details are requested immediately. Discogs releases and masters, Bandcamp album pages, Post-Rock Nation profiles and album pages, date lookups and Last.fm artist data are reused for seven calendar days per response. A late or missed run refreshes due entries on the next run. Losing the Actions cache causes a full refill. Searches can still update fields that come directly from a listing.

The scheduled GitHub job skips Reddit because a separate local job imports the wiki. Manual full runs still follow `sources.json`. A local CSV push continues to trigger Last.fm enrichment. With `LASTFM_API_KEY` configured, the scheduled job skips browser installation.

The full import runs the tests and reuses only public HTTP/wiki response caches. Browser profiles and login sessions are never uploaded. Source warnings appear in the job summary; successful partial updates are still published with previous data retained for unavailable sources. Fatal updater errors stop publication. Simultaneous updates are serialized, and pushes retry after rebasing without force-pushing. The first uncached run can take considerably longer because source rate limits are respected.

The job summary reports the Sputnikmusic index date and observation count for each genre.

Discogs discovery requires the `DISCOGS_TOKEN` repository Actions secret. Optional repository Actions secrets `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, `REDDIT_ACCESS_TOKEN` and `LASTFM_API_KEY` are passed only to the updater if provided. Last.fm uses its API when its key is set; its public browser fallback and Reddit can still deny access from GitHub-hosted runners. Failed sources produce warnings and preserve existing observations rather than waiting for a person.

GitHub can delay scheduled jobs and disables public-repository schedules after 60 days without repository activity. Regular catalog commits keep the repository active; after an unusually long unchanged period the schedule may need re-enabling. See [GitHub's scheduling documentation](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).

## Sources and coverage

1. **Discogs:** all release-search pages for the requested years and configured styles (`Post Rock` and `Post-Metal`), with exact local style and `Album` checks. Each style has independent pagination and failures; editions found under both styles are combined. Editions with a nonzero master ID are grouped; **masterless releases are included** and their detail-level master association is rechecked. A master's original year must match the requested year. Masterless records explicitly marked Reissue, Repress, Remastered, EP, Single, Compilation or Unofficial Release are skipped, as are explicitly identified live/demo/remix titles and Various-artist compilations. Reissue is an edition flag: it never excludes a whole valid master. Enabled by `"discogs": true` in [`sources.json`](sources.json).
2. **Reddit:** the complete yearly [r/postrock release wiki](https://www.reddit.com/r/postrock/wiki/albums/2026/), fetched by the script for **every requested year**, not a manually selected month. It reads rendered HTML tables using headless Chrome or the official wiki API, preserves fuzzy dates, and filters explicitly identified singles, EPs, live albums, demos, compilations and reissues. Bandcamp album links from the wiki are refreshed automatically too. Enabled by `"reddit": true` in [`sources.json`](sources.json).
3. **Sputnikmusic:** the public [Post Rock](https://www.sputnikmusic.com/newreleases/post-rock/) and [Post Metal](https://www.sputnikmusic.com/newreleases/post-metal/) new-release lists. Enabled in regular and scheduled runs by `"sputnikmusic": true` in [`sources.json`](sources.json).
4. **Post-Rock Nation:** all pages of the public [Release Archive](https://postrocknation.com/page/release-archive) spanning the requested years, plus assigned tags from linked artist profiles. Enabled by `"postrocknation": true` in [`sources.json`](sources.json); no login, browser or extra package is required. See pagination and date behavior below.
5. **MusicBrainz:** release groups with either configured tag (`post-rock` or `post-metal`), primary type Album, and first-release dates in the requested years. Editions are grouped at the source. Live albums, compilations, remixes and other non-album secondary types are excluded; soundtrack albums are allowed.
6. **Bandcamp:** `"bandcamp_tag_search": true` in [`sources.json`](sources.json) searches [Parallel's web index](https://docs.parallel.ai/integrations/mcp/quickstart) for albums released this month with either configured tag, across Bandcamp. This can find artists absent from the catalog. It works with Parallel's limited keyless access. Setting `PARALLEL_API_KEY` locally or as a GitHub Actions secret uses the account's search quota. The updater checks tags, release dates and album format on Bandcamp and warns when the search yields no verified recent album. Coverage depends on which pages the search index returns. `"bandcamp_discovery": true` also finds artist and label catalogs from Bandcamp links on genre-matched releases dated in the last 90 days or announced for later. The updater checks the first 12 albums displayed by each discovered catalog and checks configured catalogs in full. Explicit album URLs, wiki album links and seed-linked albums are curated selections and can have different tags on Bandcamp. Saved albums' linked Bandcamp pages are refreshed too, including dates that contradict the selected year.
7. **Starting observations:** [`seeds.json`](seeds.json) preserves earlier bibliographic research and its source links. It is not the Reddit, Discogs, Sputnikmusic or Post-Rock Nation import mechanism. New releases from those sources require no edits to this file. AOTY seed links are not automatically crawled.

`"bandcamp_review_feeds"` in [`sources.json`](sources.json) adds candidates from recent reviews, including Bandcamp players that link to a track on the artist's storefront. The updater checks recent albums from the linked storefront and verifies the album type, tags, and release date on Bandcamp before importing it.

Select **Run only the configured review feeds and publish verified Bandcamp albums** when dispatching the workflow to run those feeds separately and publish the verified releases through the regular catalog commit step.

The workflow's optional **Check keyless Parallel on this runner and publish verified Bandcamp albums** input runs the same Bandcamp search with an empty cache and without an API key. It reports this month's verified albums per tag and publishes them through the regular catalog commit step when both tags have results.

This is a growing personal selection, **not a complete genre census**. MusicBrainz tagging is incomplete; Bandcamp coverage depends on the configured catalogs and the albums exposed by their public pages. Reddit's wiki and Post-Rock Nation remain their existing post-rock-focused archives; adding post-metal does not create a separate Reddit archive or expand those sites' coverage. Reddit mixes albums and shorter releases and may omit type annotations. The updater reports source failures; a failed wiki refresh is never counted as successful coverage.

### Last.fm artist tags

`"lastfm_artist_tags": true` in [`sources.json`](sources.json) enables artist-tag enrichment after albums are merged. Set `LASTFM_API_KEY` locally or as a repository Actions secret to use [Last.fm's `artist.getTopTags` API](https://www.last.fm/api/show/artist.getTopTags). It requests the exact artist name with `autocorrect=0`, validates the returned artist, and keeps every returned tag name, including less popular tags. It never queries album tags or copies labels from other release sources. Requests are sequential, limited to fewer than three per second, with bounded retries for temporary errors and rate limits. Unknown artists do not stop later bands; rejected/suspended keys stop immediately and preserve saved tags.

The key is sent only to Last.fm's fixed HTTPS API endpoint. Redirects are refused, and API error text/request URLs are never logged or cached. Only validated public artist names, public Last.fm links and tags enter the cache. API errors do not fall back to browser scraping. Without a key, the existing public `/music/<artist>/+tags` browser reader remains available using a separate temporary profile and validated same-artist pagination.

The `lastfm_listeners` column shows the total number of listeners for the artist on Last.fm. It uses `stats.listeners` from [`artist.getInfo`](https://www.last.fm/api/show/artist.getInfo) with the same API key. An unavailable count leaves the previous value in place. Unknown counts are blank in CSV and shown as `—` in the tables.

Results are cached per artist and shared across that artist's albums. Tag and listener caches expire independently after seven calendar days in daily and missing-only runs. A manual Last.fm refresh uses a 24-hour cache. The daily GitHub Actions job passes the optional `LASTFM_API_KEY` secret and saves this public cache. Use `--lastfm-only` for a focused refresh without rescanning release catalogs, or select the `lastfm_only` checkbox in GitHub's **Run workflow** form. `--offline` uses only parsed cache, and `--refresh` ignores its age. `--render-only` never opens a browser. The public browser fallback reads tags and leaves listener counts to the API.

A successful refresh replaces the saved Last.fm tag list, including an explicitly empty list. Inaccessible pages, service errors, changed markup and incomplete pagination preserve previous tags and produce source warnings. Warnings include the HTTP status and page title when a browser page fails. Confirmed access challenges, access denial, rate limits and server error pages stop the batch after three consecutive failures; ordinary missing-artist or tag-markup failures do not count as a service outage. The next run retries the source. If Last.fm has not yet supplied tags, the column remains `[]` / `—`; it is not filled from `styles`. Only parsed artist names, public URLs and tags are cached, never HTML, cookies or browser profiles. Last.fm can combine different bands with the same name on one artist page; those are the site's shared artist tags.

### Post-Rock Nation archive

The archive table is available in public HTML even when the page includes a login prompt. The importer follows `?page=N`, validates row ranges/counts and unique native album IDs, and checks newest-year-first ordering. The site's filter/per-page URL parameters are ignored, so the script filters years and release types locally and stops once it crosses below the earliest requested year. A repeated/changed page produces an incomplete-source warning while preserving already-read observations and the existing catalog.

Source album/single classifications and explicit EP/live/demo/remix/reissue title markers determine eligibility. Catalog dates retain their stated day/month/year precision and use `reported` status; conflicting primary dates remain visible. Saved `postrocknation:<album-id>` records are refreshed through their detail pages if they disappear from the scanned year range, including when the upstream year changes. Generic archive and artist pages are provenance, never album identity keys.

The `styles` column includes every assigned label in the artist profile's `TAGS:` group. These describe the artist, not necessarily the individual album. Profiles are cached and shared across that artist's releases; unavailable profiles produce warnings and leave the release facts intact. Unassigned menus, descriptions, track durations and login text do not become tags or dates. HTTP caching, `--offline` and `--refresh` work as for the other HTTP sources.

### Sputnikmusic dates and coverage

Each regular run asks [Parallel's search index](https://docs.parallel.ai/integrations/mcp/search-mcp) for the configured genre lists in a single request with live fetching disabled. The importer accepts copies indexed within seven days and logs any missing or older copies by genre. Coverage depends on Parallel's crawl schedule. The importer uses the existing optional `PARALLEL_API_KEY` secret when set, or Parallel's keyless quota otherwise.

The importer reads the artist, album and genre from the cards and uses their links as provenance. Only the two genre lists are requested from the index. Existing entries keep their release dates. For new entries a dated month section or a weekly range within one month supplies `YYYY-MM`. Weekly ranges spanning two months in the same year leave the date blank unless a matching monthly card supplies the month. Explicit non-album titles and known exclusions are filtered. The lists may include unmarked EPs or later editions. The regular Last.fm step enriches the imported artists.

An explicit `--offline` run can still read saved legacy listing and album metadata from the local cache.

### First editions for year-only albums

The [Discogs first-edition report](reports/discogs-first-editions.csv) records the earliest dated original edition found in the [public Discogs archive](https://data.discogs.com/), including cases where the catalog keeps its existing date. The snapshot date is in YYYYMMDD format. The report links to the edition and lists earlier release groups found in MusicBrainz. Discogs [allows partial release dates](https://support.discogs.com/hc/en-us/articles/360005055093-Database-Guidelines-8-Release-Date). The earliest documented date may differ from the actual first release when an edition is missing or has only a year.

The extractor scans all versions of a master, individual release IDs and normalized artist/title pairs. It skips reissues, remasters, promos, test pressings and non-album formats. A full date or month can fill a year-only entry when the years agree. Different years, conflicting dates, multiple masters and earlier MusicBrainz originals remain in the report for review. The calendar retains previous candidates and links to the selected Discogs edition.

Run the archive scan on demand from the repository root. Choose a published snapshot date. The compressed transfer is large (around 11 GB in December 2026), so this is separate from the daily workflow. The pipe streams the archive and keeps only matching metadata. Run the last command by itself to reuse the extracted editions.

```bash
set -eo pipefail
snapshot=20261201
python3 discogs_snapshot.py --download --snapshot "$snapshot" | gzip -dc | python3 discogs_snapshot.py --snapshot "$snapshot"
python3 discogs_snapshot.py --apply
```

### Discogs dates and access

Discogs masters supply **original-year precision** (`2026`), not the date of a selected edition or the master record's creation. The importer does not assume that `main_release` is the earliest edition. Other sources can refine the month/day when their dates are compatible. A masterless release supplies its stated `released` date or release year; upload/edit timestamps are never used. An unmarked reissue, a wrong master year or missing genre/type tags can still require a sourced correction.

Generate a [Discogs personal token](https://www.discogs.com/settings/developers) and store it as the `DISCOGS_TOKEN` repository secret under **Settings → Secrets and variables → Actions**. The scheduled job uses it automatically. To catch up immediately, select **Actions → Update album releases → Run workflow → discogs_only**. This imports both styles for the current and previous years, updates Last.fm metadata and publishes the generated catalogs.

Online searches always fetch current pages. HTTP 401 stops Discogs on the first rejected request and the workflow reports the authentication failure. Other daily sources continue. Previously published albums are retained. The next run retries discovery, even on the same day. Offline mode can still read saved search pages.

For local updates, set the token in the environment.

```sh
export DISCOGS_TOKEN='your personal access token'
python3 update.py --year 2026
```

Tokens go only to `api.discogs.com` in an authorization header, never into URLs, cache files or generated data, and are not forwarded on redirects. Authenticated requests are spaced 1.1 seconds apart. The initial full import can take several minutes under API limits; repeated runs use the local cache. See the [Discogs API documentation](https://www.discogs.com/developers/).

### Reddit access

To backfill from an already saved copy of the public release wiki, run `python3 update.py --year 2026 --reddit-wiki 2026=wiki-2026.html`. The updater reads the release tables and applies the same album filters and merge as the live importer. It reports malformed rows and still processes valid ones. A partial browser parse leaves the last complete cached snapshot in place. The command can be combined with `--input` to merge verified observations from other sources in the same run.

The default `"reddit_mode": "auto"` in [`sources.json`](sources.json) selects the API when `REDDIT_ACCESS_TOKEN` or `REDDIT_CLIENT_ID` is configured, and headless Chrome otherwise. Set `"reddit_mode": "browser"` or `"api"` to choose explicitly. Older source configurations without `reddit_mode` retain API behavior. `--reddit-browser` forces browser mode for that run.

Install the optional dependency into a local environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-browser.txt
```

With Google Chrome installed, run an unattended update directly; no Reddit login, app credentials or session setup is required:

```sh
.venv/bin/python update.py --year 2025 2026 --reddit-browser
```

The updater obtains the installed Chrome's native User-Agent on a blank page and uses its normal `Chrome/…` token instead of `HeadlessChrome/…`, retaining the actual version and platform. Playwright applies that User-Agent to both HTTP requests and JavaScript; Chrome supplies its usual navigation headers. The browser locale is `en-US`. No hard-coded browser version or CAPTCHA interaction is involved.

An optional visible diagnostic/session setup command remains available:

```sh
.venv/bin/python update.py --year 2026 --reddit-login
```

This opens a visible window and caches wiki observations without updating CSV/Markdown or fetching other sources. It is not a prerequisite for headless updates. The default wait is 300 seconds per year; `--reddit-timeout 600` allows more time.

Chrome uses its own persistent profile at `.cache/reddit-browser/`, separate from your normal Chrome profile. The directory is private (mode `0700`) and ignored by Git; do not share it. With a custom `--cache-dir`, the profile is its sibling `reddit-browser/` directory. Run only one browser/updater using that profile at a time. No passwords or cookies are exported by the script.

Only parsed public release observations are cached in `.cache/http/reddit-wiki/YYYY.json`; full-page HTML, account UI and browser state are not stored in that cache. With Reddit enabled, `--daily` visits the wiki on each run. The GitHub schedule disables Reddit. Other modes reuse valid observations for 24 hours. `--refresh` forces a new visit, and `--offline` reads the cache without importing Playwright or opening Chrome. Failed refreshes preserve the previous cache and produce a warning and exit code 1; an unattended run never waits for a person to log in or solve a CAPTCHA. Reddit can still change its access controls.

Without system Chrome, install Playwright's Chromium and select it instead:

```sh
.venv/bin/python -m playwright install chromium
REDDIT_BROWSER_CHANNEL=chromium .venv/bin/python update.py --year 2026 --reddit-browser
```

See Playwright's [browser channels](https://playwright.dev/python/docs/browsers#google-chrome--microsoft-edge) and [persistent context documentation](https://playwright.dev/python/docs/api/class-browsertype#browser-type-launch-persistent-context).

As an alternative, configure the credentials of an approved confidential Reddit app (web/script) for API updates:

```sh
export REDDIT_CLIENT_ID='your client ID'
export REDDIT_CLIENT_SECRET='your client secret'
python3 update.py --year 2025 2026
```

The script requests an application-only bearer token with `wikiread` scope on each online run. It does not require a Reddit account password, store tokens on disk, or forward authorization to redirects. `--offline` uses cached wiki responses and never requests a token. Credentials are read from the environment; `.env` files are ignored by Git but are not loaded by the script.

Alternatively, set `REDDIT_ACCESS_TOKEN` to an existing bearer token with wiki-read access. It takes precedence over app credentials; short-lived access tokens need replacement when they expire. See Reddit's [API access guidance](https://support.reddithelp.com/hc/en-us/articles/16160319875092-Reddit-Data-API-Wiki) and [application-only OAuth documentation](https://github.com/reddit-archive/reddit/wiki/OAuth2#application-only-oauth). API approval is controlled by Reddit.

API mode without credentials attempts the anonymous wiki JSON endpoint; it returned **403** during development. On 2026-11-01, anonymous headless Chrome with the normal Chrome User-Agent successfully fetched the actual full yearly wiki: **441 observations for 2025 and 503 for 2026**, including **640 classified as albums** across the two years. The same browser's default HeadlessChrome User-Agent received a challenge. A real headless regression test serves a challenge to that header and verifies release-table extraction with the normal header, matching network/JavaScript User-Agent, native browser version and persistent profile reuse. Separate parser/CLI tests cover discovery, reclassification, repeated updates and blocked refreshes. Access challenges are reported and never cached as release data.

On 2026-10-31, Our Ceasing Voice's Bandcamp album URL and custom music domain redirect to each other. The updater reports this source failure and retains the researched observation; it does not treat the failed refresh as an empty album. This also means a cached-only update currently exits 1 for that uncached page.

## Dates and duplicates

The updater reads Bandcamp's **album release date**, not page publication, upload time or vinyl shipping dates. MusicBrainz supplies its release group's **first-release date**. Those claims can still be wrong, so provenance and disagreements are retained.

| CSV `date_status` | Meaning |
| --- | --- |
| `primary` | Date stated on an artist/label album page or a linked primary announcement |
| `reported` | Date from a catalog/community observation |
| `corrected` | A manually pinned date with a supporting source URL |
| `conflict` | Sources disagree; only agreed date precision is displayed |
| `unknown` | No usable release date |

`2026`, `2026-10`, and `2026-10-16` have different precision. Missing components are never filled with January or day 1. Conflicting October days produce `2026-10`; conflicting years leave the date unresolved in its discovery-year bucket. The original claims remain in `date_candidates`. Future dates are announcements, not guarantees.

Albums merge by normalized artist/title, shared **nonzero** source identifiers, or explicit aliases. Direct Bandcamp album links from wiki album cells and parsed Bandcamp pages also carry a shared URL identifier, so alternate titles merge without fuzzy guessing. When the fetched Bandcamp page identifies a different artist, the updater rejects the community link's URL identity and records the mismatch in notes. An explicit canonical-artist correction can approve a real alias. Strong native-ID artist-credit changes retain their usual merge behavior. A generic bibliographic source URL is not an identity key: one announcement can describe multiple works. `S/T` maps to a self-titled album. Different works with identical names may require a correction using a `source_id` and a disambiguated canonical title.

An old record fused by a bad community Bandcamp link is separated automatically only when fresh observations cover every old source ID, date claim, tag and provenance URL and preserve the original primary work's saved ID. Otherwise its historical evidence is retained conservatively. New generated IDs cannot reuse a saved ID held by another album after such a split. Title-only corrections do not approve artist aliases, and applying a manual type correction does not turn it into a source-reported exclusion.

An album can share its name with a title-track single. When a native release catalog supplies distinct IDs for the album and non-album release, name matching and synthetic wiki/Bandcamp-URL keys respect that distinction, including through partial updates. PRN's single entry alone cannot remove a same-named album from another catalog; it can still reclassify a saved record with the same native PRN ID. Explicit EP/live/demo/remix/reissue title markers retain their exclusions. A shared strong native ID still permits reclassification of an existing record; separate release formats do not override an explicit correction.

## Corrections

Edit [`corrections.json`](corrections.json), then rerun the updater. **Do not edit generated CSV/Markdown directly.** Corrections are reapplied on every run.

```json
{
  "artist": "Example Act",
  "album": "Album title",
  "release_date": "2011-10-26",
  "source_url": "https://example.bandcamp.com/album/original",
  "note": "The 2026 date belongs to a repress."
}
```

Match with `artist` + `album` or a `source_id` such as `musicbrainz:…` or `bandcamp:123`. Prefer a source identifier when upstream spelling may change. The generated CSV `id` is read-only and cannot match corrections. Optional fields:

- `canonical_artist`, `canonical_album`: aliases and spelling/title corrections.
- `release_date` + `source_url`: pin an original date; this can move a record to another year's files.
- `release_type`: `album`, `ep`, `single`, `live`, `compilation`, `remix`, `demo`, or `reissue`. Only albums are output.
- `exclude: true`: exclude the whole matched album.
- `note`: explain the decision.

The CSV is persistent state: old source claims and conflicts remain available through partial updates, including after a date is corrected. Resolve an obsolete/conflicting date with a sourced correction rather than silently replacing it.

The updater also retains automatic non-album classifications in `excluded.json`. Do not edit this generated file. To overturn a mistaken classification, add a `release_type: "album"` correction; corrections take precedence over saved exclusions.

## Import other sources

Import a JSON array of observations without network access:

```sh
python3 update.py --year 2026 --input observations.json
```

```json
[
  {
    "artist": "Example Act",
    "album": "Album title",
    "year": 2026,
    "release_date": "2026-10",
    "date_status": "reported",
    "release_type": "album",
    "styles": ["Post Rock", "Ambient"],
    "source_ids": [],
    "source_urls": ["https://example.bandcamp.com/album/title"],
    "notes": "Day not announced."
  }
]
```

The imported observations merge with saved rows and corrections. List-valued CSV fields (`styles`, `lastfm_artist_tags`, `date_candidates`, `source_ids`, `source_urls`) are JSON arrays inside standard UTF-8 CSV cells. Styles and saved addition dates are retained through partial or failed source refreshes. Additional years present in imported/corrected data receive their own files.
