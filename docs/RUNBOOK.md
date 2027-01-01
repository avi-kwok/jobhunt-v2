# jobhunt v2 runbook: first deploy and operations

v2 shares nothing with v1: not its VM, not its database, not its Discord webhook. Do not copy
v1's `.env`, `jobhunt.db` or webhook into any step below. Total running cost: $0.

You need: a GitHub-connected Vercel Hobby account, a Supabase account (free), an Oracle Cloud
account (Always Free), a private Discord channel of your own for admin heartbeats, and this repo
checked out on your Mac with `.venv` set up (`pip install -e '.[dev]'`).

## 1. Generate the secret key (Mac)

```
cd ~/jobhunt-v2 && .venv/bin/jobhunt keygen
```

The bare `jobhunt` command is not on PATH; either use `.venv/bin/jobhunt` as above or run
`source .venv/bin/activate` first.

Save the output in your password manager. This one value goes into Vercel AND the worker `.env`.
Both must hold the same key, or stored webhooks cannot be decrypted. Never commit it.

## 2. Supabase (database)

1. Create a free project. Region: Canada (Central), the closest to Toronto. Set a database
   password; if it has reserved characters (`& # ? @ /` or a space), percent-encode them in URLs.
2. Click **Connect** at the top of the dashboard and copy two strings:
   - **Transaction pooler** (port 6543) for Vercel. Username looks like `postgres.PROJECT_REF`.
   - **Session pooler** (port 5432) for the worker. It supports IPv4; the direct connection
     (`db.PROJECT_REF.supabase.co`) is IPv6-only on the free plan and the Oracle VM is IPv4.
3. Create the schema once, from the Mac, with the session pooler URL:

```
read -s "PW?DB password: "    # zsh (Mac); the password stays out of history and this transcript
export DATABASE_URL="postgresql://postgres.PROJECT_REF:${PW}@POOLER_HOST:5432/postgres"
.venv/bin/jobhunt db init; unset PW DATABASE_URL
```

Replace `PROJECT_REF` and `POOLER_HOST` with your values, and remove any `[YOUR-PASSWORD]` brackets
Supabase shows: type only the password at the prompt. Percent-encode reserved characters first.

Expect `Schema ready: backend=postgres, version=4`. Upgrading an existing DB: `jobhunt db init` (or just deploying; the web app and worker migrate on first connect). Re-running is harmless. A free Supabase
project pauses after 7 days of inactivity; the worker scans every 30 minutes, so it stays awake.

## 3. Vercel (website)

1. Import the GitHub repo `avi-kwok/jobhunt-v2` as a new project (framework preset: Other). Vercel
   detects `app.py`.
2. Environment variables (Production):
   - `DATABASE_URL` = the transaction pooler URL (6543)
   - `JOBHUNT_SECRET_KEY` = the key from step 1
   - `PUBLIC_BASE_URL` = `https://placeholder.vercel.app` (fixed in the next sub-step). Set its
     type to **Config**, not Secret: Vercel rejects Secret for `PUBLIC_`-prefixed names.
3. Deploy. Note the assigned `https://<name>.vercel.app` URL.
4. Set `PUBLIC_BASE_URL` to that URL (no trailing slash) and **redeploy**. Env var changes only
   apply to new deployments.
5. Check `https://<name>.vercel.app/healthz` returns `ok`.

## 4. Oracle (worker)

1. Create a **new** Always Free instance: shape VM.Standard.A1.Flex, 1 OCPU, 6 GB RAM, image
   Ubuntu 24.04 (or 22.04), region near Toronto, a public IP. Keep it isolated from any other
   instance (e.g. v1's):
   - Networking: **Create new virtual cloud network** and **Create new public subnet** (Always
     Free allows 2 VCNs). Sharing an existing VCN shares its security list, so tightening SSH
     here would change the other instance too.
   - SSH keys: **Generate a key pair for me**, download the private key, then on the Mac:
     `mv ~/Downloads/ssh-key-YYYY-MM-DD.key ~/.ssh/jobhunt-v2.key && chmod 600 ~/.ssh/jobhunt-v2.key`.
     Add a passphrase (`ssh-keygen -p -f ~/.ssh/jobhunt-v2.key`) and store it in the Keychain
     (`ssh-add --apple-use-keychain ~/.ssh/jobhunt-v2.key`). Use a new key, not another box's.

   If creation fails with **Out of host capacity**, retry later (different hours, or another
   availability domain). It is a free-tier capacity limit, not a config error.
2. Harden before first login (the VM holds DATABASE_URL and JOBHUNT_SECRET_KEY, which decrypt
   every subscriber's webhook):
   - **Instance metadata service: Version 2 only** (Details or Management tab, or Actions → Edit →
     advanced options). Blocks a redirect-based SSRF from reaching the metadata endpoint.
   - **SSH from your IP only:** Networking → subnet → Security → the new VCN's security list →
     edit the port 22 ingress rule's source from `0.0.0.0/0` to `<your IP>/32` (`curl ifconfig.me`).
     Add no other ingress rules; the worker only makes outbound requests. If your IP changes
     (new network), update this rule from the console.
   - **Verify the host key on first connect** (matters on untrusted networks): Actions → Console
     history → Capture, find `BEGIN SSH HOST KEY FINGERPRINTS`, and type `yes` at the SSH prompt
     only if its `SHA256:` fingerprint is in that list.
3. `ssh -i ~/.ssh/jobhunt-v2.key ubuntu@<public-ip>`, then confirm password logins are off
   (`sudo sshd -T | grep -i passwordauthentication` → `passwordauthentication no`), enable
   automatic security updates and reboots, and keep Ubuntu's default iptables rules (do not flush
   them or run anything that listens on a port):

```
sudo apt install -y unattended-upgrades
sudo dpkg-reconfigure -plow unattended-upgrades
echo 'Unattended-Upgrade::Automatic-Reboot "true";' | sudo tee /etc/apt/apt.conf.d/52jobhunt-reboot
```

   Then run the setup script:

```
curl -fsSL https://raw.githubusercontent.com/avi-kwok/jobhunt-v2/main/deploy/v2/worker-setup.sh | bash
```

   It installs the PGDG `postgresql-client`, clones the repo to `~/jobhunt-v2`,
   builds `.venv` from a standalone CPython installed with uv (it refuses a distribution Python), creates `~/jobhunt-v2/.env` (mode 600) if missing, and installs the crontab.
   Re-run it any time to update code; it never overwrites `.env`.
4. Fill `~/jobhunt-v2/.env` (`nano`):
   - `DATABASE_URL` = the **session pooler** URL (5432)
   - `JOBHUNT_SECRET_KEY` = the key from step 1, **byte-identical** to Vercel's (no stray
     newline or space). A mismatch aborts the scan; run `jobhunt doctor` (next step) first.
   - `ADMIN_WEBHOOK_URL` = a webhook for your private admin channel
5. Check:

```
cd ~/jobhunt-v2 && .venv/bin/jobhunt doctor
```

   All rows must say PASS (exit code 0). The `company endpoints` row confirms the tracked
   `companies.resolved.yaml` (ATS slugs for every company) came down with the clone; without it
   the scan fetches nothing.
6. Make pg_dump compatible. The client major version must be >= the server's:

```
psql "$(grep '^DATABASE_URL=' .env | cut -d= -f2-)" -c 'SHOW server_version;'
pg_dump --version
```

   If the server major is higher, re-run the setup script with `PG_CLIENT_VERSION=<server major>`.
7. Record today's postings without alerting anyone (so no backlog is sent to subscribers):

```
.venv/bin/jobhunt scan --seed --no-jitter
```

8. Confirm cron: `crontab -l` shows a block between `# BEGIN jobhunt-v2` and `# END jobhunt-v2`:
   scan every 30 min, Workday scan hourly at minute 7, missed-listing check daily 15:30 UTC, heartbeat daily 16:00 UTC, backup daily 09:00 UTC,
   update notes every 10 min. After 30 minutes `tail ~/jobhunt-v2/logs/worker.log` shows a scan; the Workday
   scan logs to `logs/workday/worker.log`.

## 5. Subscribe your own channel

Open the site, paste a webhook for a channel you control (not the admin one), submit. A message
with a private manage link appears in that channel. Open it and press **Activate**.

## 6. Smoke checks

- `https://<name>.vercel.app/healthz` is `ok`.
- The manage link only works from the channel message; resubmitting the same webhook issues a new
  link and kills the old one.
- On the worker: `.venv/bin/jobhunt subscriber list` shows your subscriber as `active` (masked id
  only, never the URL).
- Within a day or two of new postings you receive alerts; `.venv/bin/jobhunt heartbeat --no-notify`
  prints counts and a green status.
- The 16:00 UTC heartbeat arrives in the admin channel. Silence means the worker is down.
- `bash deploy/v2/backup.sh` (from `~/jobhunt-v2`) creates a file in `~/backups`.

## 7. Operations

- **Synopsys moved from `radancy` to `avature`** (2026-11-10). `Job.uid` is `source:company:external_id`, so
  every Synopsys posting gets a new uid and would alert again on Discord. Before the first scan that uses the
  avature entry on a live DB, run it silently once: `.venv/bin/jobhunt scan --seed --no-jitter`. It stores the
  postings without matching or delivering. The old `radancy` Synopsys rows stay as history and are not re-alerted.
  The same applies to any company whose `ats` changes in `companies.resolved.yaml`.
- **Logs** (on the worker, in `~/jobhunt-v2/logs/`): `worker.log` (scans), `heartbeat.log`,
  `backup.log`. They are gitignored and redacted, but treat them as private. Web logs: Vercel
  dashboard. Manage tokens appear in `GET /manage?t=` request logs, so treat those as sensitive.
  `eightfold_cookies_<host>.txt` holds the cookies of one Eightfold site, kept between scheduled scans.
  To reset them: `rm ~/jobhunt-v2/logs/eightfold_cookies_*.txt` (safe at any time; the next scheduled scan
  makes new ones, and its first requests may get a 429 that the retry handles).
- **Missed listings**: "Possibly missed postings" in the admin channel lists SimplifyJobs rows with no stored
  posting (`logs/recall.log`; run by hand with `.venv/bin/jobhunt recall`; reported ids are kept in
  `logs/recall_reported.json`). A listing can also appear because SimplifyJobs links a different id or URL.
- **Workday lane**: Workday boards (`politeness.separate_ats` in `config.yaml`) are skipped by the 30-minute scan and
  fetched by their own hourly cron line, `jobhunt scan --ats workday`, so its slow paced pass never delays other
  alerts. Its state lives in `logs/workday/` (`last_run.json`, `scan_history.jsonl`, `halted_companies.json`,
  `challenge_*.json`, `worker.log`, `scan.lock`); everything else in `logs/` is the main scan's. Run any lane command
  with the folder set: `JOBHUNT_LOGS_DIR=logs/workday .venv/bin/jobhunt halted list` (or `halted resume NAME`);
  `scan --ats workday` refuses to run without it. The daily heartbeat adds Workday fields (last scan, coverage, manual
  pauses, halted) and shows "degraded: workday scan stale" when the lane's last scan is over 3 h old or missing;
  `jobhunt doctor` has a "workday scan" row (PASS, or WARN when stale). Admin pings from a lane scan end with
  ` [workday]`. To change the Workday cadence, edit the cron line in `deploy/v2/worker-setup.sh` and re-run it
  (`7 * * * *` = hourly). Hourly scans read only the newest pages of whole-listed boards, with one full read per
  site per day; to force a full read of every board, delete `logs/workday/workday_full_reads.json`. The `--ats` scan has its own soft deadline, `politeness.ats_scan_deadline_seconds` (2400 s), below its cron `timeout 3300`; a pass killed by the timeout still keeps the postings it already fetched (stored one commit per company; a later scan tags them through `classify_untagged` once they are over an hour old), but loses that pass's alerts and its history and outcome lines. The database and the daily LLM budget file (`logs/llm_usage.json`) are shared.
- **Pause the worker**: `crontab -l | sed '/^# BEGIN jobhunt-v2/,/^# END jobhunt-v2/{/^[*0-9]/s/^/#PAUSED /;}' | crontab -`
  comments the job lines (markers stay). Re-running `worker-setup.sh` restores them. A running scan finishes
  (or is killed by `timeout 1800`).
- **Retention**: each scan deletes postings first seen and last seen more than 90 days ago, and
  `pending` subscribers (never activated) created more than 7 days ago. Active, paused and
  disabled subscribers are never expired.
- **Update code**: re-run `worker-setup.sh` on the worker; Vercel redeploys on every push to `main`.
- **Rotate `JOBHUNT_SECRET_KEY`**: generate a new one, set it in Vercel (redeploy) and the worker
  `.env`. Stored webhooks are encrypted with the old key and become unreadable: the worker disables
  those subscribers, and every subscriber must resubscribe on the site. Only rotate if the key leaked.
- **Scan exits 3 on every run with one subscriber**: a wrong key and a lone corrupt row look the
  same, and delivery stays blocked. Run `.venv/bin/jobhunt doctor`; if the key is fine, run
  `.venv/bin/jobhunt subscriber remove ID` for the bad row (see `subscriber list`).
- **Admin dashboard** (read-only: counts, 14-day trend, masked subscriber table; never webhook URLs
  or tokens). From your Mac:
  `ssh -L 8765:127.0.0.1:8765 ubuntu@VM 'cd jobhunt-v2 && .venv/bin/jobhunt dashboard'`, then open
  `http://127.0.0.1:8765/`. It is bound to localhost on the VM, needs no open port, and adds nothing to
  the public site. Ctrl+C (or closing the SSH session) stops it.
- **Remove a subscriber**: `.venv/bin/jobhunt subscriber remove ID`.
- **Resume a company whose posting IDs changed, alerting only yourself to its backlog**: (a) in the Workday lane
  folder, `JOBHUNT_LOGS_DIR=logs/workday .venv/bin/jobhunt halted resume "NAME"`; (b) one
  `JOBHUNT_LOGS_DIR=logs/workday .venv/bin/jobhunt scan --ats workday --no-notify` pass stores and classifies the
  postings and alerts nobody; (c) `.venv/bin/jobhunt deliveries skip "NAME" --only YOUR_ID` (dry run), then again with
  `--apply`: every other active subscriber now counts as already alerted; (d) the next hourly scan alerts only
  YOUR_ID. Postings first seen after step (c) alert everyone as usual. Run (c) before any other scan of that company.
- **Restore from backup** (`~/backups/jobhunt-<UTC stamp>.dump`, 7 newest kept). Use the session
  pooler URL, from a client whose major version is >= the server's:

```
read -rsp 'DB password: ' PW; echo    # bash (VM); keeps the password out of history and `ps`
PGPASSWORD="$PW" pg_restore --clean --if-exists --no-owner --no-privileges -d "postgresql://postgres.PROJECT_REF@POOLER_HOST:5432/postgres" ~/backups/jobhunt-YYYYMMDD-HHMMSS.dump
unset PW
.venv/bin/jobhunt doctor
```

  A restore needs the same `JOBHUNT_SECRET_KEY` that was in use when the dump was taken, or the
  restored webhooks are unreadable. Copy a dump off the VM occasionally (`scp`); the VM holds the only copies.

## 8. External ingest (`POST /ingest/posting`)

Off by default. Web (Vercel) env only; the worker needs nothing.

- **Enable**: generate a secret with `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
  In Vercel set `INGEST_SECRET` (type Secret) and `INGEST_ENABLED=true`, redeploy. Give the secret to
  the pushing pipeline as `Authorization: Bearer <secret>`.
- **Kill switch / disable**: set `INGEST_ENABLED=false` (or delete it) and redeploy; the route returns 503.
  Already-stored postings still go through the next scans normally.
- **Rotate**: set a new `INGEST_SECRET`, redeploy, give it to the pipeline. The old one stops working at once.
- Ingested postings are stored untagged (`source = muse-pipeline`); a worker scan over an hour later classifies
  them (up to 500 per scan) and delivers matches. Nothing delivers until the worker runs.

## Update notes (what subscribers hear after a push)

Every push with a user-visible change adds `updates/YYYY-MM-DD-<slug>.md`: a short plain-language
list (Discord markdown; with the feedback line the cron appends, max 4096 characters), dated the day it is pushed. Every 10 minutes the VM cron
runs `git fetch` and `jobhunt updates send --ref origin/main`, which posts each note it has not sent
yet as a green "What's new in jobhunt" embed (every announcement, including `jobhunt broadcast`, ends with a link to /feedback unless the text already contains "/feedback") to active subscribers who did not untick "jobhunt
updates" on /manage. Sent names are kept in `logs/updates_sent.json`; notes dated more than 3 days
back are never sent, so a lost log cannot resend history. Nothing is sent during quiet hours. The
cron only reads `origin/main`; it does not deploy (still `git pull` on the VM after a push).

## 9. Rate limits: how to tell and what to do

Scans fetch up to `politeness.max_workers` companies at once, but never more than
`politeness.per_host_concurrency` per API host (all Greenhouse companies share one host, each Workday
tenant has its own). Eightfold companies are also capped at 3 at once, and every other platform whose companies each have their own host (Oracle HCM, iCIMS, Phenom, Avature, Radancy, SuccessFactors, JazzHR, BambooHR, Pinpoint, Recruitee) at 2, across all their hosts
(`scheduler.ATS_CONCURRENCY`), since both limit per client IP across tenants (Workday 429'd ~55 tenants
in one scan on 2026-12-01). Workday runs one tenant and one search at a time, with a jittered 0.5-1.0 s gap
before every request. Any 429 on one host of a capped platform drops that platform's cap to 1 for the rest of the scan. The
`company_delay_min..max` pause applies per host. A 429 slows that host for the
rest of the scan (1 in flight, pause doubled); `breaker_threshold` (3) consecutive 429/403 answers trip
its circuit breaker: its remaining companies are skipped this scan and tried first on the next one.

**Early warning, then a per-company halt.** A host that answers 429 while retries still get through
pings #jobhunt-admin with "Close to a rate limit" (host, 429 count, its companies) when it answered
3+ 429s in one scan or 429s in two scans in a row (`logs/rate_last_429.json`); one or two 429s a retry
fixed stay quiet. At most once per host per 24 h (`logs/rate_warnings.json`). A company whose fetch fails on 429 is **halted**:
it goes into `logs/halted_companies.json` and later scans skip that company only; other companies,
on the same host too, keep polling. One red "🛑 Halted N companies (HTTP 429)" ping per scan lists them
and their hosts; that scan sends no yellow warnings. A halt ends by itself 1 h after it started (the next
scan polls the company again and prints the names), or sooner with `jobhunt halted resume "NAME"` /
`jobhunt halted resume --all`. `jobhunt halted list` shows what is halted, why (manual / challenge strike n / rate limit) and when it resumes. Every scan appends its per-host 429 counts and halts to
`logs/rate_history.jsonl` (last 2000 lines); `jobhunt halted history [--days N]` ranks hosts by 429s
(total, scans with 429, times halted) to show whether limits are getting worse.

**Bot challenge (Cloudflare).** An answer with `cf-mitigated: challenge` (Workday: HTTP 429 with an HTML
body, no Retry-After) is a bot check, not a rate limit, so it is never retried: one request per company, no
cooldown, no myworkdaysite.com fallback. Postings fetched before the challenge are kept (stored only for a
board already known, so a cut-off listing never becomes a silent first scan). The first challenged company of an ATS puts that ATS in caution for the rest of
the scan (Workday's request gap doubles; no location lookups or LLM description fetches), and once
`politeness.challenge_stop_after` (8) of its last `politeness.challenge_window` (10) finished companies were challenged (a wave; a steady per-tenant rate does not count) the rest of the ATS is deferred (run first
next scan). Each challenged company is halted (`logs/halted_companies.json`, reason `challenge`) for 30 minutes
(shorter than the hourly Workday scan, so it is tried again on the next scan). Consecutive challenged scans are
counted in `logs/challenge_strikes.json` and shown, they do not change the cool-off; a fetch with no error clears
the strikes, and `jobhunt halted resume NAME` does not. Single challenges stay in the console and scan history; only
a wave that stops an ATS sends the red "🛑 Bot challenge: N companies" ping (strike count per company), which
replaces the 429 halt ping and the yellow warnings for those hosts. An ATS stopped by the
limit is written to `logs/challenge_caution.json`; the next scan polls only half of its companies (deferred first)
and clears the entry. Scan history keeps the evidence (`failures[host].cf_mitigated`, `challenge_stopped`).
`Retry-After` (seconds or date, capped at 60 s) is always honored.

**Failing companies.** A company not read OK for over 24 h is tried every 3 hours (`skip_dead` in
`company_outcomes.jsonl` otherwise) and returns to every scan after one successful read. The heartbeat field
"Failing over 24 h" names them. To try one sooner, run a scan with `--force`.

**How to tell**
- **Dashboard** (section 7): "Last scan" (duration, scanned/deferred/errored, breaker-tripped hosts) and the
  "Hosts" table (requests, 429, 403, 5xx, retries, Retry-After honored, breaker skips), plus the slowest companies.
- **Heartbeat**: field "Rate limits (last scan)" = total 429/403 and tripped hosts, "Halted (rate limited)" =
  `none` or `N: names` of halted companies; the heartbeat turns yellow (🟡) when any host tripped or
  any company is halted. Red still means the scheduler is silent. "Coverage", "Paused (manual)",
  "LLM review (24 h)" and "Last new posting" come from `logs/scan_history.jsonl` and the DB; coverage
  under 90% or a failing LLM review replaces "healthy" with "degraded: ...".
- **`logs/worker.log`**: a `RATE LIMIT: circuit breaker tripped for host ...` line and, if the scan hit
  `scan_deadline_seconds`, a `SCAN DEADLINE ... deferred` line. Raw numbers: `logs/last_run.json`.

**What to change** (`politeness:` in `config.yaml`; defaults apply if a key is missing)
- A few 429s but no trips: usually fine. Persistent 429s on one host: lower `per_host_concurrency` (2 -> 1)
  and/or raise `company_delay_min` / `company_delay_max`.
- Breaker trips every scan on the same host: do the above, and check that host in a browser (403 can mean a
  block, not a limit). A halted company's postings are missed until you resume it; Simplify may still list them.
- Scans keep hitting the deadline (`deadline_hit` in the dashboard): raise `max_workers` (hosts differ) or lower
  the delays only if the Hosts table shows zero 429s. Keep `scan_deadline_seconds` below `timeout 1800`
  and `ats_scan_deadline_seconds` below `timeout 3300` with margin for in-flight fetches, classification and delivery
  (a regular scan also clamps itself to `schedule.max_run_seconds` minus 2 min if that watchdog is on; a scan started
  with `--ats` is not clamped, so keep `ats_scan_deadline_seconds` below the watchdog yourself).

## 10. LLM tie-break for ambiguous titles (optional)

A title whose only role match is an ambiguous discipline term (systems / integration / automation / build /
production / platform / infrastructure engineer, front end, mobile app) and that passes every other gate
(intern/co-op term, excludes, years, location, freshness) gets one Claude Haiku 5.5 call. Its yes/no
replaces the rules' verdict for that posting. Each posting is classified once, for all subscribers.
Every other title never reaches the LLM. Without `ANTHROPIC_API_KEY` the feature does nothing and the
rules decide.

- **Enable** (worker only; Vercel needs nothing). On the VM, in bash, so the key stays out of history,
  `ps` and the terminal:

```
cd ~/jobhunt-v2
read -rsp 'Anthropic API key: ' K; echo
sed -i '/^ANTHROPIC_API_KEY=/d' .env && printf 'ANTHROPIC_API_KEY=%s\n' "$K" >> .env; unset K
chmod 600 .env
.venv/bin/jobhunt doctor    # row "LLM tie-break" -> enabled (key set)
```

- **Caps** (`criteria.llm_tiebreak` in `config.yaml`): `max_calls_per_scan: 100`, `daily_usd_cap: 0.25`
  (UTC day). Spend = `response.usage` tokens x $0.10 / $0.50 per 1M (input / output), kept in
  `logs/llm_usage.json`. When a cap is reached, or on any API error, timeout (20 s, 1 retry), refusal or
  malformed answer, the rules decide that posting and the scan goes on.
- **Watch**: heartbeat field "LLM tie-break (today)" (calls and spend vs cap); dashboard section
  "LLM tie-break (today, UTC)"; a `LLM tie-break: ...` line in `worker.log` on scans that used it.
- **What it changed**: `posting_tags.categories` contains `"llm"` when the LLM decided, and a rejected
  posting has `reject_reason` starting with `llm: ` (then the model's short reason). `rules_version` is
  unchanged. Example: `SELECT uid, eligible, reject_reason FROM posting_tags WHERE categories LIKE '%"llm"%';`
  The `llm` marker is not shown in Discord alerts.
- **Disable**: remove the key (`sed -i '/^ANTHROPIC_API_KEY=/d' .env`). This takes effect on the next scan.
  You can also set `criteria.llm_tiebreak.enabled: false` in `config.yaml` (commit it, then re-run
  `worker-setup.sh`).
