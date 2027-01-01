"""v2 pipeline stages as plain functions: ingest -> classify_new -> match_subscribers -> deliver.

The only LLM use is the optional ambiguous-title tie-breaker passed to the classify stage
(llm_tiebreak.py), once per posting, never per subscriber. Every stage takes an open
db.Conn (SQLite or Postgres, see db.connect) so tests can drive them with temp databases
and fake adapters.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import crypto, db, scheduler, webhooks
from .adapters import base, workday
from .adapters.base import get_adapter
from .classify import LOCATION_REASON, RULES_VERSION, Classification, classify
from .llm_tiebreak import TieBreaker
from .match import matches, sort_key
from .matcher import _is_unresolved_location, dedupe_by_uid, is_fresh
from .models import AppConfig, CompanyConfig, Job, PolitenessConfig
from .notifier import DiscordHTTPError, DiscordNotifier, MAX_EMBEDS_PER_MESSAGE, alert_embed
from .security import redact

MAX_ALERTS_PER_SUBSCRIBER_PER_CYCLE = 30
STALE_REASON = "stale (older than freshness window at ingest)"
FIRST_SCAN_REASON = "first scan of a newly tracked board (posting age unknown or over 24h)"
FIRST_SCAN_MAX_AGE = timedelta(hours=24)
RETAG_MAX_AGE = timedelta(hours=48)
# Sources whose posted_at is a last-edit or republish time, not when the role went up: an
# old role edited today looks new, so a board's first scan never trusts them.
_EDIT_TIME_SOURCES = frozenset({"greenhouse", "digitalrecruiters"})


# ---- fetch helpers (moved from cli) ---------------------------------------


def fetch_company(company, errors: list[str], state_dir: Path | None = None) -> list[Job]:
    if not company.ats:
        return []
    try:
        adapter = get_adapter(company.ats)
        adapter.state_dir = state_dir
        try:
            return adapter.fetch(company)
        finally:
            adapter.close()
    except Exception as exc:  # noqa: BLE001 - collect, never abort the run
        err = scheduler.FetchError(f"{company.name} ({company.ats}): {exc}")
        err.error_class = scheduler.error_class_of(exc)
        errors.append(err)
        return list(getattr(exc, "partial", ()))  # a bot challenge keeps what was fetched before it


def order_companies(companies: list, politeness) -> list:
    """Order by priority tier; optionally shuffle within each tier per run."""
    ordered = sorted(companies, key=lambda c: c.priority)
    if not (politeness and politeness.enabled and politeness.shuffle_within_tier):
        return ordered
    out: list = []
    i = 0
    while i < len(ordered):
        j = i
        while j < len(ordered) and ordered[j].priority == ordered[i].priority:
            j += 1
        group = ordered[i:j]
        random.shuffle(group)
        out.extend(group)
        i = j
    return out


def deferred_first(companies: list, deferred: list[str]) -> list:
    """Companies the previous scan did not get to (deferred) go first; order is otherwise kept."""
    names = set(deferred)
    return [c for c in companies if c.name in names] + [c for c in companies if c.name not in names]


# ---- stage 1: ingest ------------------------------------------------------


def ingest(
    cfg: AppConfig,
    conn: db.Conn,
    errors: list[str],
    companies: list,
    *,
    fetch: Callable[[object, list[str]], list[Job]] = fetch_company,
    now: datetime | None = None,
    report: scheduler.ScanReport | None = None,
    deadline_seconds: float | None = None,
) -> list[Job]:
    """Fetch every company concurrently, store postings not seen before, return the new FRESH ones.

    Fetching is scheduled per API host (see scheduler.py); this (main) thread does every DB
    write, one commit batch per company as it finishes. Stale new postings (outside
    criteria.freshness_minutes) are stored and tagged ineligible ("stale") immediately, so
    they are never delivered; only fresh new Jobs are returned for classification (in
    `companies` order, whatever order the fetches finished in).
    `deadline_seconds` defaults to politeness.scan_deadline_seconds. `report`, if given, is
    filled with timings, host stats and the deferred company names.
    """
    now = now or datetime.now(timezone.utc)
    pol = cfg.politeness or PolitenessConfig(enabled=False)
    report = report if report is not None else scheduler.ScanReport()
    if deadline_seconds is None:
        deadline_seconds = pol.scan_deadline_seconds
    stats = base.begin_scan()
    t0 = time.monotonic()
    fresh_by_idx: dict[int, list[Job]] = {}
    read_before = db.meta_keys(conn, "read:")
    for out in scheduler.fetch_concurrently(
        companies, pol, fetch, report, deadline_seconds=deadline_seconds
    ):
        errors.extend(out.errors)
        report.scanned += 1
        report.errored += bool(out.errors)
        jobs = dedupe_by_uid(out.jobs)
        seen_at = db.to_iso(now)
        if out.error_class == "challenge":
            # a cut-off listing must not become a board's silent first scan: the rest would alert later
            known = {k: db.board_known(conn, k[0], k[1], seen_at, site=k[2]) for k in {_board_key(j) for j in jobs}}
            jobs = [j for j in jobs if known[_board_key(j)]]
        report.companies.append({
            "name": out.company.name, "host": out.host, "seconds": round(out.seconds, 2),
            "jobs": len(jobs), "error": out.error_class,
            "ats": out.company.ats,
        })
        names = out.company.simplify_companies or [out.company.name]
        unread = {_read_key(out.company, n) for n in names} - read_before
        if not jobs:
            _mark_read(conn, out, unread)
            continue
        db.touch_postings(conn, [j.uid for j in jobs], now=now)
        stale: list[tuple[str, Classification]] = []
        fresh: list[Job] = []
        new_jobs = db.insert_new_postings(conn, jobs, seen_at=seen_at)
        # a board read OK before is known even if it has never listed anything; an extra
        # Workday site can fail on its own, so only the main site counts
        new_board = {
            k for k in _new_boards(conn, new_jobs, seen_at)
            if _read_key(out.company, k[1]) not in read_before or k[2] not in (None, out.company.site)
        }
        for job in new_jobs:
            if not is_fresh(job, cfg.criteria.freshness_minutes, now=now):
                reason = STALE_REASON
            elif _board_key(job) in new_board and not _surely_recent(job, now):
                reason = FIRST_SCAN_REASON
            else:
                fresh.append(job)
                continue
            stale.append((
                job.uid,
                Classification(eligible=False, reject_reason=reason, rules_version=RULES_VERSION),
            ))
        db.upsert_tags_many(conn, stale)
        _mark_read(conn, out, unread)
        fresh_by_idx[out.idx] = fresh
    report.ingest_seconds = time.monotonic() - t0
    report.hosts = stats.snapshot()
    report.failures = stats.failures()
    for h in report.breaker_hosts:
        skipped = report.hosts.get(h, {}).get("skipped_by_breaker", 0)
        errors.append(
            f"RATE LIMIT: circuit breaker tripped for host {h} (consecutive 429/403): "
            f"{skipped} company(ies) skipped, deferred to the next scan"
        )
    if report.deadline_hit:
        errors.append(
            f"SCAN DEADLINE ({deadline_seconds:.0f}s) reached: {len(report.deferred)} "
            "company(ies) not scanned, deferred to the next scan"
        )
    return [j for idx in sorted(fresh_by_idx) for j in fresh_by_idx[idx]]


def _board_key(job: Job) -> tuple[str, str, str | None]:
    site = workday.site_of(job.url) if job.source == "workday" else None
    return (job.source, job.company, site)


def _read_key(company: CompanyConfig, name: str) -> str:
    c = company
    return "read:" + "|".join(str(x or "") for x in (c.ats, name, c.slug, c.host, c.tenant, c.wd, c.site))


def _mark_read(conn: db.Conn, out: scheduler.Outcome, unread: set[str]) -> None:
    if not out.errors and not out.error_class:
        for key in unread:
            db.set_meta(conn, key, db.utcnow_iso())


def _new_boards(conn: db.Conn, new_jobs: list[Job], seen_at: str) -> set[tuple]:
    """Boards (see db.board_known) of these new postings that had no posting before this scan.

    A newly added company, or a newly added Workday site, lists every role it already has
    open on its first scan. Those must not alert as if just posted (Workday gives no
    posting date, so the freshness window cannot catch them)."""
    keys = {_board_key(j) for j in new_jobs}
    return {k for k in keys if not db.board_known(conn, k[0], k[1], seen_at, site=k[2])}


def _surely_recent(job: Job, now: datetime) -> bool:
    """True only when the posting is provably under FIRST_SCAN_MAX_AGE old."""
    if job.source == "workday":
        return (job.posted_note or "").strip().lower() == "posted today"
    if job.posted_at is None or job.source in _EDIT_TIME_SOURCES:
        return False
    posted = job.posted_at if job.posted_at.tzinfo else job.posted_at.replace(tzinfo=timezone.utc)
    return now - posted <= FIRST_SCAN_MAX_AGE


# ---- stage 2: classify ----------------------------------------------------


def resolve_opaque_locations(
    conn: db.Conn,
    jobs: list[Job],
    resolver: Callable[[str | None], str | None] = workday.resolve_locations,
) -> int:
    """Workday lists multi-location postings as "2 Locations", which would pass the
    CA/US gate unseen. For each new one, fetch the real locations (one detail request)
    and store them, so classify sees e.g. "Israel, Yokneam; Israel, Tel Aviv".
    On failure the opaque value stays (and still passes). Makes no request while Workday is
    in caution (bot challenge this scan). Returns how many resolved."""
    n = 0
    if base.STATS.in_caution("workday"):
        return n
    for job in jobs:
        if job.source != "workday" or not _is_unresolved_location(job.location):
            continue
        loc = resolver(job.url)
        if loc:
            job.location = loc
            db.update_location(conn, job.uid, loc)
            n += 1
    return n


def classify_new(
    cfg: AppConfig, conn: db.Conn, jobs: list[Job], tiebreak: TieBreaker | None = None,
    resolver: Callable[[str | None], str | None] = workday.resolve_locations,
) -> list[tuple[Job, Classification]]:
    resolve_opaque_locations(conn, jobs, resolver)
    out = [(job, classify(job, cfg.criteria, cfg.location_tiers, tiebreak)) for job in jobs]
    db.upsert_tags_many(conn, [(job.uid, cls) for job, cls in out])
    return out


UNTAGGED_PER_SCAN = 500


def classify_untagged(
    cfg: AppConfig, conn: db.Conn, *, limit: int = UNTAGGED_PER_SCAN, now: datetime | None = None,
    tiebreak: TieBreaker | None = None,
) -> int:
    """Tag postings that have had no tags for over an hour (a dead scan's, or pushed via
    POST /ingest/posting). Same freshness gate as ingest: stale -> STALE_REASON, fresh -> classify. Returns how many were tagged."""
    now = now or datetime.now(timezone.utc)
    items: list[tuple[str, Classification]] = []
    for job in db.untagged_postings(conn, limit, now):
        if is_fresh(job, cfg.criteria.freshness_minutes, now=now):
            items.append((job.uid, classify(job, cfg.criteria, cfg.location_tiers, tiebreak)))
        else:
            items.append((job.uid, Classification(
                eligible=False, reject_reason=STALE_REASON, rules_version=RULES_VERSION)))
    db.upsert_tags_many(conn, items)
    return len(items)


def retag_recent(
    cfg: AppConfig, conn: db.Conn, *, now: datetime | None = None, tiebreak: TieBreaker | None = None,
) -> int:
    since = db.to_iso((now or datetime.now(timezone.utc)) - RETAG_MAX_AGE)
    jobs = [db.job_from_row(r) for r in db.rejected_rows(conn, LOCATION_REASON, RULES_VERSION, since)]
    db.upsert_tags_many(conn, [(j.uid, classify(j, cfg.criteria, cfg.location_tiers, tiebreak)) for j in jobs])
    return len(jobs)


# ---- stage 3: match -------------------------------------------------------


@dataclass
class Candidate:
    job: Job
    tags: Classification


def match_subscribers(
    cfg: AppConfig,
    conn: db.Conn,
    subs: list[db.Subscriber] | None = None,
) -> dict[int, list[Candidate]]:
    """Per active subscriber: eligible postings first seen at/after activation that match
    their countries/levels and are not already sent or in flight, newest first."""
    subs = db.list_active_subscribers(conn) if subs is None else subs
    result: dict[int, list[Candidate]] = {}
    for sub in subs:
        blocked = db.blocked_uids(conn, sub.id)
        cands: list[Candidate] = []
        for row in db.candidate_rows(conn, sub.activated_at or sub.created_at):
            if row["uid"] in blocked:
                continue
            tags = db.tags_from_row(row)
            if not matches(sub, tags):
                continue
            cands.append(Candidate(job=db.job_from_row(row), tags=tags))
        cands.sort(key=lambda c: sort_key(c.job.posted_at))
        result[sub.id] = cands
    return result


# ---- stage 4: deliver -----------------------------------------------------


@dataclass
class DeliverResult:
    sent: int = 0
    failed: int = 0
    dry_run: bool = False
    disabled: bool = False
    skipped_over_cap: int = 0
    notes: list[str] = field(default_factory=list)


def deliver(
    conn: db.Conn,
    sub: db.Subscriber,
    candidates: list[Candidate],
    *,
    key: str | None = None,
    notifier_factory: Callable[[str], DiscordNotifier] = lambda url: DiscordNotifier(url),
    dry_run: bool = False,
    cap: int = MAX_ALERTS_PER_SUBSCRIBER_PER_CYCLE,
    log: Callable[[str], None] = print,
) -> DeliverResult:
    """Send one subscriber's alerts (<= `cap` per cycle, 10 embeds per Discord message).

    The stored URL is decrypted, re-parsed and the request URL rebuilt from (id, token).
    dry_run prints alerts and reserves nothing. Discord 404/401 disables the subscriber
    at once; any other failure counts one failed cycle (5 in a row disables).
    A missing/wrong JOBHUNT_SECRET_KEY raises crypto.CryptoError (fail fast).
    """
    res = DeliverResult()
    if not candidates:
        return res
    batch = candidates[:cap]
    res.skipped_over_cap = max(0, len(candidates) - cap)

    if dry_run:
        res.dry_run = True
        log(f"[dry-run] subscriber {sub.id}: {len(batch)} alert(s) not sent")
        for c in batch:
            log(f"  - {c.job.company}: {c.job.title} | {c.job.location or '-'} | {c.job.url}")
        return res

    hook = webhooks.parse(crypto.decrypt_url(sub.webhook_enc, key))
    reserved = [c for c in batch if db.reserve_delivery(conn, sub.id, c.job.uid)]
    if not reserved:
        return res
    notifier = notifier_factory(hook.url)

    for i in range(0, len(reserved), MAX_EMBEDS_PER_MESSAGE):
        chunk = reserved[i : i + MAX_EMBEDS_PER_MESSAGE]
        embeds = [
            alert_embed(c.job, c.tags.countries, c.tags.level, c.tags.categories)
            for c in chunk
        ]
        done, refused, exc = _send_chunk(notifier, chunk, embeds)
        for c in refused:
            db.mark_rejected(conn, sub.id, c.job.uid)
            log(f"subscriber {sub.id}: Discord answered 400 to {c.job.uid}, not retried")
        if done:
            db.mark_sent(conn, sub.id, [c.job.uid for c in done])
            db.subscriber_ok(conn, sub.id)
            res.sent += len(done)
        if exc is not None:
            handled = {c.job.uid for c in done + refused}
            rest = [c.job.uid for c in reserved[i:] if c.job.uid not in handled]
            db.mark_failed(conn, sub.id, rest)
            res.failed += len(rest)
            msg = redact(str(exc))
            res.notes.append(msg)
            status = exc.status_code if isinstance(exc, DiscordHTTPError) else None
            if status in (401, 404):
                db.disable_subscriber(conn, sub.id, f"discord webhook returned {status} (deleted/invalid)")
                res.disabled = True
                log(f"subscriber {sub.id}: webhook {status} -> disabled")
            else:
                if status is not None and status < 500 and status != 429:
                    res.disabled = db.subscriber_failed(conn, sub.id)
                log(f"subscriber {sub.id}: delivery failed: {msg}")
                if res.disabled:
                    log(f"subscriber {sub.id}: too many failed cycles -> disabled")
            return res
    return res


def _send_chunk(
    notifier: DiscordNotifier, chunk: list[Candidate], embeds: list[dict]
) -> tuple[list[Candidate], list[Candidate], Exception | None]:
    """(sent, refused for good, the error that stopped the chunk)."""
    try:
        notifier.send_embeds(embeds)
        return chunk, [], None
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status_code", None) != 400:
            return [], [], exc
        whole = exc
    if len(chunk) == 1:
        return [], chunk, None
    done: list[Candidate] = []
    refused: list[Candidate] = []
    for c, embed in zip(chunk, embeds):
        try:
            notifier.send_embeds([embed])
            done.append(c)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status_code", None) != 400:
                return done, refused, exc
            refused.append(c)
    return (done, refused, None) if done else ([], [], whole)
