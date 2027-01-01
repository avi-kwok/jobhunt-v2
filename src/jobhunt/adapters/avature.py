"""Avature adapter — server-rendered career-site search pages (no API, no auth).

Config (``CompanyConfig``):
  * ``host`` (required) — site host, also the scheduler's politeness key
    (``jobs.ea.com``, ``careers.lululemon.com``, ``bloomberg.avature.net``,
    ``synopsys.avature.net``, ``careers.twosigma.com``).
  * ``site`` (optional) — path of the job-list page, default ``careers/SearchJobs``.
    Some portals name it differently (Two Sigma: ``careers/OpenRoles``).
  * ``avature_filter`` (optional) — comma-separated server-side lists, each ``<facet>=<value>``
    or several joined by ``&`` (Synopsys: ``2784=7189,2784=7192``, Hire Type = Intern, Subsidiary
    Intern). Each list is paged by offset to the reported total, beside the term searches (a filter
    misses mis-tagged interns), with no title stop rule, and the
    lists are merged by posting id. A filter with no cards is normal; all filters together with no
    cards, cards that parse into no job, a reported total above the ``FILTER_MAX_PAGES`` cap, or
    reaching the cap all raise (a changed facet id returns "No jobs found", an ignored filter lists
    the whole board).

Each term is fetched as ``https://{host}/{site}?search=<term>&jobOffset=N`` (Siemens pages by
``folderOffset``, so both are sent). Page size is
chosen by the portal (6-20), so the offset advances by the number of cards received.
Results are relevance ordered (title hits first) and the search is fuzzy/substring
(``intern`` also hits "International" and description text), so paging stops at the first
page with no intern-like title; ``MAX_PAGES`` is a hard cap. The RSS feed is not used: it
ignores the search term. Cards carry no description (Lululemon shows a snippet, kept).
A page with neither job cards nor the search form (``listFilterMode``) raises ValueError.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from html import unescape

from ..models import CompanyConfig, Job
from .base import Adapter, html_to_text, register, request_with_retry

TERMS = ("intern", "co-op", "student", "new grad")
INTERN_RE = re.compile(r"\bintern(?:s|ship|ships)?\b|\bco-?ops?\b|\bstudent|new[ -]?grad", re.I)
DEFAULT_SITE = "careers/SearchJobs"
MAX_PAGES = 6
# per filter; the intern board is 35 postings (6 pages), so 12 pages (~72) leaves 2x headroom
FILTER_MAX_PAGES = 12
DELAY = 1.0

_LINK_RE = re.compile(r'<a\b[^<>]{0,2000}?\bhref="([^"<>]{0,2000})"[^<>]{0,2000}>([^<]*(?:<(?!/?a\b)[^<]*)*)</a>')
_DETAIL_RE = re.compile(r"[^?#]*/JobDetail/[^?#]+")
_SPAN_RE = re.compile(r"<span\b([^<>]{0,2000})>([^<]*(?:<(?!/?span\b)[^<]*)*)</span>")
_TOTAL_RE = re.compile(r"\bof\s+(\d+)\s+results")
_ZERO_RE = re.compile(r'aria-label="0\s+results"')
_POSTED_RE = re.compile(r"Posted\s+(\d{1,2}-[A-Za-z]{3}-\d{4})")


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^<>]+>", " ", fragment))).strip()


def _cards(html: str) -> list[str]:
    return [part.partition("</article>")[0] for part in html.split("<article")[1:] if "</article>" in part]


@register
class AvatureAdapter(Adapter):
    ats = "avature"

    def __init__(self, client=None):
        super().__init__(client)
        self._last = 0.0

    def _get(self, url: str, params: dict):
        wait = DELAY - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        try:
            resp = request_with_retry(self.client, "GET", url, params=params)
        finally:
            self._last = time.monotonic()
        resp.raise_for_status()
        return resp.text

    def fetch(self, company: CompanyConfig) -> list[Job]:
        if not company.host:
            raise ValueError(f"{company.name}: avature adapter needs a host")
        url = f"https://{company.host}/{(company.site or DEFAULT_SITE).strip('/')}"
        self._last = 0.0
        seen: dict[str, Job] = {}
        error: ValueError | None = None
        if company.avature_filter:
            try:
                seen = self._fetch_filtered(url, company)
            except ValueError as exc:
                error = exc
        for term in TERMS:
            offset = 0
            for _ in range(MAX_PAGES):
                html = self._get(url, {"search": term, "jobOffset": offset, "folderOffset": offset})
                cards = _cards(html)
                jobs = [j for j in (self._job(c, company, company.host) for c in cards) if j]
                if not jobs and "listFilterMode" not in html:
                    raise ValueError(f"{company.host}: unexpected Avature page (no job cards or search form)")
                for j in jobs:
                    seen.setdefault(j.external_id, j)
                if not jobs or not any(INTERN_RE.search(j.title) for j in jobs):
                    break
                offset += len(jobs)
        if error:
            error.partial = list(seen.values())
            raise error
        return list(seen.values())

    def _fetch_filtered(self, url: str, company: CompanyConfig) -> dict[str, Job]:
        seen: dict[str, Job] = {}
        got = 0
        for pair in company.avature_filter.split(","):
            params = dict(kv.split("=") for kv in pair.strip().split("&"))
            offset = total = 0
            for page in range(FILTER_MAX_PAGES):
                html = self._get(url, {**params, "listFilterMode": 1, "jobOffset": offset, "folderOffset": offset})
                # an empty filter answers 200 with one link-less "No jobs found" article, a "0 results"
                # legend and no "of N results"; a real link-less card sits on a page that reports N > 0
                cards = [] if _ZERO_RE.search(html) else [
                    c for c in _cards(html) if "article--result" in c.partition(">")[0]]  # not sidebar boxes
                if not cards:
                    break
                got += len(cards)
                if not any("/JobDetail/" in c for c in cards):  # past the end: one link-less placeholder
                    break
                for j in (self._job(c, company, company.host) for c in cards):
                    if j:
                        seen.setdefault(j.external_id, j)
                m = _TOTAL_RE.search(html)
                total = int(m.group(1)) if m else total
                if page == 0 and total > FILTER_MAX_PAGES * len(cards):
                    raise ValueError(f"{company.host}: avature filter {pair} reports {total} postings, "
                                     f"over the {FILTER_MAX_PAGES}-page cap (filter ignored?)")
                offset += len(cards)
                if total and offset >= total:
                    break
            else:
                raise ValueError(f"{company.host}: avature filter {pair} hit the {FILTER_MAX_PAGES}-page cap")
        if not got:
            raise ValueError(f"{company.host}: avature filter {company.avature_filter} returned no cards")
        if not seen:
            raise ValueError(f"{company.host}: unexpected Avature page (cards without job links)")
        return seen

    def _job(self, card: str, company: CompanyConfig, host: str) -> Job | None:
        link = next(((d[0], m[2]) for m in _LINK_RE.finditer(card) if (d := _DETAIL_RE.match(m[1]))), None)
        if not link:
            return None
        href, anchor = link
        title = _text(anchor)
        ext = href.partition("/JobDetail/")[2].rstrip("/").split("/")[-1]
        if not title or not ext:
            return None
        head = re.split(r'<div class="article__(?:content|footer)', card, maxsplit=1)[0]
        by_class: dict[str, str] = {}
        plain: list[str] = []
        for attrs, inner in _SPAN_RE.findall(head):
            txt = _text(inner)
            if not txt or "separator" in attrs:
                continue
            c = re.search(r"list-item-(\w+)", attrs)
            if c:
                by_class[c.group(1)] = txt
            else:
                plain.append(txt)
        parts = ", ".join(by_class[k] for k in ("jobCity", "jobState", "jobCountry") if k in by_class)
        location = by_class.get("location") or parts or (plain.pop(0) if plain else None)
        department = by_class.get("department") or (plain.pop(0) if plain else None)
        etype = by_class.get("workerType") or by_class.get("hireType") or (plain.pop(0) if plain else None)
        posted = None
        pm = _POSTED_RE.search(by_class.get("posted", ""))
        if pm:
            try:
                posted = datetime.strptime(pm.group(1), "%d-%b-%Y").replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        content, closed, _ = card.partition('<div class="article__content">')[2].partition("</div>")
        return Job(
            source=self.ats,
            company=company.name,
            external_id=ext,
            title=title,
            location=location,
            department=department,
            employment_type=etype,
            url=unescape(href),
            description=html_to_text(content[:20_000]) if closed else None,
            posted_at=posted,
        )
