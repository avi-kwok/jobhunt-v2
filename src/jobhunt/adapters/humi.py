"""Humi board page (HTML). Config: ``host``, e.g. ``prop.applytojobs.ca`` (not JazzHR's applytojob.com).

The category headers' posting counts must add up to the rows parsed.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from html import unescape
from urllib.parse import urljoin

from ..models import CompanyConfig, Job
from .base import Adapter, register, request_with_retry

EMPTY = "There are currently no job openings"
_ROW = re.compile(r'<article class="job-posting\b.*?</article>', re.S)
_LINK = re.compile(r'<a\b[^>]*?href="([^"]*/(\d+))"[^>]*>(.*?)</a>', re.S)
_META = re.compile(r'<div class="text-xs uppercase[^"]*">(.*?)</div>', re.S)
_BADGE = re.compile(r"<span\b[^>]*>(.*?)</span>", re.S)
_ANCHOR = re.compile(r"<a\b.*?</a>", re.S)
_COUNT = re.compile(r"<summary\b[^<>]*>\s*(\d{1,5})\s+Job Postings?\s*</summary>")


def _text(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _date(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%B %d, %Y").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


@register
class HumiAdapter(Adapter):
    ats = "humi"

    def fetch(self, company: CompanyConfig) -> list[Job]:
        if not company.host:
            raise ValueError(f"{company.name}: humi adapter needs a host")
        base = f"https://{company.host}/"
        resp = request_with_retry(self.client, "GET", base, headers={"Accept": "text/html"})
        resp.raise_for_status()
        page = resp.text
        if "</html>" not in page:
            raise ValueError(f"{company.name}: humi page is cut off")

        declared = sum(int(n) for n in _COUNT.findall(page))
        found = len(_ROW.findall(page))
        if found != declared:
            raise ValueError(f"{company.name}: humi page declares {declared} postings, parsed {found}")
        if not found and EMPTY not in page:
            raise ValueError(f"{company.name}: humi page has no postings and no empty-board message")

        jobs: dict[str, Job] = {}
        for i, chunk in enumerate(page.split('<h1 class="category-header')):
            department = _text(chunk.split(">", 1)[1].split("</h1>")[0]) if i else None
            for row in _ROW.findall(chunk):
                anchor = _ANCHOR.search(row)
                link = anchor and _LINK.match(anchor[0])
                meta = _META.search(row)
                if not link or not meta or not _text(link[3]):
                    raise ValueError(f"{company.name}: humi posting row has an unexpected layout")
                badges = [_text(b) for b in _BADGE.findall(meta[1])]
                parts = re.split(r"(?:^|\s)\.(?=\s|$)", _text(_BADGE.sub("", meta[1])))
                if len(parts) != 3:
                    raise ValueError(f"{company.name}: humi posting meta line has an unexpected layout")
                location, etype, date = (p.strip() for p in parts)
                location = " ".join([location, *(f"({b.title()})" for b in badges)]).strip()
                job = Job(
                    source=self.ats,
                    company=company.name,
                    external_id=link[2],
                    title=_text(link[3]),
                    location=location or None,
                    department=department,
                    employment_type=etype or None,
                    url=urljoin(base, unescape(link[1])),
                    posted_at=_date(date),
                )
                if jobs.setdefault(link[2], job).title != job.title:
                    raise ValueError(f"{company.name}: two humi postings share the id {link[2]}")
        return list(jobs.values())
