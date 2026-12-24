"""Teamtailor ``/jobs.rss`` feed. Config: ``host``, with any regional part (``vention.na.teamtailor.com``).

The server's page limit is unknown, so ``offset`` advances by rows returned until an empty page.
"""

from __future__ import annotations

import re
import time
import unicodedata
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

from ..models import CompanyConfig, Job
from .base import Adapter, html_to_text, register, request_with_retry

PER_PAGE = 200
MAX_PAGES = 20
PAGE_DELAY = 1.0
_NS = {"tt": "https://teamtailor.com/locations"}
_ID_RE = re.compile(r"/jobs/(\d+)")


def _location(item: ElementTree.Element) -> str | None:
    places: dict[str, str] = {}
    for loc in item.findall("tt:locations/tt:location", _NS):
        city = loc.findtext("tt:city", "", _NS).strip() or loc.findtext("tt:name", "", _NS).strip()
        country = loc.findtext("tt:country", "", _NS).strip()
        place = ", ".join(x for x in (city, country) if x)
        if place:
            key = "".join(c for c in unicodedata.normalize("NFKD", place)
                          if not unicodedata.combining(c)).casefold()
            places.setdefault(key, place)
    text = " | ".join(places.values())
    if item.findtext("remoteStatus") == "fully":
        return f"{text} (Remote)" if text else "Remote"
    return text or None


@register
class TeamtailorAdapter(Adapter):
    ats = "teamtailor"

    def fetch(self, company: CompanyConfig) -> list[Job]:
        if not company.host:
            raise ValueError(f"{company.name}: teamtailor adapter needs host")
        jobs: dict[str, Job] = {}
        offset = 0
        tagged = False
        first: str | None = None
        for page in range(MAX_PAGES):
            if page:
                time.sleep(PAGE_DELAY)
            items = self._items(company, offset)
            if not items:
                if jobs and not tagged:
                    raise ValueError(f"{company.name}: teamtailor feed has no tt: elements (namespace changed?)")
                return list(jobs.values())
            offset += len(items)
            tagged = tagged or any(e.tag.startswith(f"{{{_NS['tt']}}}") for item in items for e in item)
            link = items[0].findtext("link")
            # not "nothing new": a job published mid-scan shifts a seen one onto the next page
            if page and link == first:
                raise ValueError(f"{company.name}: teamtailor feed repeats a page (offset ignored?)")
            first = first or link
            for item in items:
                job = self._job(company, item)
                kept = jobs.setdefault(job.external_id, job)
                if (kept.title, kept.url) != (job.title, job.url):
                    raise ValueError(f"{company.name}: two teamtailor jobs share the id {job.external_id}")
        raise ValueError(f"{company.name}: teamtailor feed exceeds {MAX_PAGES} pages")

    def _items(self, company: CompanyConfig, offset: int) -> list[ElementTree.Element]:
        resp = request_with_retry(
            self.client, "GET", f"https://{company.host}/jobs.rss",
            params={"offset": offset, "per_page": PER_PAGE},
        )
        resp.raise_for_status()
        try:
            root = ElementTree.fromstring(resp.content)
        except ElementTree.ParseError as exc:
            raise ValueError(f"{company.name}: jobs.rss is not XML (challenge/redesign?)") from exc
        channel = root.find("channel")
        if root.tag != "rss" or channel is None:
            raise ValueError(f"{company.name}: jobs.rss is not an RSS feed")
        return channel.findall("item")

    def _job(self, company: CompanyConfig, item: ElementTree.Element) -> Job:
        title = item.findtext("title", "").strip()
        url = item.findtext("link", "").strip()
        m = _ID_RE.search(url)
        if not title or not m:
            raise ValueError(f"{company.name}: teamtailor item has no title or job link")
        published = item.findtext("pubDate")
        return Job(
            source=self.ats,
            company=company.name,
            external_id=m.group(1),
            title=title,
            location=_location(item),
            department=item.findtext("tt:department", "", _NS).strip() or None,
            url=url,
            description=html_to_text(item.findtext("description")),
            posted_at=parsedate_to_datetime(published) if published else None,
        )
