"""jobhunt command-line interface."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import adapters  # noqa: F401 - registers adapters
from . import db as v2db
from . import crypto, health, llm_tiebreak, pipeline, recall as recall_check, scheduler, security, webhooks
from .adapters import base
from .adapters.simplify import CACHE_BODY as SIMPLIFY_CACHE
from .budget import BudgetExceeded, BudgetGuard  # tailor + `budget` command only
from .classify import LOCATION_REASON, Classification, classify
from .config import load_config
from .models import Job, LLMTiebreakConfig, PolitenessConfig
from .notifier import DiscordHTTPError, DiscordNotifier, _md_escape
from .watchdog import start_watchdog

app = typer.Typer(
    help="Personal SWE-internship scanner + resume tailor.",
    no_args_is_help=True,
    # Tracebacks must never print local variables: they hold DATABASE_URL (with its password),
    # webhook URLs and the secret key, and cron mails/logs would keep them.
    pretty_exceptions_show_locals=False,
)
# Under cron (no TTY) rich wraps at 80 columns, which splits log lines in worker.log.
console = Console(width=None if sys.stdout.isatty() else 400)

# One resolved .env (cwd-based) shared with security.audit()/preflight().
security.load_env()

# State folder; a separate-ATS lane scan (`scan --ats NAME`) runs with JOBHUNT_LOGS_DIR=logs/NAME.
LOGS_DIR = Path(os.environ.get("JOBHUNT_LOGS_DIR") or "logs")
# Set while a lane scan runs: every admin ping title then ends with " [NAME]".
_LANE: str | None = None
# Label for the machine this worker runs on (e.g. oracle-1), recorded in scan_history.jsonl and company_outcomes.jsonl.
ORIGIN = os.environ.get("JOBHUNT_ORIGIN", "").strip() or "unknown"
LAST_RUN_PATH = LOGS_DIR / "last_run.json"
CRON_LOG_PATH = LOGS_DIR / "worker.log"
# worker.log is appended on EVERY cron fire (incl. quiet-hour skips and flock skips: the
# shell opens the redirect before running the command), so a stale
# mtime is the reliable "the box/scheduler is dead" signal.
CRON_STALE_MINUTES = 90
LANE_STALE = timedelta(hours=3)  # a separate-ATS lane (hourly cron) with no scan for this long is degraded
# Companies whose fetch failed on HTTP 429. Scans skip them until HALT_AUTO_RESUME has passed
# or an admin runs `jobhunt halted resume NAME` (or `--all`). Other companies, same host
# included, keep polling.
HALTED_PATH = LOGS_DIR / "halted_companies.json"
HALT_AUTO_RESUME = timedelta(hours=1)
HALT_TEXT = f"{int(HALT_AUTO_RESUME.total_seconds() // 3600)} h"  # shown in every halt message
# A company whose fetch ended in a Cloudflare bot challenge is halted for a flat cool-off: a challenge
# says nothing about the next attempt, so it does not grow. It is shorter than the hourly Workday scan
# on purpose, so a challenged company is tried again on the next scan (`since` is stamped at the end
# of the scan). Strikes (consecutive challenged scans) are still counted in CHALLENGE_STRIKES_PATH
# ({company: n}; a fetch with no error removes the entry): they are shown, they do not change the cool-off.
CHALLENGE_COOLOFF = timedelta(minutes=30)
CHALLENGE_STRIKES_PATH = LOGS_DIR / "challenge_strikes.json"
# ATSes stopped by repeated bot challenges: {ats: ts}. The next scan polls only half of each
# listed ATS and clears the entry.
CHALLENGE_CAUTION_PATH = LOGS_DIR / "challenge_caution.json"
# Last early-warning ping per host: a host answering 429 that we still got through
# (retries worked) pings #jobhunt-admin at most once per RATE_WARN_COOLDOWN.
RATE_WARN_PATH = LOGS_DIR / "rate_warnings.json"
RATE_HISTORY_PATH = LOGS_DIR / "rate_history.jsonl"  # one line per scan: 429s per host + halts
RATE_HISTORY_MAX_LINES = 2000  # ~6 weeks at 48 scans/day
RATE_LAST_429_PATH = LOGS_DIR / "rate_last_429.json"  # hosts that answered 429 in the previous scan
RATE_WARN_MIN_429 = 3  # one or two 429s a retry fixed are noise, unless they repeat next scan
RATE_WARN_COOLDOWN = timedelta(hours=24)
# A board that answers 0 jobs with no error (e.g. it moved to another ATS) is tracked here:
# {company: {"since", "scans", "warned"}}. One admin ping after EMPTY_BOARD_SCANS empty scans in a row.
EMPTY_BOARDS_PATH = LOGS_DIR / "empty_boards.json"
EMPTY_BOARD_SCANS = 3
EMPTY_BOARD_MIN_POSTINGS = 5  # postings seen within the lookback, so tiny boards never ping
EMPTY_BOARD_LOOKBACK = timedelta(days=3)
# One line per completed scan (see health.py), and the last ping per health alert id.
SCAN_HISTORY_PATH = LOGS_DIR / "scan_history.jsonl"
# Per scan, what became of each company: {"ts", "origin", "lane", "c": {name: [state, jobs]}}; and when each was last read OK.
COMPANY_OUTCOMES_PATH = LOGS_DIR / "company_outcomes.jsonl"
COMPANY_OUTCOMES_RETENTION = timedelta(days=14)
COMPANY_LAST_OK_PATH = LOGS_DIR / "company_last_ok.json"
REFUSALS_PATH = LOGS_DIR / "refusals.jsonl"
REFUSALS_RETENTION = timedelta(days=5)
# A company not read OK for FAILING_AFTER is tried only by the scan in the first half of every
# DEAD_RETRY_HOURS-th UTC hour (cron at minute 0 or 7).
FAILING_AFTER = timedelta(hours=24)
DEAD_RETRY_HOURS = 3
JOB_DROPS_PATH = LOGS_DIR / "job_drops.json"
LOCATION_REJECTS_PATH = LOGS_DIR / "location_rejects.json"
LOCATION_REJECTS_MAX = 500
RECALL_REPORTED_PATH = LOGS_DIR / "recall_reported.json"
RECALL_MESSAGE_MAX = 1024
HEALTH_WARN_PATH = LOGS_DIR / "health_warnings.json"
HEALTH_WARN_COOLDOWN = timedelta(hours=24)  # per alert id


def _write_last_run_marker(
    companies: int, new_postings: int, alerts_sent: int, report: dict | None = None
) -> None:
    """Write logs/last_run.json describing the just-completed real scan (+ fetch measurements)."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "companies": companies,
        "new_postings": new_postings,
        "alerts_sent": alerts_sent,
        **(report or {}),
    }
    LAST_RUN_PATH.write_text(json.dumps(payload))


DB_HELP = "SQLite path, or postgres URL. Default: DATABASE_URL if set, else jobhunt_v2.db."

# ---- init -----------------------------------------------------------------

_CONFIG_STUB = """\
criteria:
  internship_terms: [intern, internship, "co-op", coop]
  role_terms: [software engineer, software developer, swe, sde, full stack, backend, frontend]
  exclude_terms: [senior, staff, principal, manager, director, new grad, phd]
  location_match_required: true
  freshness_minutes: 20160
budget:
  daily_usd: 0.50
  monthly_usd: 5.00
  max_calls_per_run: 60
  min_seconds_between_calls: 0.4
  max_consecutive_errors: 3
location_tiers:
  tier_1_local: [vancouver, toronto]
  tier_2_us_metros: [san francisco, "new york", seattle, boston]
  tier_3_rest_of_canada: [canada, montreal, ottawa, waterloo]
  tier_4_remote: [remote]
company_priorities:
  1: [Stripe]
companies:
  - name: Stripe
"""

_MASTER_STUB = """\
contact:
  name: "Your Name"
  email: "you@example.com"
summary: >
  One-paragraph summary of who you are.
skills:
  languages: [Python]
  frameworks: []
projects: []
experience: []
"""

_ENV_STUB = (
    "ANTHROPIC_API_KEY=\n"
    "# Admin channel for heartbeats (never subscriber webhooks).\n"
    "ADMIN_WEBHOOK_URL=\n"
    "# `jobhunt keygen` prints a value for this.\n"
    "JOBHUNT_SECRET_KEY=\n"
    "# Postgres (Supabase) URL; leave empty for local SQLite.\n"
    "DATABASE_URL=\n"
    "# Optional: contact address sent in the scraper User-Agent.\n"
    "JOBHUNT_CONTACT=\n"
    "# Optional: label for the machine this worker runs on (recorded in scan_history.jsonl and company_outcomes.jsonl).\n"
    "JOBHUNT_ORIGIN=\n"
)


def _write_if_missing(path: Path, content: str) -> bool:
    if path.exists():
        console.print(f"[yellow]exists, skipped[/] {path}")
        return False
    path.write_text(content)
    console.print(f"[green]created[/] {path}")
    return True


@app.command()
def init() -> None:
    """Scaffold config.yaml, .env, master_resume.yaml if missing."""
    _write_if_missing(Path("config.yaml"), _CONFIG_STUB)
    _write_if_missing(Path("master_resume.yaml"), _MASTER_STUB)
    _write_if_missing(Path(".env"), _ENV_STUB)
    _write_if_missing(Path(".env.example"), _ENV_STUB)


# ---- discover -------------------------------------------------------------

@app.command()
def discover(
    name: str = typer.Argument(None, help="Company name to resolve."),
    url: str = typer.Option(None, "--url", help="Careers URL to parse directly."),
    all_: bool = typer.Option(False, "--all", help="Resolve every company in config.yaml."),
    concurrency: int = typer.Option(
        8, "--concurrency", help="Companies resolved in parallel (--all)."
    ),
) -> None:
    """Resolve companies to concrete ATS endpoints."""
    from . import discover as disco

    cfg = load_config()

    if all_:
        console.print(
            f"Resolving {len(cfg.companies)} companies "
            f"({concurrency} in parallel)…"
        )

        def _progress(company, hit):
            status = f"[green]{hit.ats}:{hit.slug or hit.tenant}[/]" if hit else "[red]unresolved[/]"
            console.print(f"  P{company.priority} {company.name} -> {status}")

        resolved, unresolved = disco.discover_all(
            cfg.companies, progress=_progress, concurrency=concurrency
        )
        console.print(
            f"\n[green]{len(resolved)} resolved[/] -> companies.resolved.yaml, "
            f"[yellow]{len(unresolved)} unresolved[/] -> unresolved.txt"
        )
        return

    if not name:
        raise typer.BadParameter("provide a NAME, or use --all")

    result = disco.resolve(name, url=url)
    if result is None:
        console.print(f"[red]Could not resolve {escape(name)}[/]. Try passing --url <careers URL>.")
        raise typer.Exit(1)
    result.priority = cfg.company_priority.get(name, 4)
    console.print(f"[green]{escape(name)}[/] -> {escape(str(result.model_dump(exclude_none=True)))}")
    console.print("Add this to companies.resolved.yaml, or re-run `discover --all`.")


# ---- scan -----------------------------------------------------------------

# Kept as module names for callers/tests; the implementations live in pipeline.py.
_fetch_company = pipeline.fetch_company
_order_companies = pipeline.order_companies


def _in_quiet_hours(schedule, now=None) -> bool:
    """Whether the current time falls in the configured nightly quiet window."""
    if not (schedule and schedule.enabled):
        return False
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(schedule.quiet_tz)
    now = (now or datetime.now(tz)).astimezone(tz)
    cur = now.hour * 60 + now.minute
    sh, sm = map(int, schedule.quiet_start.split(":"))
    eh, em = map(int, schedule.quiet_end.split(":"))
    start, end = sh * 60 + sm, eh * 60 + em
    if start <= end:
        return start <= cur < end
    return cur >= start or cur < end  # window wraps past midnight


@app.command()
def scan(
    max_priority: int = typer.Option(
        None, "--max-priority", help="Only scan companies at tier <= N."
    ),
    no_notify: bool = typer.Option(
        False, "--no-notify", help="Ingest + classify + match, but print instead of sending."
    ),
    seed: bool = typer.Option(
        False,
        "--seed",
        help="Alias mode: ingest + classify postings WITHOUT matching or delivering. "
        "Run it before adding subscribers so existing postings predate their "
        "activated_at (subscribers only receive postings first seen after activation).",
    ),
    no_jitter: bool = typer.Option(
        False, "--no-jitter", help="Skip the random startup delay (for interactive runs)."
    ),
    force: bool = typer.Option(
        False, "--force", help="Run even during the configured nightly quiet hours."
    ),
    ats: str = typer.Option(
        None, "--ats",
        help="Scan only this ATS (one of politeness.separate_ats), with its own state folder: "
        "JOBHUNT_LOGS_DIR=logs/NAME. A plain scan skips those ATSes.",
    ),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """v2 pipeline: ingest -> classify -> match subscribers -> deliver.

    The only LLM use: ambiguous-only titles may get one Claude call each (criteria.llm_tiebreak,
    inert without an API key, hard caps per scan and per day; see llm_tiebreak.py)."""
    global _LANE
    scan_t0 = time.monotonic()
    # Only a scheduled scan may read less than everything.
    scheduled = not (seed or force or no_notify or no_jitter or db_path or max_priority is not None)
    cfg = load_config()
    separate = _separate_ats(cfg)
    if ats is not None and ats not in separate:
        console.print(f"[red]--ats {escape(ats)}: not in politeness.separate_ats ({', '.join(separate) or 'empty'}).[/]")
        raise typer.Exit(2)
    if ats is not None and LOGS_DIR.name != ats:
        console.print(f"[red]Run it as `JOBHUNT_LOGS_DIR=logs/{escape(ats)} jobhunt scan --ats {escape(ats)}`: "
                      f"state folder is {escape(str(LOGS_DIR))}.[/]")
        raise typer.Exit(2)
    _LANE = ats
    if ats is not None:
        cfg.companies = [c for c in cfg.companies if c.ats == ats]
    elif separate:
        left = {a: sum(1 for c in cfg.companies if c.ats == a) for a in separate}
        cfg.companies = [c for c in cfg.companies if c.ats not in separate]
        console.print("[dim]Left to their own scan: " + ", ".join(
            f"{n} {a} (`scan --ats {a}`)" for a, n in left.items()) + ".[/]")

    # Nightly quiet window: scheduled runs self-skip (seed/--force bypass it).
    if not seed and not force and _in_quiet_hours(cfg.schedule):
        s = cfg.schedule
        console.print(
            f"[dim]Quiet hours ({s.quiet_start}–{s.quiet_end} {s.quiet_tz}) — "
            "skipping. Use --force to override.[/]"
        )
        return

    if not seed:
        console.print(f"scan start {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    companies = _order_companies(cfg.companies, cfg.politeness)
    if max_priority is not None:
        companies = [c for c in companies if c.priority <= max_priority]
    resolved = [c for c in companies if c.ats]
    # Companies the previous scan could not get to (deadline / rate-limit breaker) go first.
    prev = _read_last_run() or {}
    resolved = pipeline.deferred_first(resolved, prev.get("deferred") or [])
    halted = _read_json(HALTED_PATH)
    expired = [n for n, info in halted.items() if _halt_expired(info)]
    if expired:
        for n in expired:
            del halted[n]
        _write_json(HALTED_PATH, halted)
        console.print(f"[green]Halt expired, polling again: {escape(', '.join(expired))}[/]")
    held = [c.name for c in resolved if c.name in halted]
    pre: dict[str, str] = {}  # companies not fetched this scan -> why (company_outcomes.jsonl)
    if held:
        resolved = [c for c in resolved if c.name not in halted]
        by_kind: dict[str, list[str]] = {"manual": [], "challenge": [], "429": []}
        for n in held:
            by_kind[_halt_kind(halted[n])].append(n)
            pre[n] = "halt_" + _halt_kind(halted[n])
        if by_kind["manual"]:
            console.print(
                f"[yellow]Paused by hand, skipping: {escape(', '.join(by_kind['manual']))}. "
                "`jobhunt halted resume NAME` to resume.[/]"
            )
        if by_kind["challenge"]:
            console.print(
                f"[yellow]Bot-challenge cool-off, skipping: {escape(', '.join(by_kind['challenge']))}. "
                "Each resumes by itself when its cool-off ends (`jobhunt halted list` shows when), "
                "or run `jobhunt halted resume NAME`.[/]"
            )
        if by_kind["429"]:
            console.print(
                f"[yellow]Rate-limit halt: skipping {escape(', '.join(by_kind['429']))}. "
                f"They resume automatically {HALT_TEXT} after the halt, or run `jobhunt halted resume NAME`.[/]"
            )
    if scheduled:
        skipped = _skipped_as_failing(_read_json(COMPANY_LAST_OK_PATH), health.read_history(COMPANY_OUTCOMES_PATH),
                                      datetime.now(timezone.utc))
        dead = [c.name for c in resolved if c.name in skipped]
        if dead:
            pre.update(dict.fromkeys(dead, "skip_dead"))
            resolved = [c for c in resolved if c.name not in skipped]
            console.print(f"[yellow]Not read for over 24 h, tried every {DEAD_RETRY_HOURS} h, skipping: "
                          f"{escape(', '.join(dead))}[/]")
    if not seed:
        for ats in _read_json(CHALLENGE_CAUTION_PATH):
            members = [c for c in resolved if c.ats == ats]
            if not members:
                continue
            keep = {id(c) for c in members[: (len(members) + 1) // 2]}
            pre.update({c.name: "skip_caution" for c in members if id(c) not in keep})
            resolved = [c for c in resolved if c.ats != ats or id(c) in keep]
            console.print(
                f"[yellow]Bot-challenge caution: {ats} was stopped last scan, so only "
                f"{len(keep)} of {len(members)} {ats} companies are scanned this time.[/]"
            )
        if _read_json(CHALLENGE_CAUTION_PATH):
            _write_json(CHALLENGE_CAUTION_PATH, {})

    # Cheap .env protections (perms, not git-tracked). No API key is needed.
    if not seed:
        try:
            for note in security.preflight():
                console.print(f"[dim]security: {note}[/]")
        except security.SecurityError as exc:
            console.print(f"[red]Security check failed:[/] {escape(str(exc))}")
            raise typer.Exit(2)

    if not seed and not no_notify:
        try:
            crypto.require_key()
        except crypto.CryptoError as exc:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(2)

    in_scope = [c for c in companies if c.ats != "simplify"]
    covered = sum(1 for c in in_scope if c.covered_by)
    console.print(
        f"Scanning {len(resolved)} resolved companies (of {len(in_scope)} in scope, "
        f"{covered} covered by a parent board)…"
    )

    # Hard watchdog + startup jitter (unchanged from v1).
    _watchdog = start_watchdog(cfg.schedule.max_run_seconds)
    pol = cfg.politeness
    if pol and pol.enabled and not no_jitter and not seed and pol.startup_jitter_seconds > 0:
        delay = random.uniform(0, pol.startup_jitter_seconds)
        console.print(f"[dim]startup jitter: sleeping {delay:.0f}s[/]")
        time.sleep(delay)

    errors: list[str] = []
    report = scheduler.ScanReport()
    # The scan's own clock starts at process start (incl. jitter); stay inside the watchdog too.
    # Deadline semantics: a positive value is a soft deadline; 0 means no deadline for that scan kind
    # (the scheduler treats 0 and None alike). A lane scan always hands ingest an explicit value, so it
    # never falls back to scan_deadline_seconds; an exhausted deadline stays a tiny positive one.
    deadline = pol.scan_deadline_seconds if pol else None
    if cfg.schedule and cfg.schedule.max_run_seconds > 0:
        deadline = min(deadline or 1e9, max(30.0, cfg.schedule.max_run_seconds - 120.0))
    if ats is not None:
        deadline = (pol or PolitenessConfig()).ats_scan_deadline_seconds  # lane: own process and lock, longer cron `timeout`
    if deadline:
        deadline = max(0.001, deadline - (time.monotonic() - scan_t0))
    log = lambda msg: console.print(msg, markup=False, highlight=False)  # noqa: E731
    totals = {"sent": 0, "failed": 0, "dry": 0, "disabled": 0}

    conn = v2db.connect(db_path)
    try:
        new_jobs = pipeline.ingest(
            cfg, conn, errors, resolved, report=report, deadline_seconds=deadline if ats is not None else deadline or None,
            fetch=partial(pipeline.fetch_company, state_dir=LOGS_DIR if scheduled else None),
        )
        _challenge_followup(report, halted, cfg.politeness.challenge_window)
        _rate_limit_followup(report, resolved, halted)
        _empty_board_followup(report, conn)
        v2db.set_meta(conn, "last_scan_at", v2db.utcnow_iso())  # home page "Last checked"
        tiebreak = _make_tiebreak(cfg)
        classified = pipeline.classify_new(cfg, conn, new_jobs, tiebreak)
        _log_location_rejects(classified)
        pipeline.retag_recent(cfg, conn, tiebreak=tiebreak)
        # postings pushed via POST /ingest/posting
        pipeline.classify_untagged(cfg, conn, tiebreak=tiebreak)
        if tiebreak is not None and (tiebreak.calls or tiebreak.capped):
            console.print(f"[dim]{escape(tiebreak.summary())}[/]")
        eligible = [j for j, c in classified if c.eligible]
        console.print(
            f"New fresh postings: {len(new_jobs)} · eligible: {len(eligible)}"
        )

        if not seed:
            subs = v2db.list_active_subscribers(conn)
            if not subs:
                console.print("[yellow]No active subscribers.[/]")
            plan = pipeline.match_subscribers(cfg, conn, subs)
            undecryptable: list[int] = []  # judged after the loop: bad row or wrong key?
            for sub in subs:
                try:
                    res = pipeline.deliver(
                        conn, sub, plan.get(sub.id, []), dry_run=no_notify, log=log
                    )
                except Exception as exc:  # noqa: BLE001 - one bad row must not starve the rest
                    try:
                        conn.rollback()
                        if isinstance(exc, crypto.CryptoError):
                            undecryptable.append(sub.id)
                            log(f"subscriber {sub.id}: stored webhook undecryptable")
                            continue
                        if isinstance(exc, webhooks.WebhookError):
                            v2db.disable_subscriber(
                                conn, sub.id, "stored webhook undecryptable or invalid"
                            )
                            totals["disabled"] += 1
                        else:
                            v2db.subscriber_failed(conn, sub.id)
                    except Exception:  # noqa: BLE001
                        pass
                    totals["failed"] += 1
                    log(f"subscriber {sub.id}: delivery error: {security.redact(str(exc))}")
                    continue
                totals["sent"] += res.sent
                totals["failed"] += res.failed
                totals["dry"] += int(res.dry_run)
                totals["disabled"] += int(res.disabled)
                if res.sent:
                    console.print(f"[green]Subscriber {sub.id}: sent {res.sent} alert(s).[/]")
                if res.skipped_over_cap:
                    console.print(
                        f"[dim]Subscriber {sub.id}: {res.skipped_over_cap} more queued "
                        "(per-cycle cap).[/]"
                    )
            if undecryptable:
                # Wrong worker key fails EVERY row; a corrupt row fails alone. Only disable
                # rows if some other subscriber still decrypts under this key.
                if not any(_decrypts(s) for s in subs if s.id not in undecryptable):
                    console.print(
                        "[red]Cannot decrypt any subscriber webhook: JOBHUNT_SECRET_KEY on "
                        "this worker does not match the web app's. No subscriber disabled.[/]"
                    )
                    raise typer.Exit(3)
                for sid in undecryptable:
                    v2db.disable_subscriber(conn, sid, "stored webhook undecryptable or invalid")
                    totals["disabled"] += 1
        pruned = v2db.prune_postings(conn)
        if pruned:
            console.print(f"[dim]Pruned {pruned} posting(s) older than {v2db.RETENTION_DAYS} days.[/]")
        expired = v2db.prune_pending_subscribers(conn)
        if expired:
            console.print(
                f"[dim]Removed {expired} pending subscriber(s) older than "
                f"{v2db.PENDING_EXPIRY_DAYS} days.[/]"
            )
    finally:
        conn.close()
        if not seed:
            _refusals(datetime.now(timezone.utc))

    # Real fetching/notifying is done — stand the watchdog down.
    _watchdog.cancel()

    if not seed:
        try:
            report.total_seconds = time.monotonic() - scan_t0
            _write_last_run_marker(
                len(resolved), len(new_jobs), totals["sent"], report.to_dict()
            )
        except Exception:  # noqa: BLE001 - liveness marker is best-effort only
            pass
        try:
            _scan_history_followup(report, cfg, tiebreak, len(new_jobs), len(eligible), totals, pre)
        except Exception as exc:  # noqa: BLE001 - history and health pings never break a scan
            console.print(f"[yellow]Scan history skipped:[/] {escape(security.redact(str(exc)))}")

    if errors:
        console.print(f"\n[yellow]{len(errors)} company error(s):[/]")
        for e in errors:
            console.print(f"  [red]•[/] {escape(security.redact(e))}", markup=True)


def _separate_ats(cfg) -> list[str]:
    """ATSes fetched by their own `scan --ats NAME` process (politeness.separate_ats)."""
    return list(getattr(getattr(cfg, "politeness", None), "separate_ats", None) or [])


def _scan_history_followup(report, cfg, tiebreak, new_postings: int, eligible: int, totals: dict,
                           pre: dict[str, str] | None = None) -> None:
    """Append this scan to logs/scan_history.jsonl, print the busiest hosts, run the health alerts."""
    now = datetime.now(timezone.utc)
    configured: dict[str, int] = {}
    for c in cfg.companies:
        if c.ats and c.ats != "simplify":
            configured[c.ats] = configured.get(c.ats, 0) + 1
    llm = {"calls": 0, "decided": 0, "fell_back": 0, "capped": 0, "last_error": None}
    if tiebreak is not None:
        llm = {"calls": tiebreak.calls, "decided": tiebreak.decided, "fell_back": tiebreak.fallbacks,
               "capped": tiebreak.capped, "last_error": tiebreak.last_error}
    entry = health.build_entry(
        report, configured=configured, halted=len(_read_json(HALTED_PATH)), llm=llm,
        new_postings=new_postings, eligible=eligible, alerts_sent=totals["sent"],
        alerts_failed=totals["failed"], now=now, origin=ORIGIN,
    )
    try:
        health.append_history(SCAN_HISTORY_PATH, entry, now)
    except OSError as exc:  # best-effort, like the other state files
        console.print(f"[yellow]Could not save {SCAN_HISTORY_PATH}:[/] {escape(str(exc))}")
    _company_outcomes(report, pre or {}, now)
    _job_drop_followup()
    top = ", ".join(f"{h['host']} {h['requests']} req / {h['jobs']} jobs" for h in entry["top_hosts"][:3])
    if top:
        console.print(f"[dim]top hosts: {escape(top)}[/]")
    _health_followup()


def _outcome_state(error: str | None) -> str:
    """company_outcomes.jsonl state of a finished company from its report error."""
    if not error:
        return "ok"
    if error == "challenge":
        return "challenge"
    if error == "HTTP 429":
        return "429"
    return f"err:{error}"


def _company_outcomes(report, pre: dict[str, str], now: datetime) -> None:
    """One company_outcomes.jsonl line for this scan, and company_last_ok.json for the `ok` ones."""
    c: dict[str, list] = {n: [s, 0] for n, s in pre.items()}
    c.update({n: ["skip_" + r, 0] for n, r in report.skipped.items()})
    for r in report.companies:
        e = r.get("error")
        c[r["name"]] = [_outcome_state(r.get("error")), r.get("jobs", 0)]
    try:
        health.append_history(COMPANY_OUTCOMES_PATH, {"ts": now.isoformat(), "origin": ORIGIN, "lane": _LANE, "c": c},
                              now, COMPANY_OUTCOMES_RETENTION)
    except OSError as exc:  # best-effort, like the other state files
        console.print(f"[yellow]Could not save {COMPANY_OUTCOMES_PATH}:[/] {escape(str(exc))}")
    ok = [n for n, (s, _) in c.items() if s == "ok"]
    if ok:
        _write_json(COMPANY_LAST_OK_PATH, {**_read_json(COMPANY_LAST_OK_PATH), **dict.fromkeys(ok, now.isoformat())})


def _failing(last_ok: dict, now: datetime) -> set[str]:
    """Companies whose last successful read is more than FAILING_AFTER old."""
    return {n for n, ts in last_ok.items() if (t := health._ts({"ts": ts})) and now - t > FAILING_AFTER}


def _skipped_as_failing(last_ok: dict, outcomes: list[dict], now: datetime) -> set[str]:
    """The failing companies this scan leaves out, never one that returned jobs lately. None in a retry
    slot, and none when nothing at all was read lately: that is a stopped worker, not dead sites."""
    failing = _failing(last_ok, now)
    retry = now.hour % DEAD_RETRY_HOURS == 0 and now.minute < 30
    if retry or len(failing) == len(last_ok):
        return set()
    return failing - {n for e in outcomes if (t := health._ts(e)) and now - t <= FAILING_AFTER
                      for n, (_, jobs) in (e.get("c") or {}).items() if jobs}


def _failing_names(folder: Path, names: list[str], halted: dict, now: datetime) -> list[str]:
    paused = {n for n, i in halted.items() if isinstance(i, dict) and "manual" in i}
    last_ok = _read_json(folder / COMPANY_LAST_OK_PATH.name)
    tried_long_ago = {
        n for e in health.read_history(folder / COMPANY_OUTCOMES_PATH.name)
        if (t := health._ts(e)) and now - t > FAILING_AFTER for n in e.get("c") or {}
    }
    return sorted((_failing(last_ok, now) | (tried_long_ago - set(last_ok))) & set(names) - paused)


def _failing_text(failing: list[str]) -> str:
    return f"{len(failing)}: {', '.join(failing)}"[:500] if failing else "none"


def _job_drop_followup() -> None:
    drops = health.job_drops(health.read_history(COMPANY_OUTCOMES_PATH), datetime.now(timezone.utc))
    told = _read_json(JOB_DROPS_PATH)
    new = [n for n in sorted(drops) if n not in told]
    text = "\n".join(f"{n}: {drops[n][0]} (7-day median {drops[n][1]:g})" for n in new)
    sent = bool(new) and _admin_status("⚠️ Job count dropped", [("Companies", text[:1024])], 0xF1C40F)
    now_told = {n: True for n in drops if n in told or sent}
    if now_told != told:
        _write_json(JOB_DROPS_PATH, now_told)


def _log_location_rejects(classified: list[tuple[Job, Classification]]) -> None:
    new = {(j.location or "")[:200]: f"{j.company} | {j.title}"[:200]
           for j, c in classified if c.reject_reason == LOCATION_REASON}
    if new:
        seen = {k: v for k, v in _read_json(LOCATION_REJECTS_PATH).items() if k not in new} | new
        _write_json(LOCATION_REJECTS_PATH, dict(list(seen.items())[-LOCATION_REJECTS_MAX:]))


def _refusals(now: datetime) -> None:
    hosts = base.STATS.refusals()
    if not hosts:
        return
    entry = {"ts": now.isoformat(), "origin": ORIGIN, "lane": _LANE, "hosts": hosts}
    try:
        try:
            health.append_history(REFUSALS_PATH, entry, now, REFUSALS_RETENTION)
        except UnicodeDecodeError:
            REFUSALS_PATH.write_text(REFUSALS_PATH.read_text(errors="ignore"))
            health.append_history(REFUSALS_PATH, entry, now, REFUSALS_RETENTION)
    except OSError as exc:
        console.print(f"[yellow]Could not save {REFUSALS_PATH}:[/] {escape(str(exc))}")


def _health_followup() -> None:
    """One yellow admin ping per health alert (health.alerts), each with its own
    HEALTH_WARN_COOLDOWN; the cooldown starts only once the ping was posted."""
    now = datetime.now(timezone.utc)
    warned = _read_json(HEALTH_WARN_PATH)
    sent = False
    for key, title, detail in health.alerts(health.read_history(SCAN_HISTORY_PATH), now):
        try:
            recent = now - datetime.fromisoformat(str(warned.get(key, ""))) < HEALTH_WARN_COOLDOWN
        except ValueError:
            recent = False
        if recent:
            continue
        if _admin_status(f"⚠️ {title}", [("Details", detail[:1024])], 0xF1C40F):
            warned[key], sent = now.isoformat(), True
    if sent:
        _write_json(HEALTH_WARN_PATH, warned)


def _make_tiebreak(cfg) -> llm_tiebreak.TieBreaker | None:
    """The scan's LLM tie-breaker, or None (disabled / no key / client setup failed)."""
    try:
        return llm_tiebreak.from_config(cfg.criteria.llm_tiebreak)
    except Exception as exc:  # noqa: BLE001 - never block a scan on the optional LLM
        console.print(f"[yellow]LLM tie-break off:[/] {escape(security.redact(type(exc).__name__))}")
        return None


def _llm_cfg(cfg) -> LLMTiebreakConfig:
    return getattr(getattr(cfg, "criteria", None), "llm_tiebreak", None) or LLMTiebreakConfig()


def _llm_today(cfg) -> dict:
    """Today's LLM tie-break usage + state, for the heartbeat and the dashboard."""
    lt = _llm_cfg(cfg)
    u = llm_tiebreak.read_usage()
    return {**u, "cap": lt.daily_usd_cap, "status": llm_tiebreak.status(lt)}


def _llm_line(info: dict) -> str:
    line = f"{info['calls']} calls · ${info['usd']:.4f} of ${info['cap']:.2f}"
    return line if info["status"].startswith("enabled") else f"{info['status']} · {line}"


# ---- rejudge --------------------------------------------------------------


@app.command()
def rejudge(
    since: str = typer.Option(None, "--since", help="YYYY-MM-DD: review postings first seen from this date."),
    out: Path = typer.Option(None, "--out", help="Phase 1: write proposed changes to this JSON file (no DB writes)."),
    apply: Path = typer.Option(None, "--apply", help="Phase 2: write a reviewed --out file to the DB (no LLM calls)."),
    max_calls: int = typer.Option(1000, "--max-calls", help="LLM call cap for this run."),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """Re-run the LLM review for postings classified while it was down (two phases)."""
    if (out is None) == (apply is None) or (out is not None and since is None) or (apply and since):
        console.print("[red]Use either `--since DATE --out FILE` or `--apply FILE`.[/]")
        raise typer.Exit(2)
    if apply is not None:
        entries = json.loads(apply.read_text())
        conn = v2db.connect(db_path)
        try:
            known = {r[0] for r in conn.execute("SELECT uid FROM postings").fetchall()}
            items = [(e["uid"], Classification(**e["new"])) for e in entries if e["uid"] in known]
            v2db.upsert_tags_many(conn, items)
        finally:
            conn.close()
        console.print(f"Wrote {len(items)} tag(s); {sum(c.eligible for _, c in items)} now eligible.")
        return
    try:
        datetime.fromisoformat(since)
    except ValueError:
        console.print("[red]--since must be YYYY-MM-DD.[/]")
        raise typer.Exit(2)
    cfg = load_config()
    tiebreak = _make_tiebreak(cfg)
    if tiebreak is None:
        console.print("[red]LLM tie-break is disabled or ANTHROPIC_API_KEY is not set.[/]")
        raise typer.Exit(1)
    tiebreak.describe = lambda job: None  # old postings may be closed; no board traffic from an admin re-run
    # caps are per scan: raise them for this run on a copy, leaving the loaded config alone
    tiebreak.cfg = tiebreak.cfg.model_copy(
        update={"max_calls_per_scan": max_calls, "max_generic_calls_per_scan": max_calls}
    )
    conn = v2db.connect(db_path)
    try:
        rows = v2db.rejudge_rows(conn, since)
    finally:
        conn.close()
    entries, to_ok, to_rej = [], 0, 0
    for row in rows:
        old = v2db.tags_from_row(row)
        before = tiebreak.decided
        new = classify(v2db.job_from_row(row), cfg.criteria, cfg.location_tiers, tiebreak)
        if tiebreak.decided == before or (new.eligible, new.reject_reason, new.categories) == (
            old.eligible, old.reject_reason, old.categories
        ):
            continue
        to_ok += new.eligible and not old.eligible
        to_rej += old.eligible and not new.eligible
        entries.append({
            "uid": row["uid"], "company": row["company"], "title": row["title"],
            "location_raw": row["location_raw"], "url": row["url"],
            "first_seen_at": row["first_seen_at"], "last_seen_at": row["last_seen_at"],
            "old": {"eligible": old.eligible, "reject_reason": old.reject_reason, "categories": old.categories},
            "new": asdict(new),
        })
    out.write_text(json.dumps(entries, indent=2))
    console.print(
        f"{len(rows)} row(s) considered; {tiebreak.calls} LLM call(s): {tiebreak.decided} decided, "
        f"{tiebreak.fallbacks} fell back, {tiebreak.capped} capped. "
        f"{to_ok} rejected -> eligible, {to_rej} eligible -> rejected; {len(entries)} change(s) in {out}."
    )
    if tiebreak.capped:
        console.print(f"[yellow]{tiebreak.capped} row(s) left unjudged (call cap {max_calls}).[/]")
    console.print(f"[dim]{escape(tiebreak.summary())}[/]")


# ---- list-matches ---------------------------------------------------------

@app.command("list-matches")
def list_matches(
    since: str = typer.Option(
        None, "--since", help="Only postings first seen since e.g. '7d' or ISO date."
    ),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """Print eligible stored postings, newest first."""
    since_dt = _parse_since(since)
    conn = v2db.connect(db_path)
    try:
        sql = (
            "SELECT p.*, t.level FROM postings p JOIN posting_tags t ON t.uid = p.uid "
            "WHERE t.eligible = 1"
        )
        params: list = []
        if since_dt is not None:
            sql += " AND p.first_seen_at >= ?"
            params.append(v2db.to_iso(since_dt))
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    rows = sorted(rows, key=lambda r: r["posted_at"] or "", reverse=True)

    table = Table(title="Eligible postings")
    for col in ("Company", "Location", "Level", "Title"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            r["company"],
            r["location_raw"] or "-",
            r["level"] or "-",
            f"[link={r['url']}]{r['title']}[/link]",
        )
    console.print(table)


# ---- db / keys / subscriber admin ------------------------------------------

db_app = typer.Typer(help="Database admin.", no_args_is_help=True)
app.add_typer(db_app, name="db")


@db_app.command("init")
def db_init(db_path: str = typer.Option(None, "--db", help=DB_HELP)) -> None:
    """Create the schema if missing (SQLite file or Postgres). Idempotent."""
    conn = v2db.connect(db_path)
    try:
        console.print(
            f"Schema ready: backend={conn.backend}, version={v2db.schema_version(conn)}"
        )
    finally:
        conn.close()


@app.command()
def keygen() -> None:
    """Print a new JOBHUNT_SECRET_KEY."""
    typer.echo(crypto.generate_secret_key())


REQUIRED_ENV = ("DATABASE_URL", "JOBHUNT_SECRET_KEY", "ADMIN_WEBHOOK_URL")


def run_doctor(live: bool = False) -> list[tuple[str, bool | str, str]]:
    """Worker health checks as (name, ok, detail); ok "warn" shows WARN and does not fail.
    Details never contain secret values.
    `live` makes one real LLM call (when the review is enabled and a key is set)."""
    checks: list[tuple[str, bool, str]] = []
    for name in REQUIRED_ENV:
        ok = bool(os.environ.get(name, "").strip())
        checks.append((f"env {name}", ok, "set" if ok else "missing"))
    admin = os.environ.get("ADMIN_WEBHOOK_URL", "").strip()
    if admin:
        try:
            webhooks.parse(admin)
            checks.append(("ADMIN_WEBHOOK_URL format", True, "valid Discord webhook"))
        except webhooks.WebhookError:
            checks.append(("ADMIN_WEBHOOK_URL format", False, "not a Discord webhook URL"))

    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        checks.append(("database reachable", False, "skipped: DATABASE_URL missing"))
        checks.append(("schema version", False, "skipped: database not checked"))
    else:
        conn = None
        try:
            conn = v2db.connect(url, ensure_schema=False)
            conn.execute("SELECT 1").fetchone()
            checks.append(("database reachable", True, conn.backend))
        except Exception as exc:  # noqa: BLE001 - class name only; messages can echo the URL
            checks.append(("database reachable", False, type(exc).__name__))
        if conn is not None:
            try:
                have = v2db.schema_version(conn)
                ok = have == v2db.SCHEMA_VERSION
                detail = f"{have}" if ok else (
                    f"found {have}, need {v2db.SCHEMA_VERSION}: run `jobhunt db init`"
                )
                checks.append(("schema version", ok, detail))
            except Exception:  # noqa: BLE001 - table missing on a fresh database
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                checks.append(("schema version", False, "not initialised: run `jobhunt db init`"))
            conn.close()
        else:
            checks.append(("schema version", False, "skipped: database unreachable"))

    min_ep = 50
    lt = LLMTiebreakConfig()
    try:
        loaded = load_config()
        lt = loaded.criteria.llm_tiebreak
        n = sum(1 for c in loaded.companies if c.ats and c.ats != "simplify")
        checks.append(
            (
                "company endpoints",
                n >= min_ep,
                f"{n} resolved" if n >= min_ep else f"{n} resolved, need >= {min_ep}: "
                "companies.resolved.yaml missing or stale (run `git pull`)",
            )
        )
        for lane in _separate_ats(loaded):
            ts = _lane_last_scan(lane)
            stale = ts is None or datetime.now(timezone.utc) - ts > LANE_STALE
            checks.append((f"{lane} scan", "warn" if stale else True,
                           f"last scan {_relative_time(ts)}" if ts else "no scan yet"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("company endpoints", False, f"config not loadable: {type(exc).__name__}"))

    # Informational (PASS) unless enabled with a key and `live`: then one real call must work.
    row = ("LLM tie-break", True, llm_tiebreak.status(lt))
    if live and llm_tiebreak.status(lt).startswith("enabled"):
        row = _llm_live_check(lt)
    checks.append(row)

    try:
        probe = "doctor-probe"
        ok = crypto.decrypt_url(crypto.encrypt_url(probe)) == probe
        checks.append(("secret key round-trip", ok, "ok" if ok else "mismatch"))
    except crypto.CryptoError as exc:
        checks.append(("secret key round-trip", False, str(exc)))  # messages never hold the key
    return checks


def _llm_live_check(lt: LLMTiebreakConfig) -> tuple[str, bool, str]:
    """One real review call on a fixed harmless posting; the detail is the class + HTTP status only."""
    name = "LLM tie-break"
    probe = Job(source="doctor", company="Example", external_id="probe", url="https://example.com",
                title="Software Engineering Intern", location="Toronto, ON")
    tb = None
    try:
        tb = llm_tiebreak.from_config(lt)
        resp = tb.client.messages.create(
            **llm_tiebreak.request_kwargs(lt.model, llm_tiebreak.SYSTEM_PROMPT, probe))
    except Exception as exc:  # noqa: BLE001 - never print the message: it can echo request details
        code = getattr(exc, "status_code", None)
        if tb is not None:
            tb.record_usage(None)
        return name, False, f"{type(exc).__name__} {code}" if code else type(exc).__name__
    tb.record_usage(resp)
    return name, True, "live call ok"


@app.command()
def doctor(
    no_live: bool = typer.Option(False, "--no-live", help="Skip the live LLM call."),
) -> None:
    """Check env vars, database, schema version, company endpoints and secret key. Exit 1 on any failure."""
    checks = run_doctor(live=not no_live)
    table = Table(title="jobhunt doctor")
    for col in ("Check", "Status", "Detail"):
        table.add_column(col)
    for name, ok, detail in checks:
        table.add_row(name, "[yellow]WARN[/]" if ok == "warn" else "[green]PASS[/]" if ok else "[red]FAIL[/]", detail)
    console.print(table)
    if not all(ok for _, ok, _ in checks):
        raise typer.Exit(1)
    console.print("[green]All checks passed.[/]")


subscriber_app = typer.Typer(help="Manage subscribers (admin).", no_args_is_help=True)
app.add_typer(subscriber_app, name="subscriber")

_COUNTRIES = {"CA", "US"}
_LEVELS = {"internship", "coop"}


def _csv(value: str, allowed: set[str], what: str, upper: bool) -> list[str]:
    items = [x.strip() for x in value.split(",") if x.strip()]
    items = [x.upper() if upper else x.lower() for x in items]
    if not items or not set(items) <= allowed:
        console.print(f"[red]--{what} must be a non-empty subset of {sorted(allowed)}[/]")
        raise typer.Exit(2)
    return list(dict.fromkeys(items))


@subscriber_app.command("add")
def subscriber_add(
    webhook_env: str = typer.Option(..., "--webhook-env", help="Env var holding the URL."),
    countries: str = typer.Option("CA,US", "--countries"),
    levels: str = typer.Option("internship,coop", "--levels"),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """Validate, encrypt and activate a subscriber immediately (admin path)."""
    cs = _csv(countries, _COUNTRIES, "countries", True)
    ls = _csv(levels, _LEVELS, "levels", False)
    try:
        hook = webhooks.parse(os.environ.get(webhook_env, ""))
        enc = crypto.encrypt_url(hook.url)
        h = crypto.webhook_hash(hook.url)
    except (webhooks.WebhookError, crypto.CryptoError) as exc:
        console.print(f"[red]{exc}[/]" if isinstance(exc, crypto.CryptoError)
                      else f"[red]${escape(webhook_env)}: {escape(str(exc))}[/]")
        raise typer.Exit(2)
    conn = v2db.connect(db_path)
    try:
        sid = v2db.add_subscriber(conn, h, enc, cs, ls, status="active")
    finally:
        conn.close()
    if sid is None:
        console.print("[yellow]That webhook is already subscribed; nothing added.[/]")
        raise typer.Exit(1)
    console.print(
        f"[green]Subscriber {sid} added and active[/] (webhook {webhooks.mask(hook.id)}); "
        "only postings first seen from now on are delivered."
    )


@subscriber_app.command("list")
def subscriber_list(db_path: str = typer.Option(None, "--db", help=DB_HELP)) -> None:
    """List subscribers: id, status, prefs, masked webhook id. Never a URL."""
    conn = v2db.connect(db_path)
    try:
        subs = v2db.list_subscribers(conn)
    finally:
        conn.close()
    table = Table(title="Subscribers")
    for col in ("ID", "Status", "Webhook", "Countries", "Levels", "Grad", "Activated", "Health"):
        table.add_column(col)
    for s in subs:
        try:
            masked = webhooks.mask(webhooks.parse(crypto.decrypt_url(s.webhook_enc)).id)
        except Exception:  # noqa: BLE001 - key missing/wrong: still list, never fail
            masked = "?"
        status = s.status + (f" ({s.disabled_reason})" if s.disabled_reason else "")
        table.add_row(
            str(s.id), status, masked, ",".join(s.countries), ",".join(s.levels),
            s.grad_date or "-", (s.activated_at or "-")[:19], f"ok={s.last_ok_at or '-'} fails={s.fail_count}",
        )
    console.print(table)


@subscriber_app.command("remove")
def subscriber_remove(
    sub_id: int = typer.Argument(..., metavar="ID"),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """Delete a subscriber and their delivery history."""
    conn = v2db.connect(db_path)
    try:
        ok = v2db.remove_subscriber(conn, sub_id)
    finally:
        conn.close()
    if not ok:
        console.print(f"[yellow]No subscriber {sub_id}.[/]")
        raise typer.Exit(1)
    console.print(f"Removed subscriber {sub_id}.")


deliveries_app = typer.Typer(help="Delivery history admin.", no_args_is_help=True)
app.add_typer(deliveries_app, name="deliveries")


@deliveries_app.command("skip")
def deliveries_skip(
    company: str = typer.Argument(..., metavar="NAME", help="Company name exactly as stored."),
    only: int = typer.Option(..., "--only", help="Subscriber ID that is NOT skipped."),
    apply: bool = typer.Option(False, "--apply", help="Write the rows (default: only print counts)."),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """Mark NAME's stored postings as already delivered to every active subscriber except --only."""
    conn = v2db.connect(db_path)
    try:
        if v2db.get_subscriber(conn, only) is None:
            console.print(f"[red]No subscriber {only}.[/]")
            raise typer.Exit(1)
        if not conn.execute("SELECT 1 FROM postings WHERE company=? LIMIT 1", (company,)).fetchone():
            console.print(f"[red]No stored postings for {escape(company)}.[/]")
            raise typer.Exit(1)
        n = v2db.skip_company_deliveries(conn, company, only, apply)
    finally:
        conn.close()
    console.print(
        f"{escape(company)}: {n['postings']} posting(s), {n['eligible']} eligible now; "
        f"{n['subscribers']} subscriber(s) skipped; "
        f"{n['inserts'] + n['upgrades']} row(s) {'written' if apply else 'would be written'} "
        f"({n['inserts']} new, {n['upgrades']} pending/failed -> sent)."
    )
    if not apply:
        console.print("[dim]Dry run: nothing written. Add --apply.[/]")


BROADCAST_FOOTER = "Job alerts only? Untick jobhunt updates on your manage page."
FEEDBACK_LINE = ("**Feedback?** Tell us what's working and what isn't (anonymous, about a minute): "
                 "https://jobhunt.avikwok.dev/feedback")


def _announcement_body(text: str) -> str:
    """Embed description: the text plus the default feedback ask, unless the author wrote one."""
    return text if "/feedback" in text else text + "\n\n" + FEEDBACK_LINE


@app.command()
def broadcast(
    message_file: Path = typer.Argument(..., exists=True, dir_okay=False,
                                        help="Discord-markdown text file; becomes the embed body (a feedback line is appended)."),
    to: list[int] = typer.Option(None, "--to", help="Only these active subscriber ids (repeatable)."),
    color: str = typer.Option("2ECC71", "--color", help="Embed sidebar colour, hex (default green)."),
    title: str = typer.Option("", "--title", help="Embed header (max 256 characters)."),
    yes: bool = typer.Option(False, "--yes", help="Required to send to every active subscriber."),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """Post one announcement embed to active subscribers (all, or --to ids) not opted out of updates."""
    text = message_file.read_text(encoding="utf-8").strip()
    body = _announcement_body(text)
    if not text or len(body) > 4096:  # Discord embed description limit
        console.print("[red]Message plus the feedback line must be 1-4096 characters.[/]")
        raise typer.Exit(2)
    if len(title) > 256:  # Discord embed title limit
        console.print("[red]--title must be at most 256 characters.[/]")
        raise typer.Exit(2)
    try:
        embed = {"description": body, "color": int(color.removeprefix("#").removeprefix("0x"), 16),
                 "footer": {"text": BROADCAST_FOOTER}}
        if title.strip():
            embed["title"] = title.strip()
    except ValueError:
        console.print("[red]--color must be hex, e.g. 2ECC71.[/]")
        raise typer.Exit(2)
    if not to and not yes:
        console.print("[red]Sending to every active subscriber needs --yes (or use --to ID).[/]")
        raise typer.Exit(2)
    conn = v2db.connect(db_path)
    try:
        subs = [s for s in v2db.list_active_subscribers(conn) if not to or s.id in to]
        missing = sorted(set(to or []) - {s.id for s in subs})
        if missing:
            console.print(f"[yellow]Not active, skipped: {missing}[/]")
        opted_out = [s.id for s in subs if s.updates_opt_out]
        if opted_out:
            console.print(f"[yellow]Opted out of updates, skipped: {opted_out}[/]")
        subs = [s for s in subs if not s.updates_opt_out]
        sent, failed = _send_to_subscribers(conn, subs, embed)
    finally:
        conn.close()
    console.print(f"Broadcast sent to {sent} subscriber(s); failed: {failed or 'none'}.")
    if failed:
        raise typer.Exit(1)


def _send_to_subscribers(conn, subs, embed: dict) -> tuple[int, list[int]]:
    """Post one embed to each subscriber; disables webhooks Discord says are gone."""
    sent, failed = 0, []
    for s in subs:
        try:
            hook = webhooks.parse(crypto.decrypt_url(s.webhook_enc))
            DiscordNotifier(hook.url).send_embeds([embed])
            sent += 1
        except Exception as exc:  # noqa: BLE001 - one bad webhook must not stop the rest
            failed.append(s.id)
            console.print(f"[red]subscriber {s.id}: {escape(security.redact(str(exc)))}[/]")
            if isinstance(exc, DiscordHTTPError) and exc.status_code in (401, 404):
                v2db.disable_subscriber(
                    conn, s.id, f"discord webhook returned {exc.status_code} (deleted/invalid)")
    return sent, failed


# ---- update notes: one updates/<YYYY-MM-DD>-<slug>.md per user-facing push ----------

UPDATES_DIR = "updates"
UPDATES_SENT_PATH = LOGS_DIR / "updates_sent.json"
UPDATES_MAX_AGE = timedelta(days=3)  # a lost sent-log must not resend old notes
UPDATES_TITLE = "What's new in jobhunt"
updates_app = typer.Typer(help="Tell subscribers what changed after a push.", no_args_is_help=True)
app.add_typer(updates_app, name="updates")


def _update_notes(ref: str | None) -> dict[str, str]:
    """{file name: text} of updates/*.md, from git REF (e.g. origin/main) or the working tree."""
    if ref is None:
        folder = Path(UPDATES_DIR)
        return {f.name: f.read_text(encoding="utf-8") for f in sorted(folder.glob("*.md"))}
    git = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True, check=True).stdout  # noqa: E731
    names = [n.rsplit("/", 1)[-1] for n in git("ls-tree", "--name-only", ref, f"{UPDATES_DIR}/").split()]
    return {n: git("show", f"{ref}:{UPDATES_DIR}/{n}") for n in sorted(names) if n.endswith(".md")}


@updates_app.command("send")
def updates_send(
    ref: str = typer.Option(None, "--ref", help="Read notes from this git ref (the VM cron uses origin/main)."),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """Send each update note not sent yet to active subscribers who did not opt out of updates."""
    if _in_quiet_hours(load_config().schedule):
        return  # held until morning; the cron retries
    done = _read_json(UPDATES_SENT_PATH)
    oldest = (datetime.now(timezone.utc) - UPDATES_MAX_AGE).strftime("%Y-%m-%d")
    todo = {n: t.strip() for n, t in _update_notes(ref).items() if n not in done and n[:10] >= oldest}
    if not todo:
        return
    conn = v2db.connect(db_path)
    try:
        subs = [s for s in v2db.list_active_subscribers(conn) if not s.updates_opt_out]
        for name, text in todo.items():
            body = _announcement_body(text)
            if not text or len(body) > 4096:
                console.print(f"[red]{name}: note plus the feedback line must be 1-4096 characters, not sent.[/]")
                continue
            embed = {"title": UPDATES_TITLE, "description": body, "color": 0x2ECC71,
                     "footer": {"text": BROADCAST_FOOTER}}
            sent, failed = _send_to_subscribers(conn, subs, embed)
            done[name] = datetime.now(timezone.utc).isoformat()  # never resend, even on partial failure
            _write_json(UPDATES_SENT_PATH, done)
            console.print(f"{name}: sent to {sent} subscriber(s); failed: {failed or 'none'}.")
    finally:
        conn.close()


feedback_app = typer.Typer(help="Read feedback from the web form (admin).", no_args_is_help=True)
app.add_typer(feedback_app, name="feedback")


def _plain(text: str) -> str:
    """User-written text, safe to print: no terminal control codes, no rich markup."""
    return escape("".join(c if c.isprintable() or c == "\n" else " " for c in text))


@feedback_app.command("list")
def feedback_list(
    limit: int = typer.Option(50, "--limit"),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """Newest feedback first."""
    conn = v2db.connect(db_path)
    try:
        rows = v2db.list_feedback(conn, limit)
    finally:
        conn.close()
    table = Table(title="Feedback", show_lines=True)
    for col in ("ID", "Sent", "Good", "Improve", "Features"):
        table.add_column(col)
    for fid, sent, good, improve, features in rows:
        table.add_row(str(fid), sent[:16], _plain(good) or "-", _plain(improve) or "-",
                      _plain(features) or "-")
    console.print(table)


# ---- recall ---------------------------------------------------------------


@app.command()
def recall(db_path: str = typer.Option(None, "--db", help=DB_HELP)) -> None:
    cfg = load_config()
    try:
        rows = json.loads((LOGS_DIR / SIMPLIFY_CACHE).read_bytes())
    except (OSError, ValueError):
        console.print("[yellow]No cached SimplifyJobs list yet.[/]")
        raise typer.Exit(1)
    now = datetime.now(timezone.utc)
    conn = v2db.connect(db_path, ensure_schema=False)
    try:
        missed = recall_check.missing(conn, recall_check.listings(rows, cfg, now))
    finally:
        conn.close()
    cutoff = now - recall_check.MAX_AGE
    told = {k: v for k, v in _read_json(RECALL_REPORTED_PATH).items()
            if (t := health._ts({"ts": v})) and t >= cutoff}
    lines: list[str] = []
    listed: list[Job] = []
    for job in (j for j in missed if j.external_id not in told):
        line = f"{_md_escape(job.company)}: {_md_escape(job.title[:100])} {job.url}"[:RECALL_MESSAGE_MAX]
        if len("\n".join([*lines, line])) > RECALL_MESSAGE_MAX:
            break
        lines.append(line)
        listed.append(job)
    console.print(f"{len(missed)} listing(s) not stored, {len(listed)} newly reported.")
    if listed and _admin_status("🔎 Possibly missed postings", [("Listed on SimplifyJobs", "\n".join(lines))], 0xF1C40F):
        told.update({j.external_id: j.posted_at.isoformat() for j in listed})
        _write_json(RECALL_REPORTED_PATH, told)


# ---- tailor ---------------------------------------------------------------

@app.command()
def tailor(
    url_or_path: str = typer.Argument(..., help="Job URL, file path, or raw JD text."),
    cover_letter: bool = typer.Option(False, "--cover-letter"),
    company: str = typer.Option(None, "--company"),
    role: str = typer.Option(None, "--role"),
) -> None:
    """Produce a tailored resume, gap report, and optional cover letter."""
    from .tailor.tailor import tailor as run_tailor

    cfg = load_config()

    # Same security preflight + spend guard as the scanner.
    try:
        for note in security.preflight():
            console.print(f"[dim]security: {note}[/]")
    except security.SecurityError as exc:
        console.print(f"[red]Security check failed:[/] {escape(str(exc))}")
        raise typer.Exit(2)
    if security.get_api_key(required=False) is None:
        console.print(
            "[red]ANTHROPIC_API_KEY is not set.[/] The tailor needs it — add it to .env."
        )
        raise typer.Exit(2)

    console.print("Tailoring (facts limited to master_resume.yaml)…")
    with BudgetGuard(cfg.budget) as guard:
        try:
            written = run_tailor(
                url_or_path,
                cover_letter=cover_letter,
                company=company,
                role=role,
                guard=guard,
                max_tokens=cfg.budget.sonnet_max_tokens,
            )
        except BudgetExceeded as exc:
            console.print(f"[red]Refused to spend:[/] {escape(str(exc))}")
            raise typer.Exit(2)
        spend = guard.status()

    for label, path in written.items():
        console.print(f"[green]{label}[/] -> {path}")
    console.print(
        f"[dim]spend: ${spend['spent_today']:.4f}/${spend['daily_cap']:.2f} today · "
        f"${spend['spent_month']:.4f}/${spend['monthly_cap']:.2f} this month[/]"
    )


# ---- security-check -------------------------------------------------------

@app.command("security-check")
def security_check() -> None:
    """Audit API-key protections: file permissions, git-ignore, tracking, format."""
    # Harden first, then report.
    for note in security.harden_env_permissions():
        console.print(f"[dim]{note}[/]")
    all_ok, checks = security.audit()

    table = Table(title="API key security audit")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Detail")
    for label, ok, detail in checks:
        table.add_row(
            label,
            "[green]PASS[/]" if ok else "[red]FAIL[/]",
            security.redact(detail),
        )
    console.print(table)
    if all_ok:
        console.print("[green]All safeguards in place.[/]")
    else:
        console.print(
            "[yellow]Some checks failed — fix before relying on the key.[/] "
            "Common fixes: `cp .env.example .env` and add the key; "
            "ensure `.env` is listed in .gitignore."
        )
        raise typer.Exit(1)


# ---- budget ---------------------------------------------------------------

@app.command()
def budget() -> None:
    """Show configured spend caps and current usage against them."""
    cfg = load_config()
    with BudgetGuard(cfg.budget) as guard:
        s = guard.status()
    c = cfg.budget
    table = Table(title="Spend safeguards")
    table.add_column("Limit")
    table.add_column("Value")
    table.add_row("Daily cap", f"${c.daily_usd:.2f}  (spent today: ${s['spent_today']:.4f})")
    table.add_row("Monthly cap", f"${c.monthly_usd:.2f}  (spent this month: ${s['spent_month']:.4f})")
    table.add_row("Max calls per run", str(c.max_calls_per_run))
    table.add_row("Min seconds between calls", str(c.min_seconds_between_calls))
    table.add_row("Circuit breaker (consecutive errors)", str(c.max_consecutive_errors))
    table.add_row("Haiku max output tokens", str(c.haiku_max_tokens))
    table.add_row("Sonnet max output tokens", str(c.sonnet_max_tokens))
    table.add_row("Guard enabled", str(c.enabled))
    console.print(table)


# ---- heartbeat ------------------------------------------------------------

def _relative_time(then: datetime | None, now: datetime | None = None) -> str:
    """Human-relative age like '12 min ago' / '3 hr ago' / 'just now'."""
    if then is None:
        return "unknown"
    now = now or datetime.now(timezone.utc)
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    secs = (now - then).total_seconds()
    if secs < 0:
        return "just now"
    mins = int(secs // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours} hr ago"
    days = hours // 24
    return f"{days} day ago" if days == 1 else f"{days} days ago"


def _read_json(path: Path) -> dict:
    """A small JSON state file as a dict; missing or corrupt reads as empty."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2))
    except OSError as exc:  # state is best-effort; never abort a scan over it
        console.print(f"[red]Could not save {path}:[/] {escape(str(exc))}")


def _admin_status(title: str, fields: list[tuple[str, str]], color: int) -> bool:
    """Best-effort status embed to #jobhunt-admin. False if unset/invalid or the post failed."""
    try:
        admin = webhooks.parse(os.environ.get("ADMIN_WEBHOOK_URL", ""))
        DiscordNotifier(admin.url).send_status(f"{title} [{_LANE}]" if _LANE else title, fields, color)
        return True
    except Exception as exc:  # noqa: BLE001 - a warning must never break the scan
        console.print(f"[yellow]Admin ping not sent:[/] {escape(security.redact(str(exc)))}")
        return False


def _halt_kind(info) -> str:
    """'manual' (a `manual` key: paused by hand), 'challenge' (bot-challenge cool-off) or '429'."""
    info = info if isinstance(info, dict) else {}
    if "manual" in info:
        return "manual"
    return "challenge" if info.get("reason") == "challenge" else "429"


def _halt_duration(info: dict) -> timedelta:
    """How long after `since` this halt lasts: CHALLENGE_COOLOFF for a bot challenge, else HALT_AUTO_RESUME."""
    if _halt_kind(info) == "challenge":
        return CHALLENGE_COOLOFF
    return HALT_AUTO_RESUME


def _halt_since(info: dict) -> datetime | None:
    try:
        since = datetime.fromisoformat(str((info or {}).get("since", "")))
    except ValueError:
        return None
    return since if since.tzinfo else since.replace(tzinfo=timezone.utc)


def _halt_expired(info: dict) -> bool:
    """True when a halt is older than its duration (HALT_AUTO_RESUME, or the challenge cool-off);
    a missing/unparseable `since` counts as old. A manual pause has `since` in the future, so it never expires."""
    since = _halt_since(info)
    return since is None or datetime.now(timezone.utc) - since >= _halt_duration(info)


def _append_rate_history(entry: dict) -> None:
    """Append one scan line to RATE_HISTORY_PATH, keeping the last RATE_HISTORY_MAX_LINES."""
    try:
        RATE_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        lines = RATE_HISTORY_PATH.read_text().splitlines() if RATE_HISTORY_PATH.exists() else []
        lines = (lines + [json.dumps(entry)])[-RATE_HISTORY_MAX_LINES:]
        RATE_HISTORY_PATH.write_text("\n".join(lines) + "\n")
    except OSError as exc:  # best-effort, like the other state files
        console.print(f"[red]Could not save {RATE_HISTORY_PATH}:[/] {escape(str(exc))}")


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _challenge_followup(report: scheduler.ScanReport, halted: dict, window: int = 10) -> None:
    """Halt each company whose fetch ended in a bot challenge (CHALLENGE_COOLOFF) and count its strikes;
    clear the strikes of companies that fetched cleanly; remember an ATS stopped this scan for the next
    one (CHALLENGE_CAUTION_PATH). Single challenges stay in the console and scan history: the red admin
    ping goes out only when a wave stopped an ATS."""
    now = datetime.now(timezone.utc)
    strikes = _read_json(CHALLENGE_STRIKES_PATH)
    old = json.dumps(strikes, sort_keys=True)
    for c in report.companies:
        if not c.get("error"):
            strikes.pop(c["name"], None)
    hit = [c for c in report.companies if c.get("error") == "challenge"]
    rows: list[str] = []
    for c in hit:
        n = int(strikes.get(c["name"]) or 0) + 1
        strikes[c["name"]] = n
        halted[c["name"]] = {"since": now.isoformat(), "host": c["host"], "reason": "challenge", "strikes": n}
        rows.append(f"{c['name']} ({_ordinal(n)} scan in a row)")
    if json.dumps(strikes, sort_keys=True) != old:
        _write_json(CHALLENGE_STRIKES_PATH, strikes)
    if report.challenge_stopped:
        _write_json(CHALLENGE_CAUTION_PATH, {a: now.isoformat() for a in report.challenge_stopped})
    if not hit:
        return
    _write_json(HALTED_PATH, halted)
    console.print(f"[yellow]Bot challenge, halted: {escape(', '.join(c['name'] for c in hit))}[/]")
    if not report.challenge_stopped:
        return
    what = ("No retries were sent. Postings fetched before the challenge were kept. Each company is "
            "tried again on the next scan, or run `jobhunt halted resume NAME`.")
    for ats in report.challenge_stopped:
        last = [c for c in report.companies if c.get("ats") == ats][-window:]
        k = sum(1 for c in last if c.get("error") == "challenge")
        what += f" {ats} was stopped for this scan: {k} of the last {len(last)} tenants were challenged."
    n = len(hit)
    _admin_status(f"🛑 Bot challenge: {n} compan{'y' if n == 1 else 'ies'}", [
        ("Companies", ", ".join(rows)[:1024]),
        ("Hosts", ", ".join(sorted({c["host"] for c in hit}))[:1024]),
        ("What happens", what[:1024]),
    ], 0xE74C3C)


def _rate_limit_followup(report: scheduler.ScanReport, companies: list, halted: dict) -> None:
    """Halt (silently) each company whose fetch failed on 429; warn admin about hosts that
    answered 429 but still served us, before any of their companies gets halted. A warning
    needs RATE_WARN_MIN_429+ 429s in one scan, or 429s in two scans in a row."""
    now = datetime.now(timezone.utc)
    failed = {c["name"]: c["host"] for c in report.companies if c.get("error") == "HTTP 429"}
    if failed:
        for name, host in failed.items():
            halted[name] = {"since": now.isoformat(), "host": host}
        _write_json(HALTED_PATH, halted)
        console.print(f"[yellow]Rate limited, halted for {HALT_TEXT}: {escape(', '.join(failed))}[/]")
        n = len(failed)
        _admin_status(f"🛑 Halted {n} compan{'y' if n == 1 else 'ies'} (HTTP 429)", [
            ("Companies", ", ".join(failed)[:1024]),
            ("Hosts", ", ".join(sorted(set(failed.values())))[:1024]),
            ("What happens", f"They are skipped and auto-resume after {HALT_TEXT}, or run "
                             "`jobhunt halted resume --all` now."),
        ], 0xE74C3C)
    warned = _read_json(RATE_WARN_PATH)
    last = _read_json(RATE_LAST_429_PATH)
    now_429 = {h: int(c.get("429", 0)) for h, c in report.hosts.items() if int(c.get("429", 0))}
    _append_rate_history({"ts": now.isoformat(), "hosts": now_429, "halted": list(failed),
                          "halted_hosts": list(failed.values())})
    if now_429 != last:
        _write_json(RATE_LAST_429_PATH, now_429)
    sent = False
    # a scan that halted companies sends only the red ping; it supersedes the yellow warnings
    challenged = {c["host"] for c in report.companies if c.get("error") == "challenge"}
    for host, n429 in ([] if failed else sorted(now_429.items())):
        if host in challenged:  # the bot-challenge ping covers it, not a rate-limit warning
            continue
        names = [c.name for c in companies if scheduler.host_key(c) == host and c.name not in failed]
        if not names or (n429 < RATE_WARN_MIN_429 and host not in last):
            continue
        try:
            recent = now - datetime.fromisoformat(warned.get(host, "")) < RATE_WARN_COOLDOWN
        except ValueError:
            recent = False
        if recent:
            continue
        if _admin_status(f"⚠️ Close to a rate limit: {host}", [
            ("Host", host),
            ("This scan", f"{n429} x 429, retries still got through"
                          + (f" (previous scan: {last[host]} x 429)" if host in last else "")),
            ("Companies", ", ".join(names)[:1024]),
            ("If it gets worse", f"A company whose fetch fails on 429 is skipped for {HALT_TEXT} (or until "
                                 "`jobhunt halted resume NAME`). Other companies keep polling."),
        ], 0xF1C40F):
            warned[host], sent = now.isoformat(), True
    if sent:
        _write_json(RATE_WARN_PATH, warned)


def _empty_board_followup(report: scheduler.ScanReport, conn) -> None:
    """Track companies whose board answers 0 jobs without an error; ping the admin once after
    EMPTY_BOARD_SCANS empty scans in a row. Errored or unscanned companies keep their entry."""
    state = _read_json(EMPTY_BOARDS_PATH)
    old = json.dumps(state, sort_keys=True)
    now = datetime.now(timezone.utc)
    recent = None
    due: list[tuple[str, str, int]] = []
    for c in report.companies:
        name = c["name"]
        if c.get("error"):
            continue
        if c.get("jobs"):
            state.pop(name, None)
            continue
        if recent is None:
            try:
                recent = v2db.recent_posting_counts(conn, v2db.to_iso(now - EMPTY_BOARD_LOOKBACK))
            except Exception as exc:  # noqa: BLE001 - a warning must never break the scan
                console.print(f"[yellow]Empty-board check skipped:[/] {escape(security.redact(str(exc)))}")
                return
        n = recent.get(name, 0)
        if name not in state and n < EMPTY_BOARD_MIN_POSTINGS:
            continue
        entry = state[name] = state[name] if isinstance(state.get(name), dict) else {}
        entry["since"] = entry.get("since") or now.isoformat()
        entry["scans"] = int(entry.get("scans") or 0) + 1
        entry["warned"] = bool(entry.get("warned"))
        if entry["scans"] >= EMPTY_BOARD_SCANS and not entry["warned"]:
            due.append((name, c.get("host") or "?", n))
    if due:
        k = len(due)
        if _admin_status(f"⚠️ Board went empty: {k} compan{'y' if k == 1 else 'ies'}", [
            ("Companies", "\n".join(f"{n} ({h}): {cnt} postings seen in the last "
                                    f"{EMPTY_BOARD_LOOKBACK.days} days" for n, h, cnt in due)[:1024]),
            ("What to check", "The board may have moved to another ATS. Re-resolve it or move it to "
                              "the can't-track list."),
        ], 0xF1C40F):
            for name, _, _ in due:
                state[name]["warned"] = True
    if json.dumps(state, sort_keys=True) != old:
        _write_json(EMPTY_BOARDS_PATH, state)


halted_app = typer.Typer(help=f"Companies halted after a rate limit; they auto-resume after {HALT_TEXT} (admin).", no_args_is_help=True)
app.add_typer(halted_app, name="halted")


def _lane_hint(verb: str, name: str | None = None) -> None:
    """Point at the state folder of a separate-ATS lane (from the main folder, or for NAME's ATS)."""
    try:
        cfg = load_config()
        lanes = _separate_ats(cfg)
        if name is not None:
            ats = next((c.ats for c in cfg.companies if c.name == name), None)
            lanes = [ats] if ats in lanes else []
    except Exception:  # noqa: BLE001 - a hint must never break the command
        return
    for lane in lanes:
        if LOGS_DIR.name != lane:
            arg = f' "{name}"' if name else ""
            console.print(f"[dim]{lane} state is kept apart: `JOBHUNT_LOGS_DIR=logs/{lane} jobhunt halted {verb}{arg}`.[/]")


@halted_app.command("list")
def halted_list() -> None:
    """Companies scans skip: paused by hand, bot-challenge cool-off, or rate limit (HTTP 429)."""
    halted = _read_json(HALTED_PATH)
    _lane_hint("list")
    if not halted:
        console.print("No halted companies.")
        return
    table = Table(title="Halted companies")
    for col in ("Company", "Host", "Since (UTC)", "Reason", "Resumes (UTC)"):
        table.add_column(col)
    for name, info in sorted(halted.items()):
        kind = _halt_kind(info)
        since = _halt_since(info)
        if kind == "manual":
            reason, resumes = "manual", "when resumed by hand"
        else:
            reason = f"challenge strike {info.get('strikes', 1)}" if kind == "challenge" else "rate limit"
            resumes = (since + _halt_duration(info)).isoformat()[:16] if since else "next scan"
        table.add_row(escape(name), str(info.get("host", "")), str(info.get("since", ""))[:16],
                      reason, resumes)
    console.print(table)


@halted_app.command("history")
def halted_history(days: int = typer.Option(7, "--days", help="Window in days.")) -> None:
    """Hosts ranked by 429s over the last N days (from logs/rate_history.jsonl)."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    stats: dict[str, list[int]] = {}  # host -> [total 429s, scans with 429, times halted]
    try:
        raw = RATE_HISTORY_PATH.read_text().splitlines()
    except OSError:
        raw = []
    for line in raw:
        try:
            e = json.loads(line)
            if datetime.fromisoformat(e["ts"]) < cutoff:
                continue
            for h, n in e.get("hosts", {}).items():
                row = stats.setdefault(h, [0, 0, 0])
                row[0] += int(n)
                row[1] += 1
            for h in e.get("halted_hosts", []):
                stats.setdefault(h, [0, 0, 0])[2] += 1
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    if not stats:
        console.print(f"No 429s in the last {days} days.")
        return
    table = Table(title=f"429s per host, last {days} days")
    for col in ("Host", "Total 429s", "Scans with 429", "Times halted"):
        table.add_column(col)
    for h, (total, scans, halts) in sorted(stats.items(), key=lambda kv: (-kv[1][0], kv[0])):
        table.add_row(escape(h), str(total), str(scans), str(halts))
    console.print(table)


@halted_app.command("resume")
def halted_resume(
    name: str = typer.Argument(None, help="Company name exactly as `jobhunt halted list` shows it."),
    all_: bool = typer.Option(False, "--all", help="Resume every halted company."),
) -> None:
    """Let the next scan poll this company (or --all) again."""
    halted = _read_json(HALTED_PATH)
    if all_:
        _write_json(HALTED_PATH, {})
        console.print(f"Resumed {len(halted)} compan{'y' if len(halted) == 1 else 'ies'}; the next scan polls them again.")
        return
    if name is None:
        console.print("[red]Give a company NAME or --all.[/]")
        raise typer.Exit(2)
    if halted.pop(name, None) is None:
        console.print(f"[red]{escape(name)} is not halted.[/]")
        _lane_hint("resume", name)
        raise typer.Exit(1)
    _write_json(HALTED_PATH, halted)
    console.print(f"Resumed {escape(name)}; the next scan polls it again.")


def _read_last_run(path: Path | None = None) -> dict | None:
    """Read logs/last_run.json, tolerating a missing or corrupt file."""
    path = path if path is not None else LAST_RUN_PATH
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _mtime(path: Path) -> datetime | None:
    """UTC mtime of a file, or None if it's missing/unreadable."""
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _coverage(hist: list[dict], halted: dict, now: datetime) -> tuple[int, int] | None:
    """health.coverage, minus the companies paused by hand (a deliberate pause is not degradation)."""
    cov = health.coverage(hist)
    return (cov[0], max(0, cov[1] - health.manual_pauses(halted, now)[0])) if cov else None


def _lane_fields(lane: str, names: list[str], now: datetime, reasons: list[str]) -> list[tuple[str, str]]:
    """Heartbeat fields for one separate-ATS lane, read from LOGS_DIR/lane; a stale or missing
    scan, or low coverage, adds a degraded reason."""
    d = LOGS_DIR / lane
    ts = _lane_last_scan(lane)
    halted_all = _read_json(d / HALTED_PATH.name)
    hist = health.read_history(d / SCAN_HISTORY_PATH.name)
    cov = _coverage(hist, halted_all, now)
    last = hist[-1] if hist else {}
    n_manual, manual_age = health.manual_pauses(halted_all, now)
    halted = sorted(n for n, i in halted_all.items() if not (isinstance(i, dict) and "manual" in i))
    if ts is None or now - ts > LANE_STALE:
        reasons.append(f"{lane} scan stale")
    if cov and cov[1] and cov[0] < health.COVERAGE_MIN * cov[1]:
        reasons.append(f"{lane} coverage {cov[0]} of {cov[1]} companies")
    failing = _failing_names(d, names, halted_all, now)
    if failing:
        reasons.append(f"{len(failing)} {lane} companies failing over 24 h")
    scan = _relative_time(ts, now)
    if ts is not None and last:
        scan += f" · {last.get('companies_scanned', 0)} scanned / {last.get('companies_errored', 0)} errored"
    return [
        (f"{lane} last scan", scan),
        (f"{lane} coverage", f"{cov[0]} of {cov[1]}" if cov else "n/a"),
        (f"{lane} paused (manual)", f"{n_manual}, {manual_age if manual_age == 'open-ended' else 'oldest ' + manual_age}" if n_manual else "none"),
        (f"{lane} halted", f"{len(halted)}: {', '.join(halted)}"[:1024] if halted else "none"),
        (f"{lane} failing over 24 h", _failing_text(failing)),
    ]


def _lane_last_scan(lane: str) -> datetime | None:
    """Completion time of the lane's last scan (its last_run.json), None if missing or unreadable."""
    try:
        return datetime.fromisoformat(_read_last_run(LOGS_DIR / lane / LAST_RUN_PATH.name)["ts"])
    except (TypeError, KeyError, ValueError):
        return None


def _heartbeat_db_counts(db_path: str | None) -> dict:
    """Watchlist-independent v2 DB stats (active subscribers, 24h postings/sent/failed)."""
    conn = v2db.connect(db_path)
    try:
        return v2db.stats_24h(conn)
    finally:
        conn.close()


@app.command()
def dashboard(
    port: int = typer.Option(8765, "--port", help="Local port (bound to 127.0.0.1 only)."),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """Read-only admin page on 127.0.0.1; reach it through an SSH tunnel. Ctrl+C to stop."""
    from .dashboard import make_server, render_page

    def page() -> str:
        now = datetime.now(timezone.utc)
        last_run = _read_last_run()
        scan_ts = None
        try:
            scan_ts = datetime.fromisoformat(last_run["ts"]) if last_run else None
        except (KeyError, ValueError):
            pass
        conn = v2db.connect(db_path)
        try:
            try:
                llm = _llm_today(load_config())
            except Exception:  # noqa: BLE001 - config unreadable: still render the page
                llm = None
            return render_page(
                conn, _relative_time(_mtime(CRON_LOG_PATH), now), _relative_time(scan_ts, now),
                last_run, llm,
            )
        finally:
            conn.close()

    server = make_server(port, page)
    console.print(f"Admin dashboard on http://127.0.0.1:{server.server_address[1]}/ (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def _last_new_postings(db_path: str | None, cfg, now: datetime) -> str:
    """Hours since the newest posting first seen, for the 4 ATSes with the most companies."""
    n: dict[str, int] = {}
    for c in cfg.companies:
        if c.ats and c.ats != "simplify":
            n[c.ats] = n.get(c.ats, 0) + 1
    parts = []
    try:
        conn = v2db.connect(db_path)
        try:
            for ats in sorted(n, key=lambda a: -n[a])[:4]:
                last = conn.execute(
                    "SELECT MAX(first_seen_at) FROM postings WHERE source = ?", (ats,)
                ).fetchone()[0]
                parts.append(f"{ats} {int((now - datetime.fromisoformat(last)).total_seconds() // 3600)} h"
                             if last else f"{ats} never")
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - informational field only
        return "n/a"
    return " · ".join(parts) or "n/a"


@app.command()
def heartbeat(
    no_notify: bool = typer.Option(
        False, "--no-notify", help="Print the summary to the console instead of posting."
    ),
    db_path: str = typer.Option(None, "--db", help=DB_HELP),
) -> None:
    """Post a periodic liveness/status summary to Discord (silence = broken)."""
    cfg = load_config()
    lanes = _separate_ats(cfg)
    watchlist = len([c for c in cfg.companies if c.ats and c.ats != "simplify" and c.ats not in lanes])
    counts = _heartbeat_db_counts(db_path)

    last_run = _read_last_run()
    last_scan_ts = None
    if last_run and last_run.get("ts"):
        try:
            last_scan_ts = datetime.fromisoformat(last_run["ts"])
        except ValueError:
            last_scan_ts = None

    cron_mtime = _mtime(CRON_LOG_PATH)
    now = datetime.now(timezone.utc)

    # Health verdict: worker.log fires on EVERY scheduled run, so a fresh mtime is
    # the liveness proof. Missing file -> unknown/unhealthy.
    if cron_mtime is None:
        healthy = False
        status_text = "no worker.log found — scheduler may never have run"
    else:
        age_min = int((now - cron_mtime).total_seconds() // 60)
        healthy = age_min <= CRON_STALE_MINUTES
        status_text = (
            "healthy" if healthy
            else f"no cron activity in {age_min} min — check the box"
        )

    hosts = (last_run or {}).get("hosts") or {}
    tripped = list((last_run or {}).get("breaker_hosts") or [])
    if last_run and "hosts" in last_run:
        n_rl = sum(int(h.get("429", 0)) + int(h.get("403", 0)) for h in hosts.values())
        rate_text = f"{n_rl} x 429/403 · {len(tripped)} host(s) tripped"
    else:
        rate_text = "n/a"
    if tripped:
        status_text += f" (rate limit breaker tripped: {', '.join(tripped)})"
    halted_all = _read_json(HALTED_PATH)
    halted = sorted(n for n, i in halted_all.items() if not (isinstance(i, dict) and "manual" in i))
    n_manual, manual_age = health.manual_pauses(halted_all, now)
    hist = health.read_history(SCAN_HISTORY_PATH)
    cov = _coverage(hist, halted_all, now)
    reasons = []
    if last_scan_ts is None or now - last_scan_ts > timedelta(minutes=CRON_STALE_MINUTES):
        reasons.append("main scan stale")
    failing = _failing_names(
        LOGS_DIR, [c.name for c in cfg.companies if c.ats and c.ats not in lanes], halted_all, now)
    if failing:
        reasons.append(f"{len(failing)} companies failing over 24 h")
    if cov and cov[1] and cov[0] < health.COVERAGE_MIN * cov[1]:
        reasons.append(f"coverage {cov[0]} of {cov[1]} companies")
    lane_fields: list[tuple[str, str]] = []
    for lane in lanes:
        lane_fields += _lane_fields(lane, [c.name for c in cfg.companies if c.ats == lane], now, reasons)
    if (llm_err := health.llm_failing(hist)) is not None:
        reasons.append(f"LLM review failing ({llm_err})")
    if reasons and healthy:
        status_text = status_text.replace("healthy", "degraded: " + "; ".join(reasons), 1)

    fields = [
        ("Status", status_text),
        ("Last cron fire", _relative_time(cron_mtime, now)),
        ("Last completed scan", _relative_time(last_scan_ts, now)),
        ("Watchlist", str(watchlist)),
        ("Coverage", f"{cov[0]} of {cov[1]}" if cov else "n/a"),
        ("Active subscribers", str(counts["active_subscribers"])),
        ("Signups / activations (24h)", f"{counts['signups_24h']} / {counts['activations_24h']}"),
        ("Pending / disabled", f"{counts['pending_subscribers']} / {counts['disabled_subscribers']}"),
        ("Postings (24h)", str(counts["postings_24h"])),
        ("Deliveries sent (24h)", str(counts["sent_24h"])),
        ("Deliveries failed (24h)", str(counts["failed_24h"])),
        ("Rate limits (last scan)", rate_text),
        ("Halted (rate limited)", f"{len(halted)}: {', '.join(halted)}"[:1024] if halted else "none"),
        ("Paused (manual)", f"{n_manual}, {manual_age if manual_age == 'open-ended' else 'oldest ' + manual_age}" if n_manual else "none"),
        ("Failing over 24 h", _failing_text(failing)),
        *lane_fields,
        ("LLM review (24 h)", health.llm_24h(hist, now)),
        ("Last new posting", _last_new_postings(db_path, cfg, now)),
        ("LLM tie-break (today)", _llm_line(_llm_today(cfg))),
    ]

    if healthy and (tripped or halted):
        title, color = "🟡 jobhunt heartbeat — rate limited", 0xF1C40F
    elif healthy and reasons:
        title, color = "🟡 jobhunt heartbeat — degraded", 0xF1C40F
    elif healthy:
        title, color = "🟢 jobhunt heartbeat", 0x2ECC71
    else:
        title, color = "🔴 jobhunt — no recent activity", 0xE74C3C

    if no_notify:
        table = Table(title=title)
        table.add_column("Field")
        table.add_column("Value")
        for name, value in fields:
            table.add_row(name, value)
        console.print(table)
        return

    # Admin channel only. Never DISCORD_WEBHOOK_URL, never a subscriber webhook.
    try:
        admin = webhooks.parse(os.environ.get("ADMIN_WEBHOOK_URL", ""))
    except webhooks.WebhookError:
        console.print("[yellow]Heartbeat not posted:[/] ADMIN_WEBHOOK_URL is unset or invalid.")
        return
    try:
        DiscordNotifier(admin.url).send_status(title, fields, color)
        console.print(f"[green]Posted heartbeat to Discord[/] ({status_text}).")
    except Exception as exc:  # noqa: BLE001
        console.print(f"[yellow]Heartbeat not posted:[/] {escape(security.redact(str(exc)))}")


# ---- helpers --------------------------------------------------------------

def _decrypts(sub) -> bool:
    try:
        crypto.decrypt_url(sub.webhook_enc)
        return True
    except crypto.CryptoError:
        return False


def _parse_since(since: str | None) -> datetime | None:
    if not since:
        return None
    if since.endswith("d") and since[:-1].isdigit():
        return datetime.now(timezone.utc) - timedelta(days=int(since[:-1]))
    try:
        return datetime.fromisoformat(since)
    except ValueError:
        return None


if __name__ == "__main__":
    app()
