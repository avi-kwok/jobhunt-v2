"""Oracle Recruiting Cloud (HCM Candidate Experience) adapter — public REST, no auth.

Config mapping (existing CompanyConfig fields only):
  host -> the fa host that serves the careers page, e.g. "jpmc.fa.oraclecloud.com"
          (also the scheduler's per-host politeness key)
  site -> the Candidate Experience siteNumber, e.g. "CX_1001" (Dell uses "careers")

The finder searches keywords server-side (matches title AND description, so it is
fuzzy), sorted by posting date, newest first. We never page a whole board: for each
term in SEARCH_TERMS we page until a page holds only postings older than
MAX_POSTED_DAYS (or MAX_PAGES), then union by requisition Id.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..models import CompanyConfig, Job
from .base import Adapter, html_to_text, register, request_with_retry

API = "https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
JOB_URL = "https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{id}"

SEARCH_TERMS = ("intern", "co-op", "student")
PAGE_LIMIT = 200
MAX_PAGES = 10  # per term (=2000 results)
MAX_POSTED_DAYS = 14  # the freshness window, so nothing alertable is left unread


def _parse_date(value) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


@register
class OracleHcmAdapter(Adapter):
    ats = "oraclehcm"

    def fetch(self, company: CompanyConfig) -> list[Job]:
        if not company.host or not company.site:
            raise ValueError(f"{company.name}: oraclehcm adapter needs host and site")
        jobs: dict[str, Job] = {}
        for term in SEARCH_TERMS:
            for job in self._search(company, term):
                jobs.setdefault(job.external_id, job)
        return list(jobs.values())

    def _search(self, company: CompanyConfig, term: str) -> list[Job]:
        url = API.format(host=company.host)
        out: list[Job] = []
        cutoff = (datetime.now(timezone.utc) - timedelta(days=MAX_POSTED_DAYS)).date()
        for page in range(MAX_PAGES):
            finder = (
                f'findReqs;siteNumber={company.site},keyword="{term}",'
                f"limit={PAGE_LIMIT},offset={page * PAGE_LIMIT},sortBy=POSTING_DATES_DESC"
            )
            resp = request_with_retry(
                self.client, "GET", url,
                params={"onlyData": "true", "finder": finder,
                        "expand": "requisitionList.secondaryLocations"},
            )
            resp.raise_for_status()
            items = resp.json().get("items")
            if not isinstance(items, list) or items and not isinstance(items[0].get("requisitionList"), list):
                raise ValueError(f"{company.name}: oraclehcm payload has no items or requisitionList")
            reqs = items[0]["requisitionList"] if items else []
            if not reqs:
                break
            found = [self._to_job(r, company) for r in reqs]
            out.extend(found)
            if len(reqs) < PAGE_LIMIT or all(j.posted_at and j.posted_at.date() < cutoff for j in found):
                break
        return out

    @staticmethod
    def _to_job(r: dict, company: CompanyConfig) -> Job:
        if not r.get("Id") or not r.get("Title"):
            raise ValueError(f"{company.name}: oraclehcm requisition has no Id or Title")
        rid = str(r["Id"])
        desc = " ".join(
            x for x in (r.get("ShortDescriptionStr"), r.get("ExternalResponsibilitiesStr")) if x
        )
        places = [r.get("PrimaryLocation"),
                  *(s.get("Name") for s in r.get("secondaryLocations") or [])]
        return Job(
            source="oraclehcm",
            company=company.name,
            external_id=rid,
            title=r["Title"],
            location=" | ".join(dict.fromkeys(filter(None, places))) or None,
            department=r.get("JobFamily"),
            employment_type=r.get("JobSchedule") or r.get("ContractType"),
            url=JOB_URL.format(host=company.host, site=company.site, id=rid),
            description=html_to_text(desc),
            posted_at=_parse_date(r.get("PostedDate")),
        )
