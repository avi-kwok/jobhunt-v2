"""Greenhouse adapter — public board API, no auth."""

from __future__ import annotations

from datetime import datetime

import httpx

from ..models import CompanyConfig, Job
from .base import Adapter, BotChallenge, html_to_text, register, request_with_retry

BASE = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"


def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


@register
class GreenhouseAdapter(Adapter):
    ats = "greenhouse"

    def fetch(self, company: CompanyConfig) -> list[Job]:
        if not company.slug:
            raise ValueError(f"{company.name}: greenhouse adapter needs a slug")
        jobs: dict[str, Job] = {}
        error: Exception | None = None
        for slug in [company.slug, *(company.greenhouse_extra_slugs or [])]:
            try:
                resp = request_with_retry(self.client, "GET", BASE.format(slug=slug))
                resp.raise_for_status()
                listed = resp.json().get("jobs", [])
            except BotChallenge as exc:
                exc.partial = list(jobs.values())
                raise
            except (httpx.HTTPError, ValueError) as exc:
                error = error or exc
                continue
            for j in listed:
                job = Job(
                    source=self.ats,
                    company=company.name,
                    external_id=str(j.get("id")),
                    title=j.get("title", ""),
                    location=(j.get("location") or {}).get("name"),
                    url=j.get("absolute_url", ""),
                    description=html_to_text(j.get("content")),
                    posted_at=_parse_dt(j.get("updated_at")),
                )
                jobs.setdefault(job.external_id, job)
        if error:
            error.partial = list(jobs.values())
            raise error
        return list(jobs.values())
