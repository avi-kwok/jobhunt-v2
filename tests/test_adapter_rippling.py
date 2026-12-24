import json
from pathlib import Path

import httpx
import pytest
import respx

import jobhunt.adapters.rippling as rp
from jobhunt import scheduler
from jobhunt.adapters.base import BotChallenge
from jobhunt.models import CompanyConfig

FIX = Path(__file__).parent / "fixtures" / "rippling"
URL = "https://api.rippling.com/platform/api/ats/v1/board/ex/jobs"
CO = CompanyConfig(name="Ex", ats="rippling", slug="ex")


def fx(n):
    return json.loads((FIX / n).read_text())


def run():
    return rp.RipplingAdapter(httpx.Client()).fetch(CO)


@respx.mock
def test_parse_dedupe_merge_locations():
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx("jobs.json")))
    respx.get(f"{URL}/a1").mock(return_value=httpx.Response(200, json=fx("detail.json")))
    respx.get(f"{URL}/a3").mock(return_value=httpx.Response(404))
    jobs = {j.external_id: j for j in run()}
    assert sorted(jobs) == ["a1", "a2", "a3"]
    j = jobs["a1"]
    assert j.location == "Remote | Toronto" and j.department == "Eng"
    assert j.url == "https://ats.rippling.com/ex/jobs/a1" and j.source == "rippling"
    assert j.description == "Build things\n\nAbout us" and j.posted_at.year == 2026
    assert j.employment_type == "Intern"
    assert jobs["a2"].description is None and jobs["a2"].posted_at is None
    assert jobs["a3"].description is None  # detail failure is swallowed


@respx.mock
def test_detail_cap(monkeypatch):
    monkeypatch.setattr(rp, "MAX_DETAILS", 1)
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx("jobs.json")))
    a1 = respx.get(f"{URL}/a1").mock(return_value=httpx.Response(200, json=fx("detail.json")))
    a3 = respx.get(f"{URL}/a3").mock(return_value=httpx.Response(404))
    run()
    assert (a1.call_count, a3.call_count) == (1, 0)


@respx.mock
def test_null_department_and_location():
    row = {"uuid": "b1", "name": "Director", "department": None, "url": None, "workLocation": None}
    respx.get(URL).mock(return_value=httpx.Response(200, json=[row]))
    [j] = run()
    assert j.department is None and j.location is None
    assert j.url == "https://ats.rippling.com/ex/jobs/b1"


@respx.mock
def test_non_list_payload_raises():
    respx.get(URL).mock(return_value=httpx.Response(200, json={"items": []}))
    with pytest.raises(ValueError, match="not a list"):
        run()


@respx.mock
def test_bot_challenge_is_not_retried():
    route = respx.get(URL).mock(
        return_value=httpx.Response(403, headers={"cf-mitigated": "challenge"})
    )
    with pytest.raises(BotChallenge):
        run()
    assert route.call_count == 1


def test_host_key_matches_base():
    assert scheduler.host_key(CO) == httpx.URL(rp.BASE).host


@respx.mock
def test_empty_board():
    respx.get(URL).mock(return_value=httpx.Response(200, json=fx("empty.json")))
    assert run() == []


@respx.mock
def test_http_error_propagates():
    respx.get(URL).mock(return_value=httpx.Response(404, json={"error_code": "RESOURCE_NOT_FOUND"}))
    with pytest.raises(httpx.HTTPStatusError):
        run()


def test_needs_slug():
    with pytest.raises(ValueError):
        rp.RipplingAdapter(httpx.Client()).fetch(CompanyConfig(name="x", ats="rippling"))
