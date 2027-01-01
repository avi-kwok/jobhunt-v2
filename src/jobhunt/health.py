"""Scan history (logs/scan_history.jsonl) and the health checks computed from it.

Pure functions over plain dicts: cli.py does the I/O, the admin pings and the cooldowns.
"""

from __future__ import annotations

import json
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

HISTORY_RETENTION = timedelta(days=90)  # lines older than this are dropped when the file is rewritten
TOP_HOSTS = 5  # hosts kept per history line, by request count
LLM_ALERT_SCANS = 6  # scans with LLM calls in a row, none decided, before the alert
DARK_WINDOW = timedelta(hours=24)  # an ATS that scanned nothing for this long is dark
DARK_MIN_SCANS = 12  # history lines needed in that window (half-hourly scans: ~48, an hourly --ats scan: ~24)
VOLUME_FACTOR = 1.5  # this scan's requests vs the median before it
VOLUME_MIN_MEDIAN = 100  # below this median requests per scan, volume is not watched
VOLUME_WINDOW = timedelta(days=7)  # history the median is taken over
VOLUME_MIN_SCANS = 48  # prior scans with the ATS scanned, needed for a trustworthy median
COVERAGE_MIN = 0.9  # heartbeat is not plainly healthy below this share of configured companies
DROP_SHARE = 0.3
DROP_MIN_MEDIAN = 10
DROP_CURRENT = timedelta(hours=30)
DROP_DAYS, DROP_MIN_DAYS = 7, 3
DROP_EXEMPT = frozenset({"SimplifyJobs"})
FAR_FUTURE = timedelta(days=1)  # a halt `since` further ahead than this is a manual pause


def _ts(entry: dict) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(entry.get("ts", "")))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def build_entry(report, *, configured: dict[str, int], halted: int, llm: dict,
                new_postings: int, eligible: int, alerts_sent: int, alerts_failed: int,
                now: datetime, origin: str = "unknown") -> dict:
    """One scan_history line from a ScanReport (its companies carry `ats`)."""
    host_ats = {c["host"]: c.get("ats") or "" for c in report.companies}
    ats: dict[str, dict] = {
        a: dict(configured=n, scanned=0, errored=0, jobs=0, requests=0, **{
            "429": 0, "403": 0, "5xx": 0, "retries": 0})
        for a, n in configured.items()
    }
    for c in report.companies:
        row = ats.setdefault(c.get("ats") or "", dict(
            configured=0, scanned=0, errored=0, jobs=0, requests=0,
            **{"429": 0, "403": 0, "5xx": 0, "retries": 0}))
        row["scanned"] += 1
        row["errored"] += bool(c.get("error"))
        row["jobs"] += c.get("jobs", 0)
    for host, st in report.hosts.items():
        # Workday's alternate domain (the 520-530 fallback) is still the workday ATS
        row = ats.get(host_ats.get(host) or ("workday" if host.endswith(".myworkdaysite.com") else ""))
        if row is not None:
            for f in ("requests", "429", "403", "5xx", "retries"):
                row[f] += int(st.get(f, 0))
    top = sorted(report.hosts.items(), key=lambda kv: kv[1].get("requests", 0), reverse=True)
    entry = {
        "ts": now.isoformat(),
        "origin": origin,
        "total_seconds": round(report.total_seconds, 2),
        "companies_scanned": report.scanned,
        "companies_errored": report.errored,
        "new_postings": new_postings,
        "eligible": eligible,
        "alerts_sent": alerts_sent,
        "alerts_failed": alerts_failed,
        "halted": halted,
        "llm": llm,
        "ats": ats,
        "top_hosts": [
            {"host": h, "requests": st.get("requests", 0),
             "companies": sum(1 for c in report.companies if c["host"] == h),
             "jobs": sum(c.get("jobs", 0) for c in report.companies if c["host"] == h)}
            for h, st in top[:TOP_HOSTS]
        ],
    }
    if report.failures:
        entry["failures"] = report.failures
    if report.challenge_stopped:
        entry["challenge_stopped"] = list(report.challenge_stopped)
    return entry


def read_history(path: Path) -> list[dict]:
    """History lines oldest first; a missing file or a corrupt line is skipped."""
    out: list[dict] = []
    try:
        for line in path.read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                out.append(e)
    except OSError:
        pass
    return out


def append_history(path: Path, entry: dict, now: datetime, retention: timedelta = HISTORY_RETENTION) -> None:
    """Append one line; when the oldest line is past `retention` (default HISTORY_RETENTION)
    rewrite without the expired ones. Raises OSError (the caller warns and carries on)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    old = read_history(path)
    first = _ts(old[0]) if old else None
    if first is not None and now - first > retention:
        keep = [e for e in old if (t := _ts(e)) is None or now - t <= retention]
        path.write_text("".join(json.dumps(e) + "\n" for e in keep + [entry]))
        return
    with path.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def _since(history: list[dict], now: datetime, window: timedelta) -> list[dict]:
    return [e for e in history if (t := _ts(e)) is not None and now - t <= window]


def llm_failing(history: list[dict]) -> str | None:
    """The last error text (or a placeholder) when the latest LLM_ALERT_SCANS scans that made
    LLM calls all decided none; else None."""
    recent = [e for e in history if (e.get("llm") or {}).get("calls", 0) > 0][-LLM_ALERT_SCANS:]
    if len(recent) < LLM_ALERT_SCANS or any((e["llm"].get("decided") or 0) for e in recent):
        return None
    return next((e["llm"]["last_error"] for e in reversed(recent) if e["llm"].get("last_error")),
                "no error recorded")


def alerts(history: list[dict], now: datetime) -> list[tuple[str, str, str]]:
    """(alert id, title, detail) for each health condition that holds after the latest scan."""
    if not history:
        return []
    cur = history[-1]
    out: list[tuple[str, str, str]] = []
    err = llm_failing(history)
    if err is not None:
        out.append(("llm", "LLM review failing",
                    f"None of the last {LLM_ALERT_SCANS} scans that called the LLM got a verdict "
                    f"applied. Last error: {err}"))
    day = _since(history, now, DARK_WINDOW)
    week = _since(history[:-1], now, VOLUME_WINDOW)
    for ats, row in sorted((cur.get("ats") or {}).items()):
        n = row.get("configured", 0)
        if n > 0 and len(day) >= DARK_MIN_SCANS and all(
            ((e.get("ats") or {}).get(ats) or {}).get("scanned", 0) == 0 for e in day
        ):
            out.append((f"dark:{ats}", f"{ats} not scanned",
                        f"{ats}: none of {n} companies scanned for 24 h (halted or paused)"))
        prior = [((e.get("ats") or {}).get(ats) or {}).get("requests", 0) for e in week
                 if ((e.get("ats") or {}).get(ats) or {}).get("scanned", 0) > 0]
        if len(prior) >= VOLUME_MIN_SCANS:
            # Workday's daily full reads cluster in a few scans, far above its median: compare with the peak.
            label, base = ("peak", max(prior)) if ats == "workday" else ("median", statistics.median(prior))
            if base >= VOLUME_MIN_MEDIAN and row.get("requests", 0) > VOLUME_FACTOR * base:
                out.append((f"volume:{ats}", f"{ats} request volume up",
                            f"{ats}: {row['requests']} requests this scan, 7-day {label} {base:g}"))
    return out


def job_drops(outcomes: list[dict], now: datetime) -> dict[str, tuple[int, float]]:
    # best read of each period: short Workday reads are only compared through full ones
    best: dict[str, dict[int, int]] = {}
    for e in outcomes:
        if (t := _ts(e)) is None:
            continue
        age = now - t
        day = 0 if age <= DROP_CURRENT else 1 + (age - DROP_CURRENT) // timedelta(days=1)
        if day > DROP_DAYS:
            continue
        for name, (state, jobs) in (e.get("c") or {}).items():
            if state == "ok" and name not in DROP_EXEMPT:
                days = best.setdefault(name, {})
                days[day] = max(jobs, days.get(day, 0))
    out = {}
    for name, days in best.items():
        current = days.pop(0, None)
        if current is None or len(days) < DROP_MIN_DAYS:
            continue
        usual = statistics.median(days.values())
        if usual >= DROP_MIN_MEDIAN and current < DROP_SHARE * usual:
            out[name] = (current, usual)
    return out


def coverage(history: list[dict]) -> tuple[int, int] | None:
    """(scanned, configured) companies in the last scan, or None without history."""
    if not history:
        return None
    last = history[-1]
    rows = [r or {} for r in (last.get("ats") or {}).values()]
    # count the same set twice: sources with nothing configured (the simplify fallback) are in neither
    return (sum(r.get("scanned", 0) for r in rows if r.get("configured", 0) > 0),
            sum(r.get("configured", 0) for r in rows))


def llm_24h(history: list[dict], now: datetime) -> str:
    """'<decided> decided / <fell back> fell back' over the last 24 h, plus the last error."""
    lines = [e.get("llm") or {} for e in _since(history, now, timedelta(hours=24))]
    text = (f"{sum(l.get('decided') or 0 for l in lines)} decided / "
            f"{sum(l.get('fell_back') or 0 for l in lines)} fell back")
    err = next((l["last_error"] for l in reversed(lines) if l.get("last_error")), None)
    return f"{text} (last error: {err})" if err else text


def manual_pauses(halted: dict, now: datetime) -> tuple[int, str]:
    """(count, age text) of halted-file entries with a `manual` key; the age of the oldest in
    days, or 'open-ended' when its `since` lies in the future."""
    since = [t for i in halted.values() if isinstance(i, dict) and "manual" in i
             and (t := _ts({"ts": i.get("since")})) is not None]
    n = sum(1 for i in halted.values() if isinstance(i, dict) and "manual" in i)
    if not since:
        return n, "age unknown" if n else ""
    oldest = min(since)
    return n, "open-ended" if oldest - now > FAR_FUTURE else f"{max(0, (now - oldest).days)} d"
