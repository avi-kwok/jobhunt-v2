"""Shopify careers page. No config fields.

The embedded ``rmx-data`` JSON holds every role; the page's "Load more" only reveals them.
"""

from __future__ import annotations

import json
import re

from ..models import CompanyConfig, Job
from .base import Adapter, html_to_text, register, request_with_retry

URL = "https://www.shopify.com/careers"
DATA_RE = re.compile(r'<script type="application/json" id="rmx-data">(.*?)</script>', re.S)
TOTAL_RE = re.compile(r'<p role="status"[^>]*>(\d+) roles?</p>')
TITLE_COUNTRY_RE = re.compile(r"\s*(CAN|US)\s+(?!(?:and|or)\b)(?=\w)")
TITLE_COUNTRIES = {"CAN": "Canada", "US": "United States"}
REGIONS = {"Remote - Americas", "Remote - APAC", "Remote - EMEA"}


@register
class ShopifyAdapter(Adapter):
    ats = "shopify"

    def fetch(self, company: CompanyConfig) -> list[Job]:
        resp = request_with_retry(self.client, "GET", URL)
        resp.raise_for_status()
        data = DATA_RE.search(resp.text)
        total = TOTAL_RE.search(resp.text)
        if not data or not total:
            raise ValueError(f"{company.name}: shopify page has no role data or role count")
        try:
            lists = [
                c["props"]["roles"]
                for c in json.loads(data[1])["h"].values()
                if "roles" in c.get("props", {})
            ]
            (roles,) = lists
            if len(roles) != int(total[1]):
                raise ValueError(f"page says {total[1]} roles, data holds {len(roles)}")
            jobs: dict[str, Job] = {}
            for r in roles:
                if (not r["id"] or not r["title"] or not r["href"].startswith("/careers/")
                        or not isinstance(r["locations"], list)):
                    raise ValueError(f"malformed role: {r}")
                location = " | ".join(r["locations"]) or None
                country = TITLE_COUNTRY_RE.match(r["title"])
                if country and set(r["locations"]) <= REGIONS:
                    location = TITLE_COUNTRIES[country[1]]
                job = Job(
                    source=self.ats,
                    company=company.name,
                    external_id=r["id"],
                    title=r["title"],
                    location=location,
                    department=r.get("discipline"),
                    url=f"https://www.shopify.com{r['href']}",
                    description=html_to_text(r.get("description")),
                )
                kept = jobs.setdefault(job.external_id, job)
                if (kept.title, kept.url) != (job.title, job.url):
                    raise ValueError(f"two roles share the id {job.external_id}")
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ValueError(f"{company.name}: unexpected shopify payload ({exc})") from exc
        return list(jobs.values())
