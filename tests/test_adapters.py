"""Adapter parsing against mocked ATS responses (no network)."""

import json
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import respx

from jobhunt.adapters.base import BotChallenge, html_to_text
from jobhunt.adapters.greenhouse import GreenhouseAdapter
from jobhunt.adapters.lever import LeverAdapter
from jobhunt.adapters.ashby import AshbyAdapter
from jobhunt.adapters.workday import SEARCH_TERMS, WorkdayAdapter, _external_id
from jobhunt.adapters.amazon import BASE_QUERIES, AmazonAdapter
from jobhunt.config import load_config
from jobhunt.models import CompanyConfig, Job


def test_html_to_text_strips_and_truncates():
    out = html_to_text("<p>Hello <b>world</b></p><ul><li>a</li><li>b</li></ul>")
    assert "Hello world" in out
    assert "<" not in out
    long = html_to_text("<p>" + "x" * 5000 + "</p>", max_chars=100)
    assert len(long) <= 101  # 100 + ellipsis


@respx.mock
def test_greenhouse_parses():
    respx.get("https://boards-api.greenhouse.io/v1/boards/stripe/jobs?content=true").mock(
        return_value=httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 42,
                        "title": "Software Engineer Intern",
                        "updated_at": "2026-06-01T00:00:00Z",
                        "absolute_url": "https://stripe.com/jobs/42",
                        "location": {"name": "Vancouver, BC"},
                        "content": "<p>Build things</p>",
                    }
                ]
            },
        )
    )
    jobs = GreenhouseAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Stripe", ats="greenhouse", slug="stripe")
    )
    assert len(jobs) == 1
    j = jobs[0]
    assert j.external_id == "42"
    assert j.location == "Vancouver, BC"
    assert j.uid == "greenhouse:Stripe:42"
    assert "Build things" in j.description


@respx.mock
def test_lever_parses():
    respx.get("https://api.lever.co/v0/postings/brex?mode=json").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": "abc",
                    "text": "Backend Engineering Intern",
                    "hostedUrl": "https://jobs.lever.co/brex/abc",
                    "categories": {"location": "Toronto", "team": "Infra", "commitment": "Intern"},
                    "descriptionPlain": "Do backend work",
                    "createdAt": 1717200000000,
                }
            ],
        )
    )
    jobs = LeverAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Brex", ats="lever", slug="brex")
    )
    assert jobs[0].department == "Infra"
    assert jobs[0].employment_type == "Intern"
    assert jobs[0].posted_at is not None


@respx.mock
def test_ashby_parses():
    respx.get(
        "https://api.ashbyhq.com/posting-api/job-board/ramp?includeCompensation=true"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": "x1",
                        "title": "SWE Intern",
                        "location": "Remote",
                        "jobUrl": "https://jobs.ashbyhq.com/ramp/x1",
                        "department": "Eng",
                        "employmentType": "Intern",
                        "publishedAt": "2026-05-01T00:00:00Z",
                        "descriptionPlain": "Ship code",
                    }
                ]
            },
        )
    )
    jobs = AshbyAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Ramp", ats="ashby", slug="ramp")
    )
    assert jobs[0].location == "Remote" and jobs[0].department == "Eng"
    assert jobs[0].url.endswith("/ramp/x1")


@pytest.mark.parametrize("path,bullets,want", [
    ("/job/Los-Angeles-California/Software-Engineer--Audio--Level-4_R0047695-1", ["R0047695"], "R0047695"),
    ("/job/X/Eng_R_107216", ["R_107216"], "R_107216"),
    ("/job/X/Eng_JR_055882", ["JR_055882"], "JR_055882"),
    ("/job/X/Eng_R26_1126", ["R26_1126"], "R26_1126"),
    ("/job/Tokyo---Japan/Senior-Manufacturing-Associate-II--Moderna-Enzymatics_R20333",
     ["Tokyo - Japan", "Drug Manufacturing", "R20333"], "R20333"),
    ("/job/Florida-Remote-Work/Senior-Solutions-Architect---US-Remote_R69288-1",
     ["Florida Remote Work", "R69288"], "R69288"),
    ("/job/India-Bengaluru-Karnataka/Security-Engineer_JREQ202805",
     ["Bangalore", "Karnataka", "JREQ202805"], "JREQ202805"),
    ("/job/X/Eng_R0047689", ["H127RI"], "H127RI"),
    ("/job/London/Eng_R1", ["London", "R1"], "R1"),
    ("/job/X/Eng_R1", [], "/job/X/Eng_R1"),
])
def test_workday_external_id(path, bullets, want):
    assert _external_id(path, bullets) == want


def test_workday_same_location_bullet_distinct_requisitions_stay_distinct():
    mk = lambda r: WorkdayAdapter._to_job(
        {"title": "T", "externalPath": f"/job/Tokyo/T_{r}", "bulletFields": ["Tokyo", r]},
        "https://a.wd5.myworkdayjobs.com/c", CompanyConfig(name="A", ats="workday"))
    a, b = mk("R1"), mk("R2")
    assert a.external_id == "R1" and b.external_id == "R2" and a.uid != b.uid


@respx.mock
def test_workday_paginates():
    url = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/careers/jobs"

    # total=25: a full page of 20, then a partial page of 5 -> pagination triggers.
    def responder(request):
        import json

        offset = json.loads(request.content)["offset"]
        count = 20 if offset == 0 else 5
        postings = [
            {
                "title": "SWE Intern",
                "externalPath": f"/job/SWE-Intern_R{offset + i}",
                "locationsText": "Seattle",
                "bulletFields": [f"R{offset + i}"],
            }
            for i in range(count)
        ]
        return httpx.Response(200, json={"total": 25, "jobPostings": postings})

    respx.post(url).mock(side_effect=responder)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers")
    )
    assert len(jobs) == 25
    assert jobs[0].url == "https://acme.wd5.myworkdayjobs.com/careers/job/SWE-Intern_R0"


@respx.mock
def test_workday_searches_internship_terms_and_unions():
    """Adapter must query each internship term and dedupe overlapping results.

    Each searchText returns the SAME posting (a huge board would return it under
    several terms); the union must yield it exactly once. Also asserts pagination
    stops on a short page even though `total` is an unreliable 0 (as real Workday
    multi-word queries return), which the old `offset >= total` logic couldn't do.
    """
    url = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/careers/jobs"
    queries = []

    def responder(request):
        import json

        body = json.loads(request.content)
        queries.append(body["searchText"])
        # One posting, total=0 (unreliable) -> must still stop after the short page.
        postings = [
            {
                "title": "Software Engineer Intern",
                "externalPath": "/job/SWE-Intern_R1",
                "locationsText": "Seattle",
                "bulletFields": ["R1"],
            }
        ]
        return httpx.Response(200, json={"total": 0, "jobPostings": postings})

    respx.post(url).mock(side_effect=responder)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers")
    )
    # Same posting under every term -> deduped to one.
    assert len(jobs) == 1
    assert jobs[0].external_id == "R1"
    # No facets in the discovery response -> fallback: one empty-search discovery
    # request, then every configured internship term issued as a query. Under
    # concurrency their arrival order is nondeterministic, so compare as sets.
    assert queries[0] == ""
    assert sorted(queries[1:]) == sorted(SEARCH_TERMS)


@respx.mock
def test_amazon_unions_internship_queries():
    """Amazon adapter narrows with internship base_query terms and unions them.

    No category filter is sent: amazon.jobs ignores a plain ``category=`` and
    files many SWE/PM intern postings under unrelated categories, so filtering
    by category would drop eligible roles (SWE *and* PM/TPM interns).
    """
    seen_queries = []
    seen_params = []

    def responder(request):
        seen_params.append(list(request.url.params.keys()))
        seen_queries.append(dict(request.url.params).get("base_query"))
        return httpx.Response(
            200,
            json={
                "hits": 1,
                "jobs": [
                    {
                        "id_icims": "999",
                        "title": "Software Dev Engineer Intern",
                        "location": "Seattle",
                        "job_path": "/en/jobs/999/x",
                    }
                ],
            },
        )

    respx.get("https://www.amazon.jobs/en/search.json").mock(side_effect=responder)
    jobs = AmazonAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Amazon", ats="amazon")
    )
    assert len(jobs) == 1  # same posting across queries -> deduped
    assert seen_queries == list(BASE_QUERIES)
    assert not any(k.startswith("category") for keys in seen_params for k in keys)


@respx.mock
def test_amazon_returns_pm_interns_from_any_category():
    """PM/TPM and SWE interns come back whatever category Amazon files them under."""
    postings = [
        {"id_icims": "1", "title": "Program Manager Intern – Summer 2027",
         "job_category": "Project/Program/Product Management--Non-Tech", "job_path": "/1"},
        {"id_icims": "2", "title": "Product Manager Technical (PMT) Intern",
         "job_category": "Project/Program/Product Management--Technical", "job_path": "/2"},
        {"id_icims": "3", "title": "Software Development Engineer Intern - Summer 2027 (CAN)",
         "job_category": "Administrative Support", "job_path": "/3"},
    ]

    def responder(request):
        if dict(request.url.params).get("base_query") == "intern":
            return httpx.Response(200, json={"hits": 3, "jobs": postings})
        return httpx.Response(200, json={"hits": 0, "jobs": []})

    respx.get("https://www.amazon.jobs/en/search.json").mock(side_effect=responder)
    jobs = AmazonAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Amazon", ats="amazon")
    )
    assert [j.external_id for j in jobs] == ["1", "2", "3"]


def test_workday_falls_back_to_sequential_on_429(monkeypatch):
    """A persistent 429 on the concurrent attempt triggers a sequential retry.

    request_with_retry raises HTTPStatusError(429) after exhausting retries; the
    adapter must cool off (no real sleep here) and re-run every term sequentially,
    returning the jobs the sequential pass finds.
    """
    from jobhunt.adapters import workday as workday_mod

    monkeypatch.setattr(workday_mod.time, "sleep", lambda *a, **k: None)

    company = CompanyConfig(
        name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers",
        workday_facets=False,  # phrase-search path: no discovery request
    )
    job = Job(
        source="workday",
        company="Acme",
        external_id="R1",
        title="Software Engineer Intern",
        url="https://acme.wd5.myworkdayjobs.com/careers/job/SWE-Intern_R1",
    )

    calls = {"n": 0}

    def flaky_search(self, url, job_base, company, term, facets=None):
        calls["n"] += 1
        # Fail the very first (concurrent) search with a persistent-429 error,
        # exactly as request_with_retry surfaces it; sequential retry succeeds.
        if calls["n"] == 1:
            raise httpx.HTTPStatusError(
                "429", request=httpx.Request("POST", url),
                response=httpx.Response(429),
            )
        return [job]

    monkeypatch.setattr(WorkdayAdapter, "_search", flaky_search)

    jobs = WorkdayAdapter(client=httpx.Client()).fetch(company)
    assert [j.external_id for j in jobs] == ["R1"]  # deduped across all terms


def test_missing_slug_raises():
    with pytest.raises(ValueError):
        GreenhouseAdapter(client=httpx.Client()).fetch(CompanyConfig(name="X", ats="greenhouse"))


# ---- Workday internship-facet path -----------------------------------------

_WD_URL = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/careers/jobs"

# Shaped like real CXS facets: flat facets, a nested location group whose values
# contain "Campus"/"University" (must be ignored), and "Internal Audit" (must not
# match "intern").
_FACETS = [
    {
        "facetParameter": "workerSubType",
        "descriptor": "Job Type",
        "values": [
            {"descriptor": "Regular", "id": "reg", "count": 900},
            {"descriptor": "Intern (Fixed Term)", "id": "intern-ft", "count": 20},
            {"descriptor": "Student/Coop (Fixed Term)", "id": "coop-ft", "count": 5},
            {"descriptor": "New College Graduate", "id": "ncg", "count": 9},
        ],
    },
    {
        "facetParameter": "jobFamily",
        "descriptor": "Job Family",
        "values": [
            {"descriptor": "Internal Audit", "id": "audit", "count": 50},
            {"descriptor": "Software Engineering", "id": "swe", "count": 300},
        ],
    },
    {
        "facetParameter": "locationMainGroup",
        "descriptor": None,
        "values": [
            {
                "facetParameter": "locations",
                "descriptor": "Locations",
                "values": [
                    {"descriptor": "Toronto - University Ave", "id": "loc1", "count": 3},
                    {"descriptor": "O'Fallon (Main Campus)", "id": "loc2", "count": 4},
                ],
            }
        ],
    },
]


def _posting(i, title="Product Manager Intern"):
    return {
        "title": title,
        "externalPath": f"/job/X_R{i}",
        "locationsText": "Toronto",
        "bulletFields": [f"R{i}"],
    }


def test_find_intern_facets_flat_skips_location_and_internal():
    from jobhunt.adapters.workday import find_intern_facets

    assert find_intern_facets(_FACETS) == {"workerSubType": ["intern-ft", "coop-ft"]}


def test_find_intern_facets_nested_group():
    from jobhunt.adapters.workday import find_intern_facets

    nested = [
        {
            "facetParameter": "jobFamilyGroupMain",
            "descriptor": "Category",
            "values": [
                {
                    "facetParameter": "jobFamilyGroup",
                    "descriptor": "Job Category",
                    "values": [
                        {"descriptor": "Campus", "id": "campus", "count": 17},
                        {"descriptor": "Finance", "id": "fin", "count": 80},
                    ],
                },
                {
                    "facetParameter": "Sub_Category",
                    "descriptor": "Sub Category",
                    "values": [{"descriptor": "Internship Programs", "id": "ip", "count": 9}],
                },
            ],
        }
    ]
    assert find_intern_facets(nested) == {"jobFamilyGroup": ["campus"], "Sub_Category": ["ip"]}


def test_find_intern_facets_none():
    from jobhunt.adapters.workday import find_intern_facets

    assert find_intern_facets([]) == {}
    assert find_intern_facets(None) == {}
    assert find_intern_facets([_FACETS[1]]) == {}  # only "Internal Audit"


@respx.mock
def test_workday_uses_intern_facet_with_empty_search():
    """Discovery finds the intern facet -> one facet-filtered, empty-text search.

    Discovery postings (unfiltered board) are discarded; the facet search paginates
    (20 + 3) and no SEARCH_TERMS phrase search is issued.
    """
    import json

    bodies = []

    def responder(request):
        body = json.loads(request.content)
        bodies.append(body)
        if not body["appliedFacets"]:  # discovery
            return httpx.Response(
                200,
                json={"total": 900, "facets": _FACETS,
                      "jobPostings": [_posting(999, "Senior Accountant")]},
            )
        offset = body["offset"]
        n = 20 if offset == 0 else 3
        return httpx.Response(
            200, json={"total": 23, "jobPostings": [_posting(offset + i) for i in range(n)]}
        )

    respx.post(_WD_URL).mock(side_effect=responder)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers")
    )
    assert len(jobs) == 23
    assert "R999" not in {j.external_id for j in jobs}
    assert all(b["searchText"] == "" for b in bodies)
    facet_bodies = [b for b in bodies if b["appliedFacets"]]
    assert [b["offset"] for b in facet_bodies] == [0, 20]
    assert facet_bodies[0]["appliedFacets"] == {"workerSubType": ["intern-ft", "coop-ft"]}


@respx.mock
def test_workday_unions_multiple_intern_facet_params():
    """Separate facet params AND together, so each gets its own search; union them."""
    import json

    facets = [
        {"facetParameter": "workerSubType", "descriptor": "Job Type",
         "values": [{"descriptor": "Intern", "id": "i", "count": 2}]},
        {"facetParameter": "jobFamilyGroup", "descriptor": "Job Category",
         "values": [{"descriptor": "University", "id": "u", "count": 2}]},
    ]
    applied = []

    def responder(request):
        body = json.loads(request.content)
        if not body["appliedFacets"]:
            return httpx.Response(200, json={"facets": facets, "jobPostings": []})
        applied.append(body["appliedFacets"])
        if "workerSubType" in body["appliedFacets"]:
            return httpx.Response(200, json={"jobPostings": [_posting(1), _posting(2)]})
        return httpx.Response(200, json={"jobPostings": [_posting(2), _posting(3)]})

    respx.post(_WD_URL).mock(side_effect=responder)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers")
    )
    assert [j.external_id for j in jobs] == ["R1", "R2", "R3"]
    assert sorted(applied, key=str) == sorted(
        [{"workerSubType": ["i"]}, {"jobFamilyGroup": ["u"]}], key=str
    )


@respx.mock
def test_workday_falls_back_to_search_terms_without_intern_facet():
    import json

    texts = []

    def responder(request):
        body = json.loads(request.content)
        texts.append(body["searchText"])
        assert body["appliedFacets"] == {}
        if body["searchText"] == "":
            return httpx.Response(200, json={"facets": [_FACETS[1]], "jobPostings": []})
        return httpx.Response(200, json={"jobPostings": [_posting(1)]})

    respx.post(_WD_URL).mock(side_effect=responder)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers")
    )
    assert [j.external_id for j in jobs] == ["R1"]
    assert texts[0] == ""
    assert sorted(texts[1:]) == sorted(SEARCH_TERMS)
    assert {"product intern", "product co-op", "program intern"} <= set(SEARCH_TERMS)


@respx.mock
def test_workday_facets_false_forces_search_terms():
    """workday_facets: false skips discovery entirely, even if a facet exists."""
    import json

    bodies = []

    def responder(request):
        body = json.loads(request.content)
        bodies.append(body)
        return httpx.Response(200, json={"facets": _FACETS, "jobPostings": [_posting(1)]})

    respx.post(_WD_URL).mock(side_effect=responder)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5",
                      site="careers", workday_facets=False)
    )
    assert [j.external_id for j in jobs] == ["R1"]
    assert sorted(b["searchText"] for b in bodies) == sorted(SEARCH_TERMS)
    assert all(b["appliedFacets"] == {} for b in bodies)


@respx.mock
def test_workday_per_company_search_terms_and_applied_facets():
    """Overrides replace SEARCH_TERMS and AND a country facet into every request."""
    import json

    bodies = []

    def responder(request):
        body = json.loads(request.content)
        bodies.append(body)
        return httpx.Response(200, json={"facets": [_FACETS[1]], "jobPostings": [_posting(1)]})

    country = {"locationCountry": ["us-id", "ca-id"]}
    respx.post(_WD_URL).mock(side_effect=responder)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers",
                      workday_search_terms=["internship"], workday_applied_facets=country)
    )
    assert [j.external_id for j in jobs] == ["R1"]
    # discovery (no intern facet found) + one override search, both country-filtered
    assert [b["searchText"] for b in bodies] == ["", "internship"]
    assert all(b["appliedFacets"] == country for b in bodies)


@respx.mock
def test_workday_applied_facets_merge_with_intern_facet():
    import json

    bodies = []

    def responder(request):
        body = json.loads(request.content)
        bodies.append(body)
        return httpx.Response(200, json={"facets": _FACETS, "jobPostings": []})

    respx.post(_WD_URL).mock(side_effect=responder)
    WorkdayAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers",
                      workday_applied_facets={"locationCountry": ["us-id"]})
    )
    assert bodies[1]["appliedFacets"] == {
        "locationCountry": ["us-id"], "workerSubType": ["intern-ft", "coop-ft"]}


def test_workday_overrides_load_from_resolved_yaml(tmp_path):
    from jobhunt.config import load_config

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "criteria:\n  internship_terms: [intern]\n  role_terms: [software]\n"
        "location_tiers:\n  local: [toronto]\n"
        "companies:\n  - name: Acc\n"
    )
    resolved = tmp_path / "companies.resolved.yaml"
    resolved.write_text(
        "companies:\n"
        "- {name: Acc, ats: workday, tenant: a, wd: wd1, site: S,\n"
        "   workday_search_terms: [internship], workday_applied_facets: {locationCountry: [u]}}\n"
    )
    c = load_config(cfg_path, resolved).companies[0]
    assert c.workday_search_terms == ["internship"]
    assert c.workday_applied_facets == {"locationCountry": ["u"]}


def test_workday_facets_flag_loads_from_resolved_yaml(tmp_path):
    from jobhunt.config import load_config

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "criteria:\n  internship_terms: [intern]\n  role_terms: [software]\n"
        "location_tiers:\n  local: [toronto]\n"
        "companies:\n  - name: TD\n  - name: Adobe\n"
    )
    resolved = tmp_path / "companies.resolved.yaml"
    resolved.write_text(
        "companies:\n"
        "- {name: TD, ats: workday, tenant: td, wd: wd3, site: S, workday_facets: false}\n"
        "- {name: Adobe, ats: workday, tenant: adobe, wd: wd5, site: S}\n"
        "- {name: Extra, ats: workday, tenant: x, wd: wd1, site: S, workday_facets: false}\n"
    )
    cfg = load_config(cfg_path, resolved)
    by = {c.name: c for c in cfg.companies}
    assert by["TD"].workday_facets is False
    assert by["Adobe"].workday_facets is None
    assert by["Extra"].workday_facets is False  # resolved-only entry


def test_workday_429_during_facet_discovery_retries_sequentially(monkeypatch):
    from jobhunt.adapters import workday as workday_mod

    monkeypatch.setattr(workday_mod.time, "sleep", lambda *a, **k: None)
    calls = {"discover": 0, "workers": []}

    def flaky_discover(self, url, applied=None):
        calls["discover"] += 1
        if calls["discover"] == 1:
            raise httpx.HTTPStatusError(
                "429", request=httpx.Request("POST", url), response=httpx.Response(429)
            )
        return {"facets": _FACETS}

    def fake_run(self, url, job_base, company, queries, workers):
        calls["workers"].append(workers)
        assert queries == [("", {"workerSubType": ["intern-ft", "coop-ft"]})]
        return []

    monkeypatch.setattr(WorkdayAdapter, "_discover", flaky_discover)
    monkeypatch.setattr(WorkdayAdapter, "_run_queries", fake_run)
    WorkdayAdapter(client=httpx.Client()).fetch(
        CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers")
    )
    assert calls == {"discover": 2, "workers": [1]}


@respx.mock
def test_workday_retries_once_on_non_json_body(monkeypatch):
    """A 200 with an empty/HTML body ("Expecting value") is transient: retry once, then parse."""
    from jobhunt.adapters import workday as workday_mod

    monkeypatch.setattr(workday_mod.time, "sleep", lambda *a, **k: None)
    url = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/careers/jobs"
    posting = {"title": "SWE Intern", "externalPath": "/job/SWE-Intern_R1", "locationsText": "Seattle"}
    route = respx.post(url).mock(
        side_effect=[
            httpx.Response(200, text=""),  # first try: non-JSON body
            httpx.Response(200, json={"total": 1, "jobPostings": [posting]}),
        ]
    )
    jobs = WorkdayAdapter(client=httpx.Client())._search(
        url, "https://acme.wd5.myworkdayjobs.com/careers",
        CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers"), "intern",
    )
    assert route.call_count == 2
    assert [j.title for j in jobs] == ["SWE Intern"]


@respx.mock
def test_workday_non_json_twice_still_raises(monkeypatch):
    """Only one retry: a board that keeps sending non-JSON still errors (reported, not hidden)."""
    from jobhunt.adapters import workday as workday_mod

    monkeypatch.setattr(workday_mod.time, "sleep", lambda *a, **k: None)
    url = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/careers/jobs"
    route = respx.post(url).mock(return_value=httpx.Response(200, text="<html>maintenance</html>"))
    with pytest.raises(ValueError):
        WorkdayAdapter(client=httpx.Client())._search(
            url, "https://acme.wd5.myworkdayjobs.com/careers",
            CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers"), "intern",
        )
    assert route.call_count == 2


# ---- Workday extra sites ----------------------------------------------------


def _wd_posting(req, path):
    return {"title": "Software Engineer Intern", "externalPath": path,
            "locationsText": "Toronto, ON", "bulletFields": [req], "postedOn": "Posted Today"}


def _wd_company(**kw):
    return CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers",
                         workday_facets=False, workday_search_terms=["intern"],
                         workday_extra_sites=["campus"], **kw)


_WD_CAMPUS_URL = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/campus/jobs"


@respx.mock
def test_workday_extra_sites_union_dedupe_and_own_urls():
    respx.post(_WD_URL).mock(return_value=httpx.Response(200, json={"jobPostings": [
        _wd_posting("R1", "/job/A_R1"), _wd_posting("R2", "/job/A_R2")]}))
    respx.post(_WD_CAMPUS_URL).mock(return_value=httpx.Response(200, json={"jobPostings": [
        _wd_posting("R2", "/job/A_R2"), _wd_posting("R3", "/job/A_R3")]}))
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(_wd_company())
    assert [j.external_id for j in jobs] == ["R1", "R2", "R3"]
    assert jobs[0].url == "https://acme.wd5.myworkdayjobs.com/careers/job/A_R1"
    assert jobs[2].url == "https://acme.wd5.myworkdayjobs.com/campus/job/A_R3"


@respx.mock
def test_workday_failing_extra_site_keeps_primary_jobs():
    respx.post(_WD_URL).mock(return_value=httpx.Response(200, json={"jobPostings": [
        _wd_posting("R1", "/job/A_R1")]}))
    respx.post(_WD_CAMPUS_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError, match="campus") as err:
        WorkdayAdapter(client=httpx.Client()).fetch(_wd_company())
    assert [j.external_id for j in err.value.partial] == ["R1"]


@respx.mock
def test_workday_failing_primary_fails_company():
    # the primary (student) board failing must surface as a company error,
    # even when an extra site still answers
    respx.post(_WD_URL).mock(return_value=httpx.Response(404))
    respx.post(_WD_CAMPUS_URL).mock(return_value=httpx.Response(200, json={"jobPostings": [
        _wd_posting("R3", "/job/A_R3")]}))
    with pytest.raises(httpx.HTTPStatusError) as err:
        WorkdayAdapter(client=httpx.Client()).fetch(_wd_company())
    assert [j.external_id for j in err.value.partial] == ["R3"]


@respx.mock
def test_workday_full_read_is_recorded_when_another_site_fails(tmp_path):
    board = {"total": 1, "jobPostings": [_wd_posting("R1", "/job/A_R1")]}
    respx.post(_WD_URL).mock(return_value=httpx.Response(200, json=board))
    respx.post(_WD_CAMPUS_URL).mock(return_value=httpx.Response(404))
    adapter = WorkdayAdapter(client=httpx.Client())
    adapter.state_dir = tmp_path
    with pytest.raises(httpx.HTTPStatusError):
        adapter.fetch(_wd_company().model_copy(update={"workday_facets": None, "workday_search_terms": None}))
    assert "acme/careers" in (tmp_path / "workday_full_reads.json").read_text()


@pytest.mark.parametrize("facets", [[], [{"facetParameter": "type", "values": [{"id": "i", "descriptor": "Intern"}]}]])
@respx.mock
def test_workday_old_postings_are_dated_on_facet_and_phrase_paths(facets):
    old = {**_wd_posting("R1", "/job/A_R1"), "postedOn": "Posted 15 Days Ago"}
    recent = {**_wd_posting("R2", "/job/A_R2"), "postedOn": "Posted 14 Days Ago"}
    respx.post(_WD_URL).mock(return_value=httpx.Response(200, json={"facets": facets, "jobPostings": [old, recent]}))
    company = _wd_company().model_copy(update={"workday_facets": None, "workday_extra_sites": None})
    a, b = WorkdayAdapter(client=httpx.Client()).fetch(company)
    assert a.posted_at == datetime.combine(datetime.now(timezone.utc).date() - timedelta(days=15), time.min, timezone.utc)
    assert b.posted_at is None


@respx.mock
def test_workday_search_terms_run_beside_the_intern_facet():
    facets = [{"facetParameter": "type", "values": [{"id": "i", "descriptor": "Intern"}]}]

    def responder(request):
        body = json.loads(request.content)
        req = "R2" if body["searchText"] == "intern" else "R1"
        return httpx.Response(200, json={"facets": facets, "jobPostings": [_wd_posting(req, f"/job/A_{req}")]})

    route = respx.post(_WD_URL).mock(side_effect=responder)
    company = _wd_company().model_copy(update={"workday_facets": None, "workday_extra_sites": None,
                                               "workday_applied_facets": {"c": ["ca"]}})
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(company)
    assert [j.external_id for j in jobs] == ["R1", "R2"]
    assert json.loads(route.calls[-1].request.content) == {
        "appliedFacets": {"c": ["ca"]}, "limit": 20, "offset": 0, "searchText": "intern"}


def _gh(*extra):
    return CompanyConfig(name="Acme", ats="greenhouse", slug="acme", greenhouse_extra_slugs=list(extra))


def _gh_board(slug, *ids):
    return respx.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true").mock(
        return_value=httpx.Response(200, json={"jobs": [{"id": i, "title": "Software Intern"} for i in ids]}))


@respx.mock
def test_greenhouse_extra_boards_union_by_id():
    _gh_board("acme", 1, 2)
    _gh_board("campus", 2, 3)
    assert [j.external_id for j in GreenhouseAdapter(client=httpx.Client()).fetch(_gh("campus"))] == ["1", "2", "3"]


@pytest.mark.parametrize("broken", ["acme", "campus"])
@respx.mock
def test_greenhouse_failing_board_is_an_error_that_keeps_the_others(broken):
    for i, slug in enumerate(("acme", "campus", "more")):
        route = _gh_board(slug, i)
        if slug == broken:
            route.mock(return_value=httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError, match=broken) as err:
        GreenhouseAdapter(client=httpx.Client()).fetch(_gh("campus", "more"))
    assert [j.external_id for j in err.value.partial] == [str(i) for i, s in enumerate(("acme", "campus", "more")) if s != broken]


@respx.mock
def test_greenhouse_unreadable_board_keeps_the_others():
    _gh_board("acme", 1)
    respx.get("https://boards-api.greenhouse.io/v1/boards/campus/jobs?content=true").mock(
        return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(ValueError) as err:
        GreenhouseAdapter(client=httpx.Client()).fetch(_gh("campus"))
    assert [j.external_id for j in err.value.partial] == ["1"]


@respx.mock
def test_greenhouse_challenge_stops_and_keeps_read_jobs():
    _gh_board("acme", 1)
    respx.get("https://boards-api.greenhouse.io/v1/boards/campus/jobs?content=true").mock(
        return_value=httpx.Response(429, headers={"cf-mitigated": "challenge"}))
    more = _gh_board("more", 3)
    with pytest.raises(BotChallenge) as err:
        GreenhouseAdapter(client=httpx.Client()).fetch(_gh("campus", "more"))
    assert [j.external_id for j in err.value.partial] == ["1"] and more.call_count == 0


def test_greenhouse_extra_slugs_load_from_resolved_yaml(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("criteria: {internship_terms: [intern], role_terms: [software]}\n"
                   "location_tiers: {a: [toronto]}\ncompanies: [{name: Acme}]\n")
    resolved = tmp_path / "r.yaml"
    resolved.write_text("companies: [{name: Acme, ats: greenhouse, slug: acme, greenhouse_extra_slugs: [campus]}]\n")
    assert load_config(cfg, resolved).companies[0].greenhouse_extra_slugs == ["campus"]


@respx.mock
def test_workday_origin_down_falls_back_to_myworkdaysite():
    respx.post(_WD_URL).mock(return_value=httpx.Response(521))
    respx.post(_WD_CAMPUS_URL).mock(return_value=httpx.Response(521))
    respx.post("https://wd5.myworkdaysite.com/wday/cxs/acme/careers/jobs").mock(
        return_value=httpx.Response(200, json={"jobPostings": [_wd_posting("R1", "/job/A_R1")]}))
    respx.post("https://wd5.myworkdaysite.com/wday/cxs/acme/campus/jobs").mock(
        return_value=httpx.Response(200, json={"jobPostings": [_wd_posting("R2", "/job/A_R2")]}))
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(_wd_company())
    assert [j.external_id for j in jobs] == ["R1", "R2"]
    assert jobs[0].url == "https://wd5.myworkdaysite.com/recruiting/acme/careers/job/A_R1"


@respx.mock
def test_workday_slow_fallback_hits_budget_and_fails_company(monkeypatch):
    from jobhunt.adapters import workday as workday_mod
    monkeypatch.setattr(workday_mod, "ALT_BUDGET_SECONDS", -1.0)  # already over budget
    respx.post(_WD_URL).mock(return_value=httpx.Response(521))
    respx.post(_WD_CAMPUS_URL).mock(return_value=httpx.Response(521))
    alt = respx.post(url__startswith="https://wd5.myworkdaysite.com/").mock(
        return_value=httpx.Response(200, json={"jobPostings": []}))
    adapter = WorkdayAdapter(client=httpx.Client())
    with pytest.raises(workday_mod.FallbackBudgetExceeded):
        adapter.fetch(_wd_company())
    assert alt.call_count == 0 and adapter._budget_end is None


_WD_ALT_URL = "https://wd5.myworkdaysite.com/wday/cxs/acme/careers/jobs"
_WD_ALT_CAMPUS_URL = "https://wd5.myworkdaysite.com/wday/cxs/acme/campus/jobs"


@pytest.mark.parametrize("body", ["<html>maintenance</html>", "", '{"jobPostings": [{"tit'])
@respx.mock
def test_workday_non_json_primary_falls_back_to_myworkdaysite(monkeypatch, body):
    from jobhunt.adapters import workday as workday_mod
    monkeypatch.setattr(workday_mod.time, "sleep", lambda *a, **k: None)
    primary = respx.post(_WD_URL).mock(return_value=httpx.Response(200, text=body))
    respx.post(_WD_CAMPUS_URL).mock(return_value=httpx.Response(200, text=body))
    respx.post(_WD_ALT_URL).mock(
        return_value=httpx.Response(200, json={"jobPostings": [_wd_posting("R1", "/job/A_R1")]}))
    respx.post(_WD_ALT_CAMPUS_URL).mock(
        return_value=httpx.Response(200, json={"jobPostings": [_wd_posting("R2", "/job/A_R2")]}))
    adapter = WorkdayAdapter(client=httpx.Client())
    jobs = adapter.fetch(_wd_company())
    assert [j.external_id for j in jobs] == ["R1", "R2"]
    assert jobs[0].url == "https://wd5.myworkdaysite.com/recruiting/acme/careers/job/A_R1"
    assert primary.call_count == 2 and adapter._budget_end is None


@respx.mock
def test_workday_non_json_on_both_domains_fails_company(monkeypatch):
    from jobhunt.adapters import workday as workday_mod
    monkeypatch.setattr(workday_mod.time, "sleep", lambda *a, **k: None)
    html = httpx.Response(200, text="<html>secret maintenance page</html>")
    primary = respx.post(_WD_URL).mock(return_value=html)
    respx.post(_WD_CAMPUS_URL).mock(return_value=html)
    alt = respx.post(_WD_ALT_URL).mock(return_value=html)
    respx.post(_WD_ALT_CAMPUS_URL).mock(return_value=html)
    adapter = WorkdayAdapter(client=httpx.Client())
    with pytest.raises(ValueError, match="myworkdaysite.com fallback returned a non-JSON body") as err:
        adapter.fetch(_wd_company())
    assert "html" not in str(err.value) and "secret" not in str(err.value)
    assert primary.call_count == 2 and alt.call_count == 2  # one retry each, never more
    assert adapter._budget_end is None


@respx.mock
def test_workday_json_primary_never_touches_myworkdaysite():
    respx.post(_WD_URL).mock(return_value=httpx.Response(200, json={"jobPostings": [
        _wd_posting("R1", "/job/A_R1")]}))
    respx.post(_WD_CAMPUS_URL).mock(return_value=httpx.Response(200, json={"jobPostings": []}))
    alt = respx.post(url__startswith="https://wd5.myworkdaysite.com/").mock(
        return_value=httpx.Response(200, json={"jobPostings": []}))
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(_wd_company())
    assert [j.url for j in jobs] == ["https://acme.wd5.myworkdayjobs.com/careers/job/A_R1"]
    assert alt.call_count == 0


def test_workday_detail_url_both_domains():
    from jobhunt.adapters.workday import detail_url
    assert detail_url("https://wd1.myworkdaysite.com/recruiting/3m/Search/job/X_R1") == (
        "https://wd1.myworkdaysite.com/wday/cxs/3m/Search/job/X_R1")
    assert detail_url("https://3m.wd1.myworkdayjobs.com/Search/job/X_R1") == (
        "https://3m.wd1.myworkdayjobs.com/wday/cxs/3m/Search/job/X_R1")


@respx.mock
def test_workday_raises_when_all_sites_fail():
    respx.post(_WD_URL).mock(return_value=httpx.Response(500))
    respx.post(_WD_CAMPUS_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        WorkdayAdapter(client=httpx.Client()).fetch(_wd_company())


def test_workday_extra_sites_429_retries_all_sites_sequentially(monkeypatch):
    from jobhunt.adapters import workday as workday_mod
    monkeypatch.setattr(workday_mod.time, "sleep", lambda *a, **k: None)
    seen = []
    workers_used = []

    def fake_fetch_board(self, url, job_base, company, workers):
        workers_used.append(workers)
        seen.append(url)
        if workers > 1 and "campus" in url:
            req = httpx.Request("POST", url)
            raise httpx.HTTPStatusError("429", request=req, response=httpx.Response(429, request=req))
        return [Job(source="workday", company="Acme", external_id=url[-12:], title="t",
                    url=job_base, location="Toronto, ON")]

    monkeypatch.setattr(WorkdayAdapter, "_fetch_board", fake_fetch_board)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(_wd_company())
    assert len(jobs) == 2 and workers_used[-2:] == [1, 1]


def test_workday_extra_sites_loaded_from_resolved_yaml(tmp_path):
    p = tmp_path / "r.yaml"
    p.write_text("companies:\n- name: Acme\n  ats: workday\n  tenant: acme\n  wd: wd5\n"
                 "  site: careers\n  workday_extra_sites: [campus]\n  priority: 1\n")
    from jobhunt.config import load_config as _lc
    cfg = _lc(Path(__file__).resolve().parents[1] / "config.yaml", resolved_path=p)
    acme = [c for c in cfg.companies if c.name == "Acme"]
    assert acme and acme[0].workday_extra_sites == ["campus"]


@respx.mock
def test_ashby_joins_secondary_locations_and_adds_address_country():
    usa = {"postalAddress": {"addressCountry": "United States"}}
    row = {"id": "x", "title": "Software Intern", "location": "Mercor HQ, 181 Fremont Street", "address": usa,
           "secondaryLocations": [{"location": "Toronto, Canada", "address": {"postalAddress": {"addressCountry": "Canada"}}},
                                  {"location": "New York City", "address": None}]}
    respx.get("https://api.ashbyhq.com/posting-api/job-board/m?includeCompensation=true").mock(
        return_value=httpx.Response(200, json={"jobs": [row]}))
    [job] = AshbyAdapter(client=httpx.Client()).fetch(CompanyConfig(name="M", ats="ashby", slug="m"))
    assert job.location == "Mercor HQ, 181 Fremont Street, United States | Toronto, Canada | New York City"


@respx.mock
def test_workday_reports_the_first_failing_site():
    respx.post(_WD_URL).mock(return_value=httpx.Response(404))
    respx.post(_WD_CAMPUS_URL).mock(return_value=httpx.Response(410))
    with pytest.raises(httpx.HTTPStatusError, match="404"):
        WorkdayAdapter(client=httpx.Client()).fetch(_wd_company())


@respx.mock
def test_workday_429_on_an_extra_site_retries_every_site(monkeypatch):
    from jobhunt.adapters import base, workday as workday_mod
    monkeypatch.setattr(base.time, "sleep", lambda *a: None)
    monkeypatch.setattr(workday_mod, "_RATE_LIMIT_COOLDOWN", 0)
    primary = respx.post(_WD_URL).mock(return_value=httpx.Response(200, json={"jobPostings": [
        _wd_posting("R1", "/job/A_R1")]}))
    limited = httpx.Response(429, headers={"Retry-After": "0"})
    respx.post(_WD_CAMPUS_URL).mock(side_effect=[limited] * 3 + [httpx.Response(200, json={"jobPostings": [
        _wd_posting("R2", "/job/A_R2")]})])
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(_wd_company())
    assert [j.external_id for j in jobs] == ["R1", "R2"] and primary.call_count == 2
