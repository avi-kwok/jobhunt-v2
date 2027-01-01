
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlsplit

from . import db
from .adapters.simplify import SIMPLIFY_NAME_ALIASES, _norm
from .classify import classify
from .models import AppConfig, Job

MAX_AGE = timedelta(days=14)
MIN_AGE = timedelta(hours=6)
_TRACKING_PARAM = re.compile(r"(?i)^(utm_.*|ref|source|src)$")


def listings(rows: list[dict], cfg: AppConfig, now: datetime) -> list[Job]:
    names = {_norm(c.name): c.covered_by or c.name for c in cfg.companies if c.ats != "simplify"}
    for theirs, ours in SIMPLIFY_NAME_ALIASES.items():
        if _norm(ours) in names:
            names.setdefault(_norm(theirs), names[_norm(ours)])
    out = []
    for row in rows:
        company = names.get(_norm(row.get("company_name") or ""))
        ts = row.get("date_posted")
        if company is None or not row.get("active") or row.get("is_visible") is False:
            continue
        if not isinstance(ts, (int, float)):
            continue
        posted = datetime.fromtimestamp(ts, timezone.utc)
        degrees = row.get("degrees")
        if not MIN_AGE <= now - posted <= MAX_AGE or (isinstance(degrees, list) and degrees and not any(
            re.match(r"\s*(?:bachelor|associate)", str(d), re.IGNORECASE) for d in degrees
        )):
            continue
        job = Job(source="simplify", company=company, external_id=str(row.get("id")), title=row.get("title") or "",
                  location="; ".join(row.get("locations") or []) or None, url=row.get("url") or "", posted_at=posted)
        if classify(job, cfg.criteria, cfg.location_tiers).eligible:
            out.append(job)
    return out


def _url_key(url: str) -> tuple[str, str, tuple]:
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/").removesuffix("/apply")
    query = tuple(sorted(p for p in parse_qsl(parts.query) if not _TRACKING_PARAM.match(p[0])))
    return (parts.netloc.lower().removeprefix("www."), path, query)


def _id_in(external_id: str, url: str) -> bool:
    if len(external_id) < 4 or "/" in external_id or re.fullmatch(r"20\d\d", external_id):
        return False
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(external_id)}(?![A-Za-z0-9])", url, re.IGNORECASE))


def missing(conn: db.Conn, jobs: list[Job]) -> list[Job]:
    if not jobs:
        return []
    stored: dict[str, list[tuple[str, str]]] = {}
    for uid, company, url in db.stored_urls(conn, sorted({j.company for j in jobs})):
        stored.setdefault(company, []).append((uid.split(":", 2)[2], url))
    urls = {company: {_url_key(u) for _, u in rows} for company, rows in stored.items()}
    return [
        j for j in jobs
        if not any(i == j.external_id or _id_in(i, j.url) for i, _ in stored.get(j.company, []))
        and _url_key(j.url) not in urls.get(j.company, set())
    ]
