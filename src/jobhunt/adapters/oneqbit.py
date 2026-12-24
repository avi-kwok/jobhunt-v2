"""1QBit openings page (HTML). Config: ``host`` = ``1qbit.com``.

Parses the listing: the WordPress REST API and sitemap also hold old, unlisted jobs.
"""

from __future__ import annotations

import re
import time
from html import unescape
from urllib.parse import urljoin

import httpx

from ..models import CompanyConfig, Job
from .base import Adapter, BotChallenge, html_to_text, register, request_with_retry

LIST_PATH = "/careers/current-openings/"
CRAWL_DELAY = 10.0
MAX_DETAILS = 10
INTERN_RE = re.compile(r"\b(intern(ship)?s?|co[- ]?op|students?|campus|werkstudent|stage|stagiaires?|étudiante?s?)\b", re.I)
_LINK = re.compile(r'<a\b[^>]*?href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_META = re.compile(r"^\s*1QBit\s*\|([^|\n]*)\|([^\n]+)$", re.M)


@register
class OneQBitAdapter(Adapter):
    ats = "oneqbit"

    def _content(self, url: str) -> str:
        resp = request_with_retry(
            self.client, "GET", url, headers={"Accept": "text/html"}, backoff=CRAWL_DELAY
        )
        resp.raise_for_status()
        _, found, rest = resp.text.partition('<div class="entry-content">')
        content, ends, _ = rest.partition("</article>")
        if not found or not ends:
            raise ValueError(f"1qbit: no page content, or a cut-off page, at {url}")
        return content

    def fetch(self, company: CompanyConfig) -> list[Job]:
        if not company.host:
            raise ValueError(f"{company.name}: oneqbit adapter needs a host")
        listing = f"https://{company.host}{LIST_PATH}"
        content = self._content(listing)
        child = re.compile(re.escape(listing) + r"([^/?#]+)/?$")

        _, found, section = content.partition("subpage-intro-paragraph")
        if not found:
            raise ValueError(f"{company.name}: 1qbit openings section is missing")
        section = section.split('<div class="et_pb_section ')[0]
        hrefs = [href for href, _ in _LINK.findall(section)]
        if len(hrefs) != len(re.findall(r"<a\b", section)) or not all(
            child.match(urljoin(listing, unescape(href))) for href in hrefs
        ):
            raise ValueError(f"{company.name}: 1qbit openings section has a link that is not a readable posting")

        postings: dict[str, tuple[str, str]] = {}
        for href, inner in _LINK.findall(content):
            url = urljoin(listing, unescape(href))
            m = child.match(url)
            title = " ".join(unescape(re.sub(r"<[^>]+>", "", inner)).split())
            if m and title:
                postings.setdefault(m[1], (title, url))
        if hrefs and not postings:
            raise ValueError(f"{company.name}: 1qbit page lists no postings")

        jobs: list[Job] = []
        details = capped = 0
        for slug, (title, url) in postings.items():
            location = etype = description = None
            if INTERN_RE.search(title):
                # over the cap: left out, as an intern posting with no location would alert everyone
                if details >= MAX_DETAILS:
                    capped += 1
                    continue
                details += 1
                time.sleep(CRAWL_DELAY)
                try:
                    body = self._content(url)
                except httpx.HTTPStatusError as exc:
                    if isinstance(exc, BotChallenge) or exc.response.status_code not in (404, 410):
                        raise
                    continue
                description = html_to_text(body)
                meta = _META.search(html_to_text(body, max_chars=len(body)) or "")
                if meta:
                    etype, location = meta[1].strip(), meta[2].strip()
            jobs.append(
                Job(
                    source=self.ats,
                    company=company.name,
                    external_id=slug,
                    title=title,
                    location=location,
                    employment_type=etype,
                    url=url,
                    description=description,
                )
            )
        if capped:
            error = ValueError(f"{company.name}: {capped} 1qbit intern postings over the detail-page cap")
            error.partial = jobs
            raise error
        return jobs
