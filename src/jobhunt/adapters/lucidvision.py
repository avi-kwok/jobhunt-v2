"""LUCID Vision Labs careers page. Config: `host` = thinklucid.com.

The only location is the end of the title; other endings give None, as classify rejects unreadable ones."""

from __future__ import annotations

import re
from html.parser import HTMLParser

from ..models import CompanyConfig, Job
from .base import DESCRIPTION_MAX_CHARS, Adapter, register, request_with_retry

LOCATION_RE = re.compile(
    r"(?:\s[–—-]|,)\s+([^–—,\d-]+(?:, [A-Z]{2}| BC)|EMEA|APAC|Asia|Europe|India|Taiwan|Tokyo|Japan|China"
    r"|Germany|Korea[^–—]*|Australia[^–—]*)$"
)


class _ListParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[dict[str, str]] = []
        self._cur: dict[str, str] | None = None
        self._depth = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "div" and "vc_tta-panel" in classes:
            self._cur = {"id": a.get("id") or "", "title": "", "text": ""}
            self.items.append(self._cur)
            self._depth = 1
        elif self._cur is not None:
            if tag == "div":
                self._depth += 1
            elif tag == "span" and "vc_tta-title-text" in classes:
                self._in_title = True
            elif tag in ("p", "br", "li"):
                self._cur["text"] += "\n"

    def handle_endtag(self, tag: str) -> None:
        if tag == "span":
            self._in_title = False
        elif tag == "div" and self._cur is not None:
            self._depth -= 1
            if not self._depth:
                self._cur = None

    def handle_data(self, data: str) -> None:
        if self._cur is not None:
            self._cur["title" if self._in_title else "text"] += data


@register
class LucidVisionAdapter(Adapter):
    ats = "lucidvision"

    def fetch(self, company: CompanyConfig) -> list[Job]:
        if not company.host:
            raise ValueError(f"{company.name}: lucidvision adapter needs a host")
        base = f"https://{company.host}/careers/"
        resp = request_with_retry(self.client, "GET", base, headers={"Accept": "text/html"})
        resp.raise_for_status()
        if "Current Positions" not in resp.text or "</html>" not in resp.text:
            raise ValueError(f"{company.name}: lucidvision page is cut off or not the careers page")
        p = _ListParser()
        p.feed(resp.text)
        if not p.items:
            raise ValueError(f"{company.name}: lucidvision page has no job panels")

        jobs: dict[str, Job] = {}
        for it in p.items:
            key, title = it["id"], " ".join(it["title"].split())
            if not key or not title:
                raise ValueError(f"{company.name}: lucidvision job panel without id or title")
            if key in jobs:
                if jobs[key].title != title:
                    raise ValueError(f"{company.name}: lucidvision panel id {key} used by two jobs")
                continue
            location = LOCATION_RE.search(title)
            text = re.sub(r"\s*\n\s*", "\n", it["text"]).strip()
            jobs[key] = Job(
                source=self.ats,
                company=company.name,
                external_id=key,
                title=title,
                url=f"{base}#{key}",
                location=location.group(1) if location else None,
                description=text[:DESCRIPTION_MAX_CHARS] or None,
            )
        return list(jobs.values())
