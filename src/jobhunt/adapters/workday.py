"""Workday adapter — public CXS search API, POST + offset pagination.

Large Workday boards (banks, big tech) carry *thousands* of postings. A blind
``searchText=""`` fetch is capped by ``MAX_PAGES`` and, on boards past that cap,
silently drops everything below the cap — including internships that happen to
sort low in Workday's default order. That is exactly how a live TD "Software
Engineer Intern/Co-op" posting was once never seen. So we never page a whole
board; we narrow server-side first, two ways:

1. **Internship facet (preferred).** The first request (empty facets) also
   returns the board's ``facets`` list. We scan its values — recursing into
   nested facet groups, skipping location-type facets ("Main Campus",
   "University Ave") — for intern-like descriptors (``INTERN_FACET_RE``: intern,
   internship, co-op, student, campus, university; deliberately *not* new-grad /
   graduate / apprentice). For each facet parameter with a hit we run ONE search
   with ``appliedFacets={param: [ids]}`` and empty ``searchText``, then union.
   Values within a facet OR together; separate facet params would AND, which is
   why each param gets its own search. This returns every intern posting on the
   board — SWE and PM roles alike — in one or two short queries.

2. **Whole board (boards of up to 1000 postings without an intern facet).** The discovery request also
   returns ``total`` and the first 20 postings. When there is no intern facet, the
   company keeps the default query plan (no ``workday_search_terms``, ``workday_facets``
   not false), ``total`` is at most ``SMALL_BOARD_MAX`` and every posting on that page
   carries ``postedOn``, we list the whole board (discovery page plus the following
   pages) instead of running 11 phrase searches. Postings older than
   ``WHOLE_BOARD_MAX_POSTED_DAYS`` get a date-only ``posted_at`` so they are stored as
   stale and never alert. A scheduled scan reads each such site in full once every
   ``FULL_READ_EVERY``; in between it stops after the first page past page one on which every
   posting is at least ``EARLY_STOP_MIN_DAYS`` old.

3. **Phrase searches (fallback).** If neither applies, or the company sets
   ``workday_facets: false`` in companies.resolved.yaml (escape hatch for boards
   whose facet is incomplete), we run the ``SEARCH_TERMS`` role × internship
   phrase searches and union them. ``searchText`` uses AND semantics over
   title+description, so ``"software intern"`` returns only postings mentioning
   both — a few hundred at most, under the page cap. Because the title-prefilter
   downstream requires a role term AND an internship term, these queries form a
   superset of anything that could pass the filter.

Every search also stops at the first page that repeats postings already seen: when a
search has exactly 20 results Workday ignores ``offset`` and serves the same page again.

Requests are paced (``REQUEST_GAP``, one search at a time). A Cloudflare bot challenge
(``BotChallenge``) is never retried: it propagates out of ``fetch`` at once, with no cooldown,
no sequential re-run and no myworkdaysite.com fallback. The postings fetched before it are
kept on the exception (``partial``) so the scan can still use them.

Companies with ``workday_extra_sites`` repeat all of the above for each extra site on
the same tenant/wd (job URLs built from that site) and union the results by uid.

Either way results are deduped by uid, a persistent 429 triggers a cooldown and
a sequential retry, and ``MAX_PAGES`` caps every individual search.
"""

from __future__ import annotations

import json
import random
import re
import sys
import time
from datetime import datetime, time as dtime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import httpx

from ..models import CompanyConfig, Job
from . import base
from .base import BotChallenge, Adapter, html_to_text, make_client, register, request_with_retry
from .simplify import _atomic_write

JOBS_URL = "https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
JOB_BASE = "https://{tenant}.{wd}.myworkdayjobs.com/{site}"
# Workday's alternate career-site domain. Same tenants and cxs API; used when a
# myworkdayjobs.com pod answers a Cloudflare origin error (520-530), which has taken
# whole pods (wd1, wd5) offline for every client while myworkdaysite.com kept serving.
ALT_JOBS_URL = "https://{wd}.myworkdaysite.com/wday/cxs/{tenant}/{site}/jobs"
ALT_JOB_BASE = "https://{wd}.myworkdaysite.com/recruiting/{tenant}/{site}"
_ORIGIN_DOWN = range(520, 531)
# Wall-clock cap on one site's myworkdaysite.com fallback. During the wd1/wd5 outage that
# domain answered in 16-22 s per request (sometimes 504 CALYPSO_TIMEOUT), so one big board
# ran 10-14 minutes; the cap fails it fast instead of stalling the scan's fetch workers.
ALT_BUDGET_SECONDS = 240.0
# A public job URL (JOB_BASE + externalPath) -> its JSON detail endpoint.
_JOB_URL_RE = re.compile(
    r"^https://(?P<tenant>[A-Za-z0-9-]+)\.(?P<wd>wd\d+)\.myworkdayjobs\.com"
    r"/(?P<site>[^/?#]+)(?P<path>/job/[^?#]+)$"
)
_ALT_JOB_URL_RE = re.compile(
    r"^https://(?P<wd>wd\d+)\.myworkdaysite\.com/recruiting/(?P<tenant>[A-Za-z0-9-]+)"
    r"/(?P<site>[^/?#]+)(?P<path>/job/[^?#]+)$"
)

PAGE_LIMIT = 20
MAX_PAGES = 50  # per-search safety valve (=1000 postings) so a search can't loop forever

# Fallback role × internship phrase searches (used when a board has no intern
# facet, or `workday_facets: false`). AND semantics keep each result set small and
# under the page cap while together covering the role terms real internship titles
# use. "data" was dropped: its role-word isn't a strong role_term for the
# downstream title-prefilter, so it mostly pulled non-eligible postings.
# "technology" catches bank "Technology Analyst" co-op/intern roles without
# pulling whole boards the way a bare "intern" would. The product/program terms
# cover PM-adjacent internships (product manager/owner/marketing, TPM).
SEARCH_TERMS = (
    "software intern",
    "software co-op",
    "engineer intern",
    "engineer co-op",
    "developer intern",
    "developer co-op",
    "technology intern",
    "technology co-op",
    "product intern",
    "product co-op",
    "program intern",
)

# Facet *values* whose descriptor marks an internship/co-op/student posting, e.g.
# "Intern (Fixed Term)", "Intern/Co-op", "Student/Coop (Fixed Term)", "Campus",
# "University", "Students and Rotational Programs". Word boundaries keep
# "Internal Audit" out. New-grad/graduate/apprentice are intentionally excluded.
INTERN_FACET_RE = re.compile(
    r"\b(?:interns?|internships?|co-?ops?|students?|campus|universit(?:y|ies))\b",
    re.IGNORECASE,
)
# Facets (by parameter or descriptor) that describe *where* a job is — their
# values are addresses/cities that can contain "Campus"/"University", so skip them.
_LOCATION_FACET_RE = re.compile(
    r"locat|countr|city|cities|state|region|province|distance|remote|site|address",
    re.IGNORECASE,
)

SEARCH_CONCURRENCY = 1  # per-board searches run one at a time: Workday's bot protection flags bursts from one IP
# Jittered pause before every Workday request, in seconds; doubled while the scan has seen a
# bot challenge on Workday (base.STATS.in_caution).
REQUEST_GAP = (0.5, 1.0)
# A board without an intern facet is listed whole when it has at most this many postings.
# Measured on live boards: the 11 phrase searches each return nearly the whole board on large boards without an intern facet (109 requests for a 495-job board), so one whole listing (total/20 requests) is cheaper; MAX_PAGES x PAGE_LIMIT can list 1000.
SMALL_BOARD_MAX = 1000
# Whole-board postings older than this are marked stale (see posted_days / _to_job).
# It must exceed the longest expected scan outage, or postings published during an outage would be stored as stale on first sight.
WHOLE_BOARD_MAX_POSTED_DAYS = 14
# Boards list newest first apart from pinned jobs on page one and about a day of disorder.
EARLY_STOP_MIN_DAYS = 4
FULL_READ_EVERY = timedelta(hours=24)
FULL_READS_FILE = "workday_full_reads.json"  # {"tenant/site": ISO time of the last completed full read}

_RATE_LIMIT_COOLDOWN = 5.0
_NON_JSON_RETRIES = 1  # extra attempts when a 200 response body is not JSON
_NON_JSON_RETRY_DELAY = 2.0
_HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}

# One search = (searchText, appliedFacets).
Query = tuple[str, dict[str, list[str]]]

_POSTED_RE = re.compile(r"^posted\s+(?:(today)|(yesterday)|(\d+)(\+)?\s+days?\s+ago)$", re.IGNORECASE)


def posted_days(text: str | None) -> int | None:
    """Age in days from a Workday ``postedOn`` text, or None when it is not one of the known forms.

    "Posted Today" -> 0, "Posted Yesterday" -> 1, "Posted N Days Ago" -> N, "Posted 30+ Days
    Ago" -> 31 (the real age is unknown but over 30).
    """
    m = _POSTED_RE.match((text or "").strip())
    if not m:
        return None
    if m[1]:
        return 0
    if m[2]:
        return 1
    return int(m[3]) + (1 if m[4] else 0)


def _pace() -> None:
    """Sleep a jittered REQUEST_GAP (doubled while Workday is in caution) before a request."""
    gap = random.uniform(*REQUEST_GAP)
    time.sleep(gap * 2 if base.STATS.in_caution("workday") else gap)


def find_intern_facets(facets: list[dict] | None) -> dict[str, list[str]]:
    """Map facetParameter -> [value ids] for every intern-like facet value.

    Walks nested facet groups (a value that itself carries ``facetParameter`` and
    ``values``), skipping location-type facets. Returns {} if nothing matches.
    """
    found: dict[str, list[str]] = {}

    def walk(group: list) -> None:
        for facet in group or []:
            if not isinstance(facet, dict):
                continue
            param = facet.get("facetParameter") or ""
            label = f"{param} {facet.get('descriptor') or ''}"
            if _LOCATION_FACET_RE.search(label):
                continue
            for value in facet.get("values") or []:
                if not isinstance(value, dict):
                    continue
                if "facetParameter" in value:  # nested facet group
                    walk([value])
                    continue
                vid = value.get("id")
                if param and vid and INTERN_FACET_RE.search(value.get("descriptor") or ""):
                    ids = found.setdefault(param, [])
                    if vid not in ids:
                        ids.append(vid)

    walk(facets or [])
    return found


def _external_id(external_path: str, bullets: list) -> str:
    """The stable posting id: the first bullet that is the requisition id.

    externalPath ends with "_<req id>" (optionally "-<digits>"); on a few boards
    (Intel, Moderna, Motorola Solutions, Thomson Reuters, Corpay) bulletFields[0] is a
    location and the req id is a later bullet. No match -> bulletFields[0], else the path.
    """
    for b in map(str, bullets):
        if b and re.search(r"_" + re.escape(b) + r"(-\d+)?$", external_path):
            return b
    return str(bullets[0]) if bullets else external_path


def _whole_board(payload: dict) -> bool:
    """True when a discovery payload describes a small board we can list whole.

    ``total`` is an int in 1..SMALL_BOARD_MAX and every posting on the page carries a
    non-empty ``postedOn`` (so the stale guard can read each one's age).
    """
    total = payload.get("total")
    postings = payload.get("jobPostings") or []
    return (
        isinstance(total, int) and not isinstance(total, bool) and 0 < total <= SMALL_BOARD_MAX
        and bool(postings)
        and all(isinstance(p, dict) and str(p.get("postedOn") or "").strip() for p in postings)
    )


class FallbackBudgetExceeded(httpx.TimeoutException):
    """The myworkdaysite.com fallback for one site ran past ALT_BUDGET_SECONDS."""


@register
class WorkdayAdapter(Adapter):
    ats = "workday"
    _budget_end: float | None = None  # monotonic deadline while a fallback site is fetched

    def fetch(self, company: CompanyConfig) -> list[Job]:
        missing = [f for f in ("tenant", "wd", "site") if not getattr(company, f)]
        if missing:
            raise ValueError(
                f"{company.name}: workday adapter needs {', '.join(missing)}"
            )

        sites = [company.site]
        for extra in company.workday_extra_sites or []:
            if extra and extra not in sites:
                sites.append(extra)

        try:
            jobs = self._fetch_sites(company, sites, workers=SEARCH_CONCURRENCY)
        except httpx.HTTPStatusError as exc:
            if isinstance(exc, BotChallenge) or exc.response is None or exc.response.status_code != 429:
                raise  # a bot challenge is not a rate limit: any further request only adds to the block
            # request_with_retry exhausted its 429 retries: the board is rate-limiting.
            # Cool off, then retry the whole board sequentially (gentler burst).
            time.sleep(_RATE_LIMIT_COOLDOWN)
            print(
                f"[workday] {company.name}: rate-limited, retrying sequentially",
                file=sys.stderr,
            )
            jobs = self._fetch_sites(company, sites, workers=1)
        self._record_full_reads()
        return jobs

    def _full_reads(self) -> dict:
        try:
            data = json.loads((self.state_dir / FULL_READS_FILE).read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _full_read_due(self, key: str) -> bool:
        if self.state_dir is None:
            return True
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(self._full_reads()[key])
        except (KeyError, TypeError, ValueError):
            return True
        return not timedelta(0) <= age <= FULL_READ_EVERY

    def _record_full_reads(self) -> None:
        if self.state_dir is None or not self._read_in_full:
            return
        stamps = dict.fromkeys(self._read_in_full, datetime.now(timezone.utc).isoformat())
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write(self.state_dir / FULL_READS_FILE, json.dumps({**self._full_reads(), **stamps}).encode())
        except OSError as exc:
            print(f"[workday] could not save {FULL_READS_FILE}: {exc}", file=sys.stderr)

    def _fetch_sites(self, company: CompanyConfig, sites: list[str], workers: int) -> list[Job]:
        """Fetch the primary site plus each extra site of the tenant; union deduped by uid.

        A failing extra site is logged and skipped so it never costs the primary site's
        jobs; the error is raised only when every site failed. A 429 always propagates so
        fetch() can retry all sites sequentially. A bot challenge propagates at once, carrying
        the jobs of the sites fetched so far in ``partial``.
        """
        seen: set[str] = set()
        jobs: list[Job] = []
        errors: list[Exception] = []
        primary_error: Exception | None = None
        self._read_in_full: list[str] = []
        for i, site in enumerate(sites):
            try:
                site_jobs = self._fetch_site(company, site, workers)
            except BotChallenge as exc:
                exc.partial = [*jobs, *exc.partial]
                raise  # never try the other sites of a tenant that is challenging us
            except (httpx.HTTPError, ValueError) as exc:
                if i == 0:
                    primary_error = exc
                resp = getattr(exc, "response", None)
                if resp is not None and resp.status_code == 429:
                    raise  # rate limit: fetch() cools off and retries every site sequentially
                errors.append(exc)
                if len(sites) > 1:
                    print(
                        f"[workday] {company.name}: site {site} failed ({type(exc).__name__})",
                        file=sys.stderr,
                    )
                continue
            for job in site_jobs:
                if job.uid not in seen:
                    seen.add(job.uid)
                    jobs.append(job)
        if primary_error is not None:
            # The primary site is the main student board: never hide its failure behind
            # extra sites that still work, so the scan reports the company as errored.
            raise primary_error
        return jobs

    def _fetch_site(self, company: CompanyConfig, site: str, workers: int) -> list[Job]:
        """One site on myworkdayjobs.com, falling back to myworkdaysite.com on 520-530 or a non-JSON body."""
        fmt = dict(tenant=company.tenant, wd=company.wd, site=site)
        try:
            return self._fetch_board(JOBS_URL.format(**fmt), JOB_BASE.format(**fmt), company, workers)
        except BotChallenge:
            raise  # no myworkdaysite.com fallback for a bot challenge
        except httpx.HTTPStatusError as exc:
            if exc.response is None or exc.response.status_code not in _ORIGIN_DOWN:
                raise
            reason = str(exc.response.status_code)
        except json.JSONDecodeError:  # empty/HTML/truncated 200 body, still bad after _post_json's retry
            reason = "a non-JSON body"
        print(
            f"[workday] {company.name}: {company.tenant}.{company.wd}.myworkdayjobs.com returned "
            f"{reason}, using {company.wd}.myworkdaysite.com",
            file=sys.stderr,
        )
        self._budget_end = time.monotonic() + ALT_BUDGET_SECONDS
        try:
            return self._fetch_board(
                ALT_JOBS_URL.format(**fmt), ALT_JOB_BASE.format(**fmt), company, workers
            )
        except json.JSONDecodeError as exc:  # message is position-only, never the body
            raise ValueError(
                f"{company.wd}.myworkdaysite.com fallback returned a non-JSON body ({exc})"
            ) from None
        finally:
            self._budget_end = None

    def plan_queries(self, url: str, company: CompanyConfig) -> tuple[list[Query], dict | None]:
        """Decide which searches to run for this board: (queries, whole-board discovery payload).

        Facet path: one discovery request (empty facets) to read the facet list,
        then one empty-searchText search per intern-like facet parameter. Without an
        intern facet, a small board (see ``_whole_board``) is listed whole: the second
        value is then the discovery payload (its first page is reused) and the queries
        are the one empty search to page. Otherwise it falls back to the SEARCH_TERMS
        phrase searches, also when the company opts out with ``workday_facets: false``.
        ``workday_search_terms`` replaces SEARCH_TERMS for that board, and
        ``workday_applied_facets`` is ANDed into every request (e.g. a CA/US
        locationCountry filter for a huge global board).
        """
        base = dict(company.workday_applied_facets or {})
        if company.workday_facets is not False:
            payload = self._discover(url, base)
            applied = find_intern_facets(payload.get("facets") or [])
            if applied:
                return [("", {**base, param: ids}) for param, ids in applied.items()], None
            if not company.workday_search_terms and _whole_board(payload):
                return [("", base)], payload
        terms = company.workday_search_terms or SEARCH_TERMS
        return [(term, dict(base)) for term in terms], None

    def _post_json(self, url: str, body: dict) -> dict:
        """POST and parse JSON, retrying once when Workday answers 200 with a non-JSON body.

        Workday boards occasionally return an empty or HTML body (a brief throttle or
        maintenance page) that parses as "Expecting value: line 1 column 1". That is
        transient, so one short retry recovers it instead of losing the company for a scan.
        """
        for attempt in range(1 + _NON_JSON_RETRIES):
            if self._budget_end is not None and time.monotonic() > self._budget_end:
                raise FallbackBudgetExceeded(
                    f"myworkdaysite.com fallback exceeded {ALT_BUDGET_SECONDS:.0f}s"
                )
            _pace()
            resp = request_with_retry(self.client, "POST", url, json=body, headers=_HEADERS)
            resp.raise_for_status()
            try:
                return resp.json()
            except ValueError:  # json.JSONDecodeError
                if attempt == _NON_JSON_RETRIES:
                    raise
                time.sleep(_NON_JSON_RETRY_DELAY)
        raise AssertionError("unreachable")

    def _discover(self, url: str, applied: dict[str, list[str]] | None = None) -> dict:
        """The unfiltered first page: ``facets``, ``total`` and the first 20 ``jobPostings``."""
        body = {"appliedFacets": applied or {}, "limit": PAGE_LIMIT, "offset": 0, "searchText": ""}
        return self._post_json(url, body)

    def _fetch_board(
        self, url: str, job_base: str, company: CompanyConfig, workers: int
    ) -> list[Job]:
        queries, whole = self.plan_queries(url, company)
        if whole is not None:
            (_, facets), = queries
            key = f"{company.tenant}/{job_base.rsplit('/', 1)[1]}"  # both domains end with the site
            full = self._full_read_due(key)
            jobs = self._search(url, job_base, company, "", facets, first=whole, stop_old=not full)
            if full:
                self._read_in_full.append(key)
            return jobs
        return self._run_queries(url, job_base, company, queries, workers=workers)

    def _run_queries(
        self,
        url: str,
        job_base: str,
        company: CompanyConfig,
        queries: list[Query],
        workers: int,
    ) -> list[Job]:
        """Run each search and union results, deduped by uid.

        Results are unioned in the original ``queries`` order regardless of thread
        finish order, so output ordering is deterministic. ``workers=1`` runs the
        searches sequentially; higher values run up to ``workers`` at once.
        """
        if workers <= 1 or len(queries) <= 1:
            per_query = []
            for text, facets in queries:
                try:
                    per_query.append(self._search(url, job_base, company, text, facets))
                except BotChallenge as exc:
                    exc.partial = [*(j for q in per_query for j in q), *exc.partial]
                    raise
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(self._search, url, job_base, company, text, facets)
                    for text, facets in queries
                ]
                # .result() re-raises worker exceptions (e.g. the 429) here.
                per_query = [f.result() for f in futures]

        seen_uids: set[str] = set()
        jobs: list[Job] = []
        for query_jobs in per_query:
            for job in query_jobs:
                if job.uid not in seen_uids:
                    seen_uids.add(job.uid)
                    jobs.append(job)
        return jobs

    def _search(
        self,
        url: str,
        job_base: str,
        company: CompanyConfig,
        term: str,
        facets: dict[str, list[str]] | None = None,
        first: dict | None = None,
        stop_old: bool = False,
    ) -> list[Job]:
        """Paginate one search (searchText and/or appliedFacets) to exhaustion.

        Multi-word queries return an unreliable ``total`` (often 0), so we page
        until a short/empty page rather than trusting the count. A page that adds no
        externalPath we have not seen also ends the search: with exactly 20 results
        Workday ignores ``offset`` and returns the same page forever.

        ``first`` is a whole-board discovery payload: its page is offset 0 (no request), its
        ``total`` ends the search, and postings get the stale guard (see ``_to_job``).
        ``stop_old`` ends it after the first page past page one with no posting newer than
        ``EARLY_STOP_MIN_DAYS`` (an unknown age counts as new).
        """
        jobs: list[Job] = []
        seen: set[str] = set()
        offset = 0
        total = first.get("total") if first is not None else None
        for _ in range(MAX_PAGES):
            if first is not None and offset == 0:
                payload = first
            else:
                body = {
                    "appliedFacets": facets or {},
                    "limit": PAGE_LIMIT,
                    "offset": offset,
                    "searchText": term,
                }
                try:
                    payload = self._post_json(url, body)
                except BotChallenge as exc:
                    exc.partial = [*jobs, *exc.partial]
                    raise

            postings = payload.get("jobPostings", [])
            if not postings:
                break
            new = [p for p in postings if not p.get("externalPath") or p["externalPath"] not in seen]
            if not new:  # repeated page
                break
            seen.update(p["externalPath"] for p in new if p.get("externalPath"))

            for p in new:
                jobs.append(self._to_job(p, job_base, company, whole_board=first is not None))

            if stop_old and offset and all(
                (posted_days(p.get("postedOn")) or 0) >= EARLY_STOP_MIN_DAYS for p in postings
            ):
                break
            offset += PAGE_LIMIT
            if len(postings) < PAGE_LIMIT:  # last (short) page — stop
                break
            if total is not None and len(jobs) >= total:
                break

        return jobs

    @staticmethod
    def _to_job(p: dict, job_base: str, company: CompanyConfig, whole_board: bool = False) -> Job:
        external_path = p.get("externalPath", "")
        full_url = job_base + external_path if external_path else job_base
        bullets = p.get("bulletFields") or []
        external_id = _external_id(external_path, bullets)
        description = " | ".join(str(b) for b in bullets) or None
        posted_at = None  # the list endpoint only gives a relative string…
        days = posted_days(p.get("postedOn")) if whole_board else None
        if days is not None and days > WHOLE_BOARD_MAX_POSTED_DAYS:
            # A board's first whole listing surfaces old postings the term searches never
            # fetched: a date-only posted_at lets the freshness gate store them as stale.
            today = datetime.now(timezone.utc).date()
            posted_at = datetime.combine(today - timedelta(days=days), dtime.min, timezone.utc)
        return Job(
            source="workday",
            company=company.name,
            external_id=external_id,
            title=p.get("title", ""),
            location=p.get("locationsText"),
            url=full_url,
            description=description,
            posted_at=posted_at,
            posted_note=p.get("postedOn"),  # …so keep it for display ("Posted Today")
        )


def site_of(job_url: str | None) -> str | None:
    """The career site a Workday job URL belongs to (either domain), or None."""
    u = (job_url or "").strip()
    m = _ALT_JOB_URL_RE.match(u) or _JOB_URL_RE.match(u)
    return m["site"] if m else None


def detail_url(job_url: str | None) -> str | None:
    """The cxs JSON detail endpoint for a Workday job URL, or None if it isn't one."""
    u = (job_url or "").strip()
    alt = _ALT_JOB_URL_RE.match(u)
    if alt:
        return f"https://{alt['wd']}.myworkdaysite.com/wday/cxs/{alt['tenant']}/{alt['site']}{alt['path']}"
    m = _JOB_URL_RE.match(u)
    if not m:
        return None
    return (
        f"https://{m['tenant']}.{m['wd']}.myworkdayjobs.com"
        f"/wday/cxs/{m['tenant']}/{m['site']}{m['path']}"
    )


def resolve_locations(job_url: str | None, client: httpx.Client | None = None) -> str | None:
    """Every location of a Workday posting ("Israel, Yokneam; US, CA, Santa Clara").

    The list endpoint collapses multi-location postings to "2 Locations"; the detail
    endpoint has the primary `location` plus `additionalLocations`. Returns None on any
    failure (not a Workday URL, HTTP error, odd payload) so the caller keeps the original.
    """
    url = detail_url(job_url)
    if url is None:
        return None
    own = client is None
    client = client or make_client()
    try:
        _pace()
        resp = request_with_retry(client, "GET", url, headers=_HEADERS)
        resp.raise_for_status()
        info = resp.json().get("jobPostingInfo") or {}
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    finally:
        if own:
            client.close()
    locs = [info.get("location"), *(info.get("additionalLocations") or [])]
    locs = [str(x).strip() for x in locs if isinstance(x, str) and x.strip()]
    return "; ".join(dict.fromkeys(locs)) or None


def fetch_description(job_url: str | None, client: httpx.Client | None = None) -> str | None:
    """Plain-text job description from the detail endpoint (the list API has none).

    Used only for generic-tech titles before the LLM review. None on any failure.
    """
    url = detail_url(job_url)
    if url is None:
        return None
    own = client is None
    client = client or make_client()
    try:
        _pace()
        resp = request_with_retry(client, "GET", url, headers=_HEADERS)
        resp.raise_for_status()
        info = resp.json().get("jobPostingInfo") or {}
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    finally:
        if own:
            client.close()
    return html_to_text(info.get("jobDescription")) if isinstance(info, dict) else None
