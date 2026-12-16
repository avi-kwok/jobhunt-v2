"""Avature adapter against mocked responses (no network)."""

from pathlib import Path

import httpx
import pytest
import respx

import jobhunt.adapters.avature as avature
from jobhunt.models import CompanyConfig

FIX = Path(__file__).parent / "fixtures" / "avature"


def _page(name):
    return httpx.Response(200, text=(FIX / name).read_text())


def _adapter():
    return avature.AvatureAdapter(client=httpx.Client())


def _co(name="Electronic Arts", host="jobs.ea.com", site=None):
    return CompanyConfig(name=name, ats="avature", host=host, site=site)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(avature, "DELAY", 0.0)


def _by_search(url, mapping, default="empty.html"):
    def side(request):
        term = request.url.params.get("search")
        off = request.url.params.get("jobOffset")
        return _page(mapping.get((term, off), default))
    return respx.get(url).mock(side_effect=side)


def test_registered():
    from jobhunt.adapters.base import get_adapter

    assert type(get_adapter("avature")).__name__ == "AvatureAdapter"


@respx.mock
def test_parses_paginates_and_dedupes():
    route = _by_search(
        "https://jobs.ea.com/careers/SearchJobs",
        {("intern", "0"): "ea_p1.html", ("intern", "3"): "ea_p2.html", ("intern", "5"): "ea_noise.html",
         ("co-op", "0"): "coop.html"},
    )
    jobs = _adapter().fetch(_co())
    ids = [j.external_id for j in jobs]
    assert sorted(ids) == ["1", "10", "2", "3", "4", "5", "9"]
    assert len(ids) == len(set(ids))  # Data Intern (2) repeated across pages -> deduped
    j = next(j for j in jobs if j.external_id == "1")
    assert j.uid == "avature:Electronic Arts:1"
    assert j.title == "AI Intern"
    assert j.location == "Vancouver, Canada"
    assert j.department == "CT & Data" and j.employment_type == "Intern - Temporary Employee"
    assert j.url == "https://jobs.ea.com/en_US/careers/JobDetail/AI-Intern/1"
    # offset advanced by cards received (3 then 2)
    offs = [r.request.url.params["jobOffset"] for r in route.calls if r.request.url.params["search"] == "intern"]
    assert offs == ["0", "3", "5"]


@respx.mock
def test_stops_when_page_has_no_intern_title():
    route = _by_search("https://jobs.ea.com/careers/SearchJobs", {}, default="ea_noise.html")
    jobs = _adapter().fetch(_co())
    assert route.call_count == len(avature.TERMS)  # one page per term, then stop
    assert len(jobs) == 2


@respx.mock
def test_page_cap(monkeypatch):
    monkeypatch.setattr(avature, "MAX_PAGES", 2)
    route = _by_search("https://jobs.ea.com/careers/SearchJobs", {}, default="ea_p1.html")
    _adapter().fetch(_co())
    assert route.call_count == 2 * len(avature.TERMS)


@respx.mock
def test_custom_site_and_unclassed_spans():
    _by_search("https://careers.twosigma.com/careers/OpenRoles", {("intern", "0"): "twosigma.html"})
    jobs = _adapter().fetch(_co("Two Sigma", "careers.twosigma.com", "careers/OpenRoles"))
    j = jobs[0]
    assert j.external_id == "14289"
    assert (j.location, j.department, j.employment_type) == ("United States - NY New York", "Engineering", "Internship")


@respx.mock
def test_posted_date_and_query_stripped():
    _by_search("https://synopsys.avature.net/careers/SearchJobs", {("intern", "0"): "synopsys.html"})
    j = _adapter().fetch(_co("Synopsys", "synopsys.avature.net"))[0]
    assert j.external_id == "19617" and j.employment_type == "Intern"
    assert j.posted_at.year == 2026 and j.posted_at.month == 11 and j.posted_at.tzinfo is not None
    assert "?" not in j.url


@respx.mock
def test_description_snippet_and_plain_location():
    _by_search("https://careers.lululemon.com/careers/SearchJobs", {("intern", "0"): "lulu.html"})
    j = _adapter().fetch(_co("Lululemon", "careers.lululemon.com"))[0]
    assert j.location == "Canada · BC · Vancouver"
    assert "makes gear" in j.description


@respx.mock
def test_empty_board_with_marker_is_ok():
    _by_search("https://jobs.ea.com/careers/SearchJobs", {})
    assert _adapter().fetch(_co()) == []


@respx.mock
def test_redesign_page_raises():
    respx.get("https://jobs.ea.com/careers/SearchJobs").mock(return_value=_page("redesign.html"))
    with pytest.raises(ValueError):
        _adapter().fetch(_co())


@respx.mock
def test_http_error_propagates():
    respx.get("https://jobs.ea.com/careers/SearchJobs").mock(return_value=httpx.Response(404, text="nope"))
    with pytest.raises(httpx.HTTPStatusError):
        _adapter().fetch(_co())


def test_needs_host():
    with pytest.raises(ValueError):
        _adapter().fetch(CompanyConfig(name="X", ats="avature"))


SYN = "https://synopsys.avature.net/careers/SearchJobs"


def _syn(avature_filter="2784=7189"):
    return CompanyConfig(name="Synopsys", ats="avature", host="synopsys.avature.net",
                         avature_filter=avature_filter)


def _by_offset(pages):
    def side(request):
        return _page(pages.get(request.url.params.get("jobOffset"), "empty.html"))
    return respx.get(SYN).mock(side_effect=side)


_ALL = {str(o): f"synopsys_filter_{o}.html" for o in (0, 6, 12, 18, 24, 30)}


@respx.mock
def test_filter_pages_to_total_without_search_term():
    route = _by_offset(_ALL)
    jobs = _adapter().fetch(_syn())
    # 35 reported, 34 parsed (one card has no title/link); stops at the total, no 7th request
    assert route.call_count == 6
    assert len(jobs) == 34 and len({j.external_id for j in jobs}) == 34
    for call in route.calls:
        q = call.request.url.params
        assert q["2784"] == "7189" and q["listFilterMode"] == "1" and "search" not in q
    assert [c.request.url.params["jobOffset"] for c in route.calls] == ["0", "6", "12", "18", "24", "30"]
    # no title rule: apprenticeship / placement titles are kept
    assert {"19778", "19777", "20043"} <= {j.external_id for j in jobs}


@respx.mock
def test_filter_stops_on_empty_page():
    route = _by_offset({"0": "synopsys_filter_0.html"})  # no total match needed: page 2 is empty
    jobs = _adapter().fetch(_syn())
    assert route.call_count == 2 and len(jobs) == 6


@respx.mock
def test_filter_zero_cards_raises():
    _by_offset({})
    with pytest.raises(ValueError, match="no cards"):
        _adapter().fetch(_syn())


@respx.mock
def test_filter_total_over_cap_raises_on_first_page(monkeypatch):
    monkeypatch.setattr(avature, "FILTER_MAX_PAGES", 5)  # 35 reported > 5 pages of 6
    route = _by_offset(_ALL)
    with pytest.raises(ValueError, match="cap"):
        _adapter().fetch(_syn())
    assert route.call_count == 1


@respx.mock
def test_filter_cap_reached_raises(monkeypatch):
    monkeypatch.setattr(avature, "FILTER_MAX_PAGES", 3)
    text = (FIX / "synopsys_filter_0.html").read_text().replace(" of 35 results", "")
    route = respx.get(SYN).mock(return_value=httpx.Response(200, text=text))
    with pytest.raises(ValueError, match="cap"):
        _adapter().fetch(_syn())
    assert route.call_count == 3


@respx.mock
def test_filter_cards_without_jobs_raises():
    card = '<article class="article"><h3>No link here</h3></article>'
    respx.get(SYN).mock(side_effect=lambda r: httpx.Response(
        200, text=f"<html>{card}</html>" if r.url.params["jobOffset"] == "0" else "<html></html>"))
    with pytest.raises(ValueError, match="unexpected Avature page"):
        _adapter().fetch(_syn())


@respx.mock
def test_filter_union_with_one_empty_filter():
    def side(request):
        if request.url.params["2784"] == "7192":
            return _page("synopsys_filter_empty.html")
        return _page(_ALL.get(request.url.params["jobOffset"], "empty.html"))
    route = respx.get(SYN).mock(side_effect=side)
    jobs = _adapter().fetch(_syn(avature_filter="2784=7189,2784=7192"))
    assert route.call_count == 7 and len(jobs) == 34
    assert [c.request.url.params["2784"] for c in route.calls] == ["7189"] * 6 + ["7192"]


@respx.mock
def test_filter_empty_page_with_placeholder_article_ends_after_one_request():
    def side(request):
        if request.url.params["2784"] == "7192":
            return _page("synopsys_filter_empty.html")
        return _page(_ALL.get(request.url.params["jobOffset"], "empty.html"))
    route = respx.get(SYN).mock(side_effect=side)
    jobs = _adapter().fetch(_syn(avature_filter="2784=7189,2784=7192"))
    assert route.call_count == 7 and len(jobs) == 34
    assert [c.request.url.params["jobOffset"] for c in route.calls[-2:]] == ["30", "0"]


@respx.mock
def test_filter_linkless_card_does_not_end_paging():
    # page 30 holds 5 cards, one (id 19632) with no title or job link; no total, so only the offset moves
    text = (FIX / "synopsys_filter_30.html").read_text().replace(" of 35 results", "")
    route = respx.get(SYN).mock(side_effect=lambda r: httpx.Response(200, text=text) if r.url.params["jobOffset"] == "0"
                                else _page("synopsys_filter_6.html"))
    jobs = _adapter().fetch(_syn())
    assert [c.request.url.params["jobOffset"] for c in route.calls[:2]] == ["0", "5"]
    assert "19632" not in {j.external_id for j in jobs} and len(jobs) > 4


@respx.mock
def test_filter_merges_by_posting_id():
    _by_offset({"0": "synopsys_filter_0.html"})
    jobs = _adapter().fetch(_syn(avature_filter="2784=7189,2784=7192"))
    assert len(jobs) == 6  # same cards from both filters, one per id


@respx.mock
def test_filter_all_empty_raises():
    route = respx.get(SYN).mock(return_value=_page("synopsys_filter_empty.html"))
    with pytest.raises(ValueError, match="no cards"):
        _adapter().fetch(_syn(avature_filter="2784=7189,2784=7192"))
    assert route.call_count == 2


@respx.mock
def test_filter_job_matches_term_path():
    _by_offset({"0": "synopsys_filter_0.html", "6": "synopsys_filter_6.html"})
    f = next(j for j in _adapter().fetch(_syn()) if j.external_id == "19350")
    respx.clear()
    respx.get(SYN).mock(return_value=_page("synopsys_term.html"))
    plain = CompanyConfig(name="Synopsys", ats="avature", host="synopsys.avature.net")
    t = next(j for j in _adapter().fetch(plain) if j.external_id == "19350")
    assert f == t and f.uid == "avature:Synopsys:19350"


@respx.mock
def test_no_filter_still_uses_term_searches():
    route = respx.get(SYN).mock(return_value=_page("empty.html"))
    _adapter().fetch(CompanyConfig(name="Synopsys", ats="avature", host="synopsys.avature.net"))
    assert [c.request.url.params["search"] for c in route.calls] == list(avature.TERMS)
