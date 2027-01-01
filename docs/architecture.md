# jobhunt v2 architecture (current state)

Goal: a user gives a Discord webhook URL; jobhunt sends them SWE-and-adjacent internship/co-op
alerts for Canada and the US. Rules decide; a small model (Claude Haiku) reviews role-matching titles, capped per scan and at $0.25 a day, and the rules decide when a cap is hit. Running cost target: $0 plus that daily cap.

Components: the website (FastAPI on Vercel, `src/jobhunt/web/`), the worker (cron on an Oracle
Always Free VM, `deploy/v2/`) and one Supabase free Postgres they share. First deploy and
operations: `docs/RUNBOOK.md`. History: `docs/v2-phase0.md`.

## Pipeline (`jobhunt scan`)

1. `ingest` - fetch every company board, store postings not seen before. Stale ones (posting date
   over `criteria.freshness_minutes`, 14 days, old) are stored and tagged ineligible.
2. `classify_new` - deterministic rules (`classify.py`): level, SWE category, seniority and years
   excludes (incl. graduate-degree titles), CA/US location (city gazetteer resolves "City, CA"
   to California vs Canada), term tags ("Summer 2027"). Then, when `ANTHROPIC_API_KEY` is set,
   one Haiku review call per rule-eligible (or ambiguous-title) posting (`llm_tiebreak.py`): it can
   reject non-software or grad-only roles and adds term tags. It never changes country detection;
   on any failure or cap the rules decide.
   Generic-tech-only titles ("IT Co-op Student", "Technology Internship Program", "Technical
   Analyst Intern": the only role signal is IT / technology / tech / digital / technical /
   computer) that pass every other gate also go to Haiku, except titles naming data
   analyst/science, business/financial analyst, QA, test analyst, PM, HR, marketing, sales,
   writer, support/help desk, recruiting, risk, audit, legal or compliance (rejected with no
   call). Here only a Haiku accept makes the posting eligible; with no key, a cap or an API
   error it stays rejected. For Workday postings the description is fetched from the job
   detail endpoint first (the list API has none). Generic calls have their own per-scan cap
   (`max_generic_calls_per_scan`, 30) inside `max_calls_per_scan`, so they cannot starve the
   review of titles with a real software term. Only NEW postings are classified (no
   re-classification on a `RULES_VERSION` bump, except location rejects first seen in the last
   48 h, so a location rule fix alerts recent postings and never an old backlog), so expect about 1-2 extra calls per scan; the
   daily USD cap still bounds spend.
   Workday companies may list `workday_extra_sites` (same tenant/wd, e.g. RBC `rbcglobal1`,
   Sun Life/BMO `Campus`, CIBC `search`, Manulife `MFCJH_adminJobs`): each site is fetched with
   its own query plan and job URLs and results are unioned by uid. A failing site is reported as
   the company's error after the other sites were read, and their jobs are kept. A real 429 still
   triggers the sequential retry (searches already run one at a time, with a jittered
   0.5-1.0 s gap before every request, doubled once a bot challenge was seen in the scan).
   Query plan per board: the intern facet if there is one; otherwise, for a board with at
   most 1000 postings whose discovery page carries `postedOn` on every posting (and no
   `workday_facets: false` / `workday_search_terms`), the whole board is listed from that
   same discovery request plus follow-up pages; otherwise the term searches. On every path postings
   older than 14 days are stored as stale (date-only `posted_at`), so a newly read board or site
   cannot alert old roles. `workday_search_terms` on a board with an intern facet are searched too
   (Jonas Software does not tag every intern). Every search stops at the first page
   that repeats postings (Workday ignores `offset` when a search has exactly 20 results).
   A scheduled scan reads each whole-board site in full when its last completed full read is missing
   or over 24 h old (`workday_full_reads.json` in the lane's logs folder). In between it stops after
   the first page past page one on which every posting is at least 4 days old (an unknown age counts
   as new). Seed and manually flagged scans always read in full.
   A Cloudflare bot challenge (`cf-mitigated: challenge`, usually HTTP 429 with an HTML body) is
   not a rate limit and is never retried: it fails the company at once, with no cooldown, no
   sequential re-run and no myworkdaysite.com fallback. The postings fetched before it are kept
   (stored only for a board already known, so a cut-off listing is never a silent first scan). The scan then stops detail requests
   (location resolution, LLM descriptions) for Workday, and when `politeness.challenge_stop_after`
   (8) of the last `politeness.challenge_window` (10) finished companies of one ATS were challenged, it defers the rest of it. When a `myworkdayjobs.com` pod answers a Cloudflare origin
   error (520-530), or a 200 whose body is still not JSON after one retry (empty, HTML or
   truncated), the adapter retries the site on Workday's alternate domain
   `{wd}.myworkdaysite.com` (same cxs API; job links become `/recruiting/{tenant}/{site}/job/...`).
   That fallback is capped at `ALT_BUDGET_SECONDS` (240 s) per site, because the alternate domain
   can be slow (16-22 s per request in the Nov 2026 wd1/wd5 outage). If the alternate domain also
   sends non-JSON, the company fails with a short error that names the domain and never includes
   the body. Uids do not depend on the domain, so switching back and forth never re-alerts.
   **First scan of a new board.** A board is (source, company), plus the career site for Workday.
   When a board was never read OK (`meta` key `read:...`, per company endpoint) and has no posting
   first seen before this scan (a newly added company or Workday site), its new postings are stored silently (`FIRST_SCAN_REASON`) unless they are provably
   under 24 h old: Workday "Posted Today", or a dated source whose `posted_at` is a creation or
   publish time (not Greenhouse `updated_at` or DigitalRecruiters `republished_at`). Without
   this, Workday's undated postings would all alert as new. Boards that were already tracked are
   unaffected, so postings missed while a board was down still alert when it recovers.
   **Location.** Text naming no place ("Hybrid", "In-Office", "Multiple Cities", "3 Locations")
   is opaque unless the title ends with a place ("- Austin, TX", "(London)"). A short list of city
   names that are unambiguous on their own ("Plano", "Burnaby", "SF") counts as CA or US. Amazon locations
   start with a country code ("IL, Haifa" is Israel), so any code there but US or CA is abroad.
3. `match_subscribers` - per active subscriber: eligible postings first seen at/after activation
   whose level is in `levels` and country in `countries`. Opaque locations ("Multiple Locations")
   and country-less remote roles pass. Best first: location tier, then company priority.
4. `deliver` - decrypt the stored URL, re-parse it, build the request URL from (id, token),
   post 10 embeds per message, at most 30 alerts per subscriber per cycle. A message answered 400 is
   re-sent embed by embed and a refused one is marked done and logged.
5. Retention - postings first seen more than 90 days ago AND not seen on the board for 90 days are deleted (tags and deliveries cascade). Postings still open stay, so they are never re-alerted. Subscribers still `pending` (never activated) after 7 days are deleted in the same step.

Delivery is at-least-once: a `pending` delivery older than 1 hour is retried (a crash between
reserve and send cannot lose alerts; it can at worst duplicate one). Discord 404 or 401 disables
the subscriber at once. A 429, 5xx or network error is retried next cycle and counts for nothing.
Any other failure counts one failed cycle; 5 in a row disable. A success
resets `fail_count` and sets `last_ok_at`.

`jobhunt heartbeat` posts to `ADMIN_WEBHOOK_URL` only: active subscribers, postings in 24h,
deliveries sent and failed in 24h, plus cron liveness (mtime of `logs/worker.log`, which cron
appends to on every fire; stale after 90 min), coverage (companies scanned of configured),
manual pauses, the LLM review's 24 h outcome and the age of the newest posting per large ATS. It
is not plainly healthy when coverage is under 90%, the LLM review has failed six scans running, the
main scan has not completed for 90 min, or a company has not been read OK for 24 h.

After each scan one admin ping names companies whose best job count of the last 30 h is under 30%
of the median daily best of the 7 days before (boards with a median under 10 excluded), once until
the count recovers. `logs/location_rejects.json` keeps the last 500 distinct location texts of
matching titles rejected only for location.

`jobhunt recall` (daily, read-only on the database) takes matching SimplifyJobs listings of tracked
companies posted 6 h to 14 days ago from the cached list, looks each up by job id, then URL, and
sends the admin the ones not reported before.

Every adapter request made through `request_with_retry` is limited to 150 MB decoded and 120 s per
attempt, and redirects are followed to public addresses only.
Each scan appends one line to `logs/scan_history.jsonl` (90 days kept; per-ATS counts, top hosts,
first failed response per host); `health.py` computes the yellow admin alerts from it
(LLM failing, ATS dark, request volume, bot challenge), each at most once per 24 h
(`logs/health_warnings.json`).

Each scan also appends one line to `logs/company_outcomes.jsonl` (14 days kept): the machine label
(`JOBHUNT_ORIGIN`), lane, and per company a state (`ok`, `challenge`, `429`, `err:<class>`, `halt_*`,
`skip_*`) with its job count. `logs/company_last_ok.json` holds when each company was last read OK.
A scheduled scan tries a company whose last OK read is over 24 h old only in the first half of every
third UTC hour (00, 03, ... 21) and records `skip_dead` otherwise, unless a read in the last 24 h
returned jobs (an extra board or filter failing does not slow the rest). It skips none when no company was
read in 24 h (a stopped worker). The heartbeat lists these companies under "Failing over 24 h".
The request volume alert compares Workday with its 7-day peak (other platforms: median), because the
daily full reads fall in the same few scans.

A scan in which a host refused a request (429, 403 or a bot challenge) also appends one line to
`logs/refusals.jsonl` (5 days kept): every request sent to that host in the scan, in order, with its
time, gap, duration, status and rate-limit headers. No cookies or bodies; secrets in URLs are masked.

Scheduled scans keep each Eightfold host's cookies in `logs/eightfold_cookies_<host>.txt`, readable by
the owner only, so the first request of a scan is not refused with a 429. Manual and seed scans neither
read nor write these files. When a company's fetch fails, its file is removed. With a missing or bad
file the company runs without cookies. Cookie values are never logged.

## Coverage: subsidiary aliases and the Simplify fallback

- `covered_by: <Parent>` on a `config.yaml` company marks a subsidiary whose postings already
  arrive under the parent's board (e.g. Slack -> Salesforce). It is counted as covered, never fetched.
- Companies with no `ats` and no `covered_by` are served by the `simplify` adapter, attached to
  one pseudo-company (`SimplifyJobs` in `companies.resolved.yaml`). The config loader computes its
  allowlist (`simplify_companies`). A company with an `ats` is never on it, so once a company is
  resolved it leaves the fallback automatically: no source overlaps.
- Listings come from the SimplifyJobs `Summer2027-Internships` `listings.json` (thanks to
  SimplifyJobs for maintaining it). Names match after lowercasing and stripping non-alphanumerics;
  `Job.company` is the canonical config name. Only active, visible rows posted in the last
  `SIMPLIFY_MAX_AGE_DAYS = 2` days are emitted, so a first run cannot flood the backlog. `date_posted` is
  when Simplify listed the row, to the second, so it becomes `posted_at` and the normal
  `freshness_minutes` window applies. Exactly-midnight UTC values are date-only: `posted_at` stays
  None and freshness comes from first-seen. Alerts show the listing time "via SimplifyJobs".
- **Extra Greenhouse boards.** `greenhouse_extra_slugs` lists further boards of one company
  (campus, Canada), unioned by posting id. A failing board is the company's error; the other boards' jobs are kept.
- **Oracle HCM** sorts each term search by posting date, newest first (`sortBy=POSTING_DATES_DESC`,
  200 a page), and stops after a page holding only postings older than 14 days.
- **IBM** locations are city then country ("Multiple Cities, Canada"). **Radancy** leaves out a posting
  whose detail request failed, so a later scan reads it; a refusal or 3 failures in a row is the company's error.
- **Avature filter.** By default the avature adapter runs term searches (`intern`, `co-op`, ...) and
  stops paging at the first page with no intern-like title, which reads a drifting slice of a large
  board. A company with `avature_filter: <facet>=<value>[,<facet>=<value>...]` in companies.resolved.yaml
  (Synopsys: `2784=7189,2784=7192`, Hire Type = Intern and Subsidiary Intern; `&` joins facets of one
  list, as Siemens does for level and country) also pages each server-side list by offset to its
  reported total, with no title rule, and merges them with the term searches by posting id (a filter
  misses mis-tagged interns). A filter with no cards is normal; the company errors, keeping the term
  results, when all filters together have no cards, when cards parse into no job, when a reported total
  cannot fit under the page cap (checked on the first page), or when the cap is reached, so an ignored
  filter or changed facet id shows in the per-company outcome. Both `jobOffset` and `folderOffset`
  are sent (Siemens pages by the second). Postings keep the same ids and uids as the term path.
- **Date-only timestamps elsewhere.** Many adapters only get a posting date (Amazon, IBM, Oracle
  HCM, SuccessFactors, Phenom, Radancy, Workable, Avature, BambooHR, most Eightfold tenants), stored
  as midnight UTC. `matcher.is_fresh` treats an exactly-midnight UTC `posted_at` as the whole day:
  the freshness window runs from the end of that day. Before Nov 2026 it ran from midnight, so
  anything first seen after 06:00 UTC on its posting day was stored as stale and never alerted.
- **Single-company and small-platform adapters.** `shopify`, `lucidvision` and `oneqbit` read one
  company's careers page (1QBit with the 10 s crawl delay its robots.txt asks for); `teamtailor` reads
  the public `/jobs.rss` feed; `humi` reads one `applytojobs.ca` page. Each raises on a cut-off or
  changed page instead of returning a short list.
- **SuccessFactors** searches are sorted newest first, so the 250-row cap per search drops only old rows.
- The body and ETag are cached in `logs/simplify_cache.json` / `.etag`; the fetch is conditional
  (`If-None-Match`, 304 reuses the cache). A failed fetch raises; stale data is never served silently.

## Database (`db.py`, schema version 6)

SQLite by default (local dev, tests). Postgres when `DATABASE_URL` is set (psycopg 3,
`prepare_threshold=None` for Supabase's pooler). One API; `?` placeholders are translated for
Postgres; only DDL differs. JSON is TEXT, booleans are INTEGER, timestamps are fixed-width
ISO-8601 UTC TEXT. `jobhunt db init` creates the schema (idempotent).

| Table | Purpose |
|---|---|
| `postings` | one row per job; PK `uid` |
| `posting_tags` | 1:1 classification (eligible, level, countries, `terms` JSON list of "Season YYYY", ...) |
| `subscribers` | id, `webhook_hash` (UNIQUE), `webhook_enc`, `manage_token_hash` (UNIQUE, nullable), `status` (pending/active/paused/disabled), `disabled_reason`, `countries`, `levels`, `created_at`, `activated_at`, `last_ok_at`, `fail_count`, `verify_count`, `verify_window_start`, `grad_date` ("YYYY-MM", NULL = no filter), `updates_opt_out` (1 = `jobhunt broadcast` skips it; set from the "jobhunt updates" checkbox on signup and `/manage`) |
| `deliveries` | PK (`subscriber_id`, `uid`), `status` (pending/sent/failed), `attempts`, `updated_at`, `sent_at`; cascades from both parents |
| `rate_limits` | `key_hash`, `window_start`, `count` (per-IP subscribe limit; rows older than 2 h are pruned on write) |
| `meta` | `key` PK, `value`; the worker writes `last_scan_at` after each scan's fetch; the home page shows it as "Last checked N minutes ago" (cached 60 s per process, hidden on error) |

### Graduation-date filter (optional)

A subscriber may set an expected graduation month (`subscribers.grad_date`, "YYYY-MM"; set on the
signup form or `/manage` with month/year selects, year = current UTC year .. +6). `match.matches`
applies it last: a posting passes if `grad_date` is NULL or malformed, the posting has no `terms`,
or ANY term starts strictly before the first day of the grad month. Term start months: Winter 01,
Spring 03, Summer 05, Fall 09 (of the term's year). Example, grad 2028-04: Summer 2027, Fall 2027,
Winter 2028 pass; Summer 2028 fails. Postings with no stated term are always sent.

Migration v3 -> v4 is additive (`ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS grad_date TEXT` on
Postgres; PRAGMA-guarded `ADD COLUMN` on SQLite) and runs inside `init_schema` on the first
`db.connect()` of any process (web cold start, worker, `jobhunt db init`) whose DB is below the code's
`SCHEMA_VERSION`. Deploy order is therefore safe either way: whichever side connects first migrates;
an old worker against a v4 DB is unaffected (it never selects `grad_date`). v5 -> v6 adds
`subscribers.updates_opt_out INTEGER NOT NULL DEFAULT 0` the same way, plus the `meta` table.

## Data attribution

`src/jobhunt/data/cities_us_ca.tsv` is derived from GeoNames `cities1000` (https://www.geonames.org/),
licensed CC BY 4.0. Rebuild with `python scripts/build_cities.py`. It is loaded lazily on first
location lookup.

## Secrets

One master key, `JOBHUNT_SECRET_KEY` (urlsafe base64, 32 bytes; `jobhunt keygen`). `crypto.py`
derives two keys from it with HKDF-SHA256 and distinct labels: a Fernet key (webhook encryption)
and an HMAC key (`webhook_hash`, so duplicates are detected without storing plaintext). Manage
tokens are random; only their SHA-256 is stored. A missing or malformed key fails fast with a
clear error. Webhook URLs are never printed or logged; CLI output shows only the last 4 digits
of the webhook id.

`webhooks.py` accepts only `https://{discord.com,discordapp.com,ptb.discord.com,canary.discord.com}
/api/webhooks/<17-20 digit id>/<60-80 char token>` (optional trailing slash; no query, fragment,
userinfo or port) and normalizes to `https://discord.com/api/webhooks/<id>/<token>`.

## Web flow (`src/jobhunt/web/`)

FastAPI + Jinja2 (autoescape on), one CSS file, plain forms, no JavaScript, no cookies, no accounts.
Vercel Hobby serves it from the root `app.py` (which adds `src/` to the path and exports `app`);
`requirements.txt` is web-only; `.vercelignore` is an allowlist (`app.py`, `requirements.txt`,
`.python-version`, `vercel.json`, `src`) and `vercel.json` `excludeFiles` (documented Python-runtime
setting) is the backstop so databases, secrets, tests and docs stay out of the bundle even if
`.vercelignore` is not honored on Git deploys. `pyproject.toml` also lists the web deps, so either
manifest yields a working install. Python is pinned to 3.12 via `.python-version` (Vercel supports
3.12-3.14; zero-config detection finds `app` in `app.py`, so no routing config is needed).
Unverified until the first real deploy: pooler URL connectivity and `.vercelignore` behavior. The worker (Oracle VM) and the
web app share one Supabase Postgres; the web app uses the transaction pooler (port 6543, no
prepared statements, which `db.connect` already disables) and opens one short-lived connection per
request (schema check once per process).

| Route | Behaviour |
|---|---|
| `GET /` | what it does, 3-step webhook guide, form (webhook URL, countries, levels; all checked) |
| `POST /subscribe` | count the IP, parse the URL (`webhooks.py`), `GET` the webhook on Discord (5 s) to confirm it exists. New webhook: insert `pending`. Known webhook: rotate its manage token, keep prefs. Post one embed with `{PUBLIC_BASE_URL}/manage?t=<token>` into the channel. Always the same "check your Discord channel" page. Bad URL, missing prefs or a 404 from Discord: one generic 400 on the form. |
| `GET /manage?t=` | status, prefs form, Activate / Pause / Resume / Delete. Never changes state (link-preview crawlers fetch GET). `Cache-Control: no-store`. |
| `POST /manage` | token in a hidden field; actions `activate` (pending), `update`, `pause` (active), `resume` (paused), `test` (not disabled: posts one sample alert; shares the 3-per-day per-webhook message cap with confirmation links), `delete`. Delete removes the subscriber (deliveries cascade) and best-effort posts "unsubscribed"; the Discord webhook itself is never deleted. |
| `GET /companies` | tracked companies (from config.yaml + companies.resolved.yaml), ones `added` in the last 30 days, and the can't-track list |
| `GET /faq` | short FAQ (alert speed, missed roles, Job IDs, settings, data, adding companies) |
| `GET /privacy`, `/terms` | short and honest |
| `GET /healthz` | `SELECT 1`; `ok` or `error`, no details |

Proof of channel ownership: the private link only exists inside the channel, so only someone who can
read it can press Activate. The manage token is 32 random bytes (urlsafe); only its SHA-256 is
stored. Resubscribing a known webhook rotates it, so old links stop working. A `disabled`
subscriber that resubscribes (and verifies) returns to `pending`.

Abuse limits (`rate_limits` table and `subscribers.verify_*`): 10 `POST /subscribe` per IP per
hour (key = HMAC of the IP from `X-Forwarded-For`, which Vercel sets), and 3 channel messages per
webhook per 24 h. Over a limit the same generic page is returned and nothing is posted; a webhook
over its limit is not rotated either.

Every response carries `Content-Security-Policy: default-src 'self'`, `X-Frame-Options: DENY`,
`Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`. The webhook URL is never echoed;
the token appears only in the manage page's own hidden fields. Unhandled errors return a generic
500 page and log only the exception class. Note: the token travels in the `GET /manage?t=` query
string, so it can appear in hosting request logs; treat those logs as sensitive.

Web env vars: `DATABASE_URL` (Supabase transaction pooler), `JOBHUNT_SECRET_KEY`,
`PUBLIC_BASE_URL`.

## External ingest (`POST /ingest/posting`)

An external pipeline can push postings. Off unless `INGEST_ENABLED=true` and `INGEST_SECRET` (>= 32
chars) are set (else 503); auth is a constant-time bearer compare (401). Body <= 4 KB, JSON, field
caps, https-only URL without userinfo (`ingest.py`); 60 requests/hour through `db.rate_limit_hit`.
The web request only inserts the posting untagged with `source = muse-pipeline` and uid
`muse-pipeline:<company>:<sha256(normalized url incl. query)[:32]>`; the client's `country`/`level` are validated
but never used for delivery. The worker's `pipeline.classify_untagged` (each scan, after ingest) tags
postings that have had no `posting_tags` row for over an hour (so a running scan's own postings are left to it) with the same freshness gate and rules as scanner postings, so
matching then delivers them normally. Dedup: same uid, or a stored posting whose `url` equals the
original or a normalized variant (http/https, trailing slash). Limitation: a job under a genuinely
different URL form (other host, reordered or extra query params) is not caught. The query string is
kept in the identity. A bare-date `posted_at` is stored as a note only (undated, so fresh); a full
datetime is stored and gated by freshness. `deadline` is accepted but not stored.

## Worker (`deploy/v2/`)

`worker-setup.sh` is idempotent and targets a new Oracle Always Free A1.Flex VM (Ubuntu 22.04 or
24.04, aarch64, IPv4 only): installs Python 3.11+ (deadsnakes on 22.04), `postgresql-client-17`
from the PGDG apt repo (`PG_CLIENT_VERSION` overrides; its major must be >= the server's, check
`SHOW server_version`), clones or pulls the repo to `~/jobhunt-v2`, builds `.venv` from a standalone CPython installed with uv (`VENV_PYTHON_VERSION`, default 3.11; the apt Python only bootstraps the uv tool venv `~/.uvtool`), creates `.env`
(mode 600) only if missing, sets the system clock to UTC, and replaces a marker-delimited crontab block. The standalone Python gets no apt security updates: update it with `uv python install <version>` and rebuild `.venv`. An existing `.venv` on the apt Python is kept with a warning (Workday bot-challenges that build); the script prints the rebuild commands.

| Job | Schedule (UTC) | Log |
|---|---|---|
| `flock -n logs/scan.lock timeout 1800 jobhunt scan` | every 30 min | `logs/worker.log` |
| `JOBHUNT_LOGS_DIR=logs/workday flock -n logs/workday/scan.lock timeout 3300 jobhunt scan --ats workday` | hourly, minute 7 | `logs/workday/worker.log` |
| `jobhunt recall` | 15:30 daily | `logs/recall.log` |
| `jobhunt heartbeat` | 16:00 daily | `logs/heartbeat.log` |
| `deploy/v2/backup.sh` (`pg_dump -Fc`, keep 7 newest in `~/backups`) | 09:00 daily | `logs/backup.log` |

Two scan processes run side by side. The 30-minute scan skips every ATS listed in
`politeness.separate_ats` (Workday); the hourly `scan --ats workday` fetches only those, so Workday's slow, paced pass
never delays other alerts (it stops starting companies at `politeness.ats_scan_deadline_seconds`, 2400 s, which leaves margin inside its cron `timeout 3300`, though an in-flight company is not time-bounded). Shared: the database (each delivery is claimed atomically per subscriber and posting) and
the daily LLM budget file `logs/llm_usage.json`. Not shared: the state folder. `JOBHUNT_LOGS_DIR` sets it (default
`logs`); the lane uses `logs/workday` for `last_run.json`, `scan_history.jsonl`, halts, strikes, caution and its own
log, and `scan --ats NAME` refuses to run unless the folder is `logs/NAME`. The daily heartbeat (main process) reads
the lane's folder and reports it beside the main scan.

The worker connects through the Supabase **session pooler** (port 5432): the direct host can be
IPv6-only, the shared pooler is IPv4. `jobhunt doctor` checks the three required env vars,
database reachability, schema version, and a key encrypt/decrypt round-trip; it prints no secret
values and exits non-zero on any failure. With the LLM review enabled and a key set it also makes
one real call (skip with `--no-live`). v2 shares no VM, database or webhook with v1.

## CLI

`scan`, `heartbeat`, `recall`, `list-matches`, `db init`, `keygen`, `doctor`,
`subscriber add --webhook-env VAR --countries CA,US --levels internship,coop` (admin: validates,
encrypts, activates now), `subscriber list`, `subscriber remove ID`. `--db` takes a SQLite path or
a postgres URL; default is `DATABASE_URL` if set, else `jobhunt_v2.db`.

`jobhunt deliveries skip NAME --only ID [--apply]` marks every stored posting of company NAME as already
delivered ('sent', no `sent_at`) for every active subscriber except ID, so a company whose posting IDs changed
can be alerted to one subscriber only. Without `--apply` it prints counts and writes nothing; it is idempotent,
leaves existing 'sent' rows alone and turns 'pending'/'failed' ones into 'sent'. It covers all of the company's
postings, not only the eligible ones, so a later `rejudge` cannot alert the skipped subscribers.

## Environment variables

| Var | Used by |
|---|---|
| `JOBHUNT_SECRET_KEY` | encrypt/decrypt/hash webhooks (web, non-dry-run scan, `subscriber add`, `doctor`); identical on Vercel and the worker |
| `DATABASE_URL` | Postgres connection; unset = SQLite. Web: transaction pooler (6543). Worker: session pooler (5432) |
| `PUBLIC_BASE_URL` | web only: origin used in the manage links |
| `INGEST_SECRET`, `INGEST_ENABLED` | web only: bearer secret (>= 32 chars) and on-switch (`true`) for `POST /ingest/posting`; off by default |
| `ADMIN_WEBHOOK_URL` | heartbeat destination (admin channel), `doctor` |
| `JOBHUNT_CONTACT` | optional contact in the scraper User-Agent |
| `JOBHUNT_TEST_DATABASE_URL` | tests only; enables the Postgres test runs |

## Tests

`.venv/bin/pytest -q` runs on SQLite (includes `doctor`, crontab rendering and backup-retention tests; the `shellcheck` test runs if installed). With `JOBHUNT_TEST_DATABASE_URL=postgresql://localhost:54329/jobhunt_test`
the db/pipeline tests also run on Postgres (local server in `.pgdata/`, gitignored).
