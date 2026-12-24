from pathlib import Path

import httpx
import pytest
import respx

import jobhunt.adapters.successfactors as sf
from jobhunt.classify import classify
from jobhunt.config import load_config
from jobhunt.models import CompanyConfig

FIX = Path(__file__).parent / "fixtures" / "successfactors"
URL = "https://jobs.example.com/search/"
CO = CompanyConfig(name="Ex", ats="successfactors", host="jobs.example.com")


@pytest.fixture(autouse=True)
def slept(monkeypatch):
    calls = []
    monkeypatch.setattr(sf.time, "sleep", calls.append)
    return calls


def fx(name):
    return (FIX / name).read_text()


def run():
    a = sf.SuccessFactorsAdapter(httpx.Client())
    return a.fetch(CO)


@respx.mock
def test_parse_union_dedupe():
    def handler(request):
        q = request.url.params["q"]
        return httpx.Response(200, text=fx("page1.html" if q == "intern" else "page_dupe.html" if q == "co-op" else "empty.html"))

    respx.get(URL).mock(side_effect=handler)
    jobs = run()
    assert sorted(j.external_id for j in jobs) == ["1001", "1002", "1003"]
    j = next(j for j in jobs if j.external_id == "1001")
    assert j.title == "Software Developer Intern & Co-op"
    assert j.location == "Toronto, ON, CA"
    assert j.url == "https://jobs.example.com/job/Toronto-Software-Developer-Intern-ON/1001/"
    assert j.posted_at.year == 2026 and j.posted_at.month == 11 and j.posted_at.day == 7
    assert j.source == "successfactors" and j.description is None


@respx.mock
def test_pagination_cap():
    route = respx.get(URL).mock(return_value=httpx.Response(200, text=fx("full.html")))
    run()
    # each of 3 terms stops at MAX_PAGES even though total says 10000
    assert route.call_count == len(sf.SEARCH_TERMS) * sf.MAX_PAGES
    starts = {r.request.url.params["startrow"] for r in route.calls}
    assert "25" in starts and str(sf.PAGE_SIZE * sf.MAX_PAGES) not in starts


@respx.mock
def test_stops_when_total_reached():
    route = respx.get(URL).mock(return_value=httpx.Response(200, text=fx("page1.html")))
    run()
    assert route.call_count == len(sf.SEARCH_TERMS)  # one short page per term


@respx.mock
def test_empty_board():
    respx.get(URL).mock(return_value=httpx.Response(200, text=fx("empty.html")))
    assert run() == []


@respx.mock
def test_http_error_propagates():
    respx.get(URL).mock(return_value=httpx.Response(403))
    with pytest.raises(httpx.HTTPStatusError):
        run()


def test_needs_host():
    with pytest.raises(ValueError):
        sf.SuccessFactorsAdapter(httpx.Client()).fetch(CompanyConfig(name="x"))


@respx.mock
def test_challenge_page_raises():
    respx.get(URL).mock(return_value=httpx.Response(200, text="<html><body>Access denied</body></html>"))
    with pytest.raises(ValueError, match="results container"):
        run()


@respx.mock
def test_zero_hit_page_without_pagination_label_ok():
    # real RMK zero-result page: search form present, no paginationLabel
    def handler(request):
        q = request.url.params["q"]
        return httpx.Response(200, text=fx("page1.html" if q == "intern" else "zero_results.html"))

    respx.get(URL).mock(side_effect=handler)
    assert len(run()) > 0  # co-op/student zero pages do not raise; intern rows kept


@respx.mock
def test_no_marker_still_raises():
    respx.get(URL).mock(return_value=httpx.Response(200, text="<html><body>Access denied</body></html>"))
    with pytest.raises(ValueError, match="no results container"):
        run()


@respx.mock
def test_unify_shell_raises_pointing_to_sitemap_adapter():
    respx.get(URL).mock(return_value=httpx.Response(200, text=fx("unify_search.html")))
    with pytest.raises(ValueError, match="successfactors_sitemap"):
        run()


def rows(*locations):
    return '<span class="paginationLabel"></span>' + "".join(
        f'<table><tr class="data-row"><td><a class="jobTitle-link" href="/job/x/{i}/">Software Intern</a></td>'
        f'<td class="colLocation">{loc}</td></tr></table>' for i, loc in enumerate(locations, 1))


@respx.mock
def test_location_loses_more_suffix():
    respx.get(URL).mock(return_value=httpx.Response(200, text=rows(
        "Boston, MA", "North Vancouver, British Columbia, Canada +1 more…")))
    assert [j.location for j in run()] == ["Boston, MA", "North Vancouver, British Columbia, Canada"]


@respx.mock
def test_pauses_between_requests(slept):
    respx.get(URL).mock(return_value=httpx.Response(200, text=fx("page1.html")))
    run()
    assert slept == [sf.DELAY] * (len(sf.SEARCH_TERMS) - 1)


@respx.mock
def test_every_request_asks_newest_first():
    route = respx.get(URL).mock(return_value=httpx.Response(200, text=fx("page1.html")))
    run()
    for call in route.calls:
        params = call.request.url.params
        assert params["sortColumn"] == "referencedate" and params["sortDirection"] == "desc"


@respx.mock
def test_capgemini_country_codes_are_not_read_as_states():
    respx.get("https://careers.capgemini.com/search/").mock(return_value=httpx.Response(200, text=rows(
        "Casablanca, MA +1 more…", "MA", "Tunis, TN", "Libreville, GA", "Chicago, IL, US", "Toronto, CA")))
    jobs = sf.SuccessFactorsAdapter(httpx.Client()).fetch(
        CompanyConfig(name="Capgemini", ats="successfactors", host="careers.capgemini.com"))
    assert [j.location for j in jobs] == [
        "Casablanca, Morocco", "Morocco", "Tunis, Tunisia", "Libreville, Gabon", "Chicago, IL, US", "Toronto, CA"]


def verdicts(*locations, host="jobs.example.com"):
    respx.get(f"https://{host}/search/").mock(return_value=httpx.Response(200, text=rows(*locations)))
    cfg = load_config()
    jobs = sf.SuccessFactorsAdapter(httpx.Client()).fetch(CompanyConfig(name="Ex", ats="successfactors", host=host))
    return [classify(j, cfg.criteria, cfg.location_tiers, None).countries for j in jobs]


@respx.mock
def test_three_part_foreign_locations_are_rejected_on_any_host():
    assert verdicts("Bogota, DC, CO", "Bangalore, KA, IN", "Berlin, BE, DE", "Tijuana, BC, MX",
                    "Panama City, PA, PA +2 more…", "Delhi, DL, IN",
                    "Guindy, Chennai, TN, IN", "Tijuana, BC, MX, 22000") == [[]] * 8


@respx.mock
def test_us_and_canadian_locations_keep_their_countries():
    assert verdicts("Denver, CO, US", "Toronto, ON, CA", "Denver, CO", "Wilmington, DE") == [["US"], ["CA"], ["US"], ["US"]]


@respx.mock
def test_us_and_canadian_text_with_postcode_is_unchanged():
    locations = ["Toronto, ON, CA, M5H 1H1", "Austin, TX, US, 78701"]
    respx.get(URL).mock(return_value=httpx.Response(200, text=rows(*locations)))
    assert [j.location for j in run()] == locations
    assert verdicts(*locations) == [["CA"], ["US"]]
