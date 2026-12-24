"""Rippling ATS adapter — public board API, no auth.

Config mapping: `slug` = board slug in ats.rippling.com/<slug>/jobs (e.g. "freshbooks",
"d-wave-quantum", "dialogue-en"). API requests go to api.rippling.com rather than
ats.rippling.com because Cloudflare challenges requests to the latter; public posting URLs
stay on ats.rippling.com.

The list endpoint returns the whole board as one array, with no search or paging, and one
row per (job, location); rows are merged by job id. Descriptions/dates only
exist on the per-job detail call, so we fetch it just for intern-like titles, capped.
"""

from __future__ import annotations

import re
from datetime import datetime

import httpx

from ..models import CompanyConfig, Job
from .base import Adapter, html_to_text, register, request_with_retry

BASE = "https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs"
MAX_DETAILS = 15
INTERN_RE = re.compile(r"\bintern(ship)?s?\b|co-?op|student|new[ -]grad", re.I)


def _dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


@register
class RipplingAdapter(Adapter):
    ats = "rippling"

    def fetch(self, company: CompanyConfig) -> list[Job]:
        if not company.slug:
            raise ValueError(f"{company.name}: rippling adapter needs a slug")
        url = BASE.format(slug=company.slug)
        resp = request_with_retry(self.client, "GET", url)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            raise ValueError(f"{company.name}: unexpected rippling payload (not a list)")
        rows: dict[str, dict] = {}
        locs: dict[str, list[str]] = {}
        for it in data:
            jid = str(it.get("uuid"))
            rows.setdefault(jid, it)
            name = (it.get("workLocation") or {}).get("label")
            if name and name not in locs.setdefault(jid, []):
                locs[jid].append(name)

        jobs: list[Job] = []
        details = 0
        for jid, it in rows.items():
            title = it.get("name", "")
            description = posted = etype = None
            if INTERN_RE.search(title) and details < MAX_DETAILS:
                details += 1
                try:
                    r = request_with_retry(self.client, "GET", f"{url}/{jid}")
                    r.raise_for_status()
                    d = r.json()
                    desc = d.get("description") or {}
                    description = html_to_text(
                        "\n".join(str(desc.get(k) or "") for k in ("role", "company"))
                    )
                    posted = _dt(d.get("createdOn"))
                    etype = (d.get("employmentType") or {}).get("id")
                except (httpx.HTTPError, ValueError):
                    pass
            jobs.append(
                Job(
                    source=self.ats,
                    company=company.name,
                    external_id=jid,
                    title=title,
                    location=" | ".join(sorted(locs.get(jid, []))) or None,
                    department=(it.get("department") or {}).get("label"),
                    employment_type=etype,
                    url=it.get("url") or f"https://ats.rippling.com/{company.slug}/jobs/{jid}",
                    description=description,
                    posted_at=posted,
                )
            )
        return jobs
