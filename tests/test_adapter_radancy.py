from pathlib import Path

import httpx
import pytest
import respx

from jobhunt.adapters import base, radancy
from jobhunt.adapters.radancy import RadancyAdapter
from jobhunt.models import CompanyConfig

FIX = Path(__file__).parent / "fixtures" / "radancy"
BASE = "https://jobs.example.com"
CO = CompanyConfig(name="Acme", ats="radancy", host="jobs.example.com")
SITEMAP = (FIX / "sitemap.xml").read_text()
JOB_HTML = (FIX / "job.html").read_text()
J1003 = BASE + "/job/mountain-view/summer-2027-software-engineer-intern/111/1003"
J1002 = BASE + "/job/toronto/software-engineer-co-op/111/1002"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(radancy, "DETAIL_DELAY", 0)


def run():
    return RadancyAdapter(client=httpx.Client()).fetch(CO)


@respx.mock
def test_filters_interns_dedupes_and_parses_details():
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(200, text=SITEMAP))
    respx.get(J1003).mock(return_value=httpx.Response(200, text=JOB_HTML))
    respx.get(J1002).mock(return_value=httpx.Response(200, text="<html></html>"))  # no JSON-LD
    jobs = run()
    # internal-audit (not intern) and staff-engineer dropped; 1002 deduped; newest id first
    assert [j.external_id for j in jobs] == ["1003", "1002"]
    a, b = jobs
    assert a.title == "Summer 2027: Software Engineer Intern"
    assert a.location == "Mountain View, California, United States"
    assert a.description == "Build things" and a.posted_at.year == 2026
    assert a.url == J1003 and a.uid == "radancy:Acme:1003"
    # slug fallback when the page has no JSON-LD
    assert b.title == "Software Engineer Co Op" and b.location == "Toronto"


@respx.mock
def test_detail_cap(monkeypatch):
    monkeypatch.setattr(radancy, "MAX_DETAILS", 1)
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(200, text=SITEMAP))
    d = respx.get(J1003).mock(return_value=httpx.Response(200, text=JOB_HTML))
    other = respx.get(J1002).mock(return_value=httpx.Response(200, text=JOB_HTML))
    jobs = run()
    assert d.call_count == 1 and other.call_count == 0
    assert len(jobs) == 2 and jobs[1].title == "Software Engineer Co Op"


@respx.mock
def test_empty_board():
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(
        200, text='<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></urlset>'))
    assert run() == []


@respx.mock
def test_http_error_propagates():
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        run()


def test_requires_host():
    with pytest.raises(ValueError):
        RadancyAdapter(client=httpx.Client()).fetch(CompanyConfig(name="X", ats="radancy"))


@respx.mock
def test_sitemap_without_job_urls_raises():
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(
        200, text='<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://jobs.example.com/x</loc></url></urlset>'))
    with pytest.raises(ValueError, match="no /job/"):
        run()


@respx.mock
def test_sitemap_index_without_job_urls_raises():
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(
        200, text='<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>https://jobs.example.com/sitemap-1.xml</loc></sitemap></sitemapindex>'))
    with pytest.raises(ValueError, match="no /job/"):
        run()


@respx.mock
def test_raw_control_characters_in_json_ld():
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(200, text=SITEMAP))
    respx.get(J1003).mock(return_value=httpx.Response(200, text=JOB_HTML.replace("<p>Build ", "<p>Build\t")))
    respx.get(J1002).mock(return_value=httpx.Response(200, text="<html></html>"))
    assert run()[0].description == "Build things"


@pytest.mark.parametrize("status", [404, 410])
@respx.mock
def test_gone_posting_skips_only_itself(status):
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(200, text=SITEMAP))
    respx.get(J1003).mock(return_value=httpx.Response(status))
    respx.get(J1002).mock(return_value=httpx.Response(200, text=JOB_HTML))
    [job] = run()
    assert job.external_id == "1002" and job.description == "Build things"


@pytest.mark.parametrize("response", [
    httpx.Response(403), httpx.Response(429, headers={"Retry-After": "0"}),
    httpx.Response(404, headers={"cf-mitigated": "challenge"}),
])
@respx.mock
def test_refusal_stops_detail_fetches_and_stores_no_bare_city(response):
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(200, text=SITEMAP))
    respx.get(J1003).mock(return_value=response)
    other = respx.get(J1002).mock(return_value=httpx.Response(200, text=JOB_HTML))
    with pytest.raises(httpx.HTTPStatusError) as err:
        run()
    assert err.value.partial == [] and other.call_count == 0


@pytest.mark.parametrize("response", [httpx.Response(202), httpx.ConnectError("down")])
@respx.mock
def test_one_failed_detail_leaves_only_that_posting_for_later(response, monkeypatch):
    monkeypatch.setattr(base.time, "sleep", lambda *a: None)
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(200, text=SITEMAP))
    route = respx.get(J1003)
    route.mock(side_effect=response) if isinstance(response, Exception) else route.mock(return_value=response)
    respx.get(J1002).mock(return_value=httpx.Response(200, text=JOB_HTML))
    assert [j.external_id for j in run()] == ["1002"]


def _many(n):
    locs = "".join(f"<url><loc>{BASE}/job/x/software-intern/1/{i}</loc></url>" for i in range(n))
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</urlset>'


def _details(statuses):
    respx.get(BASE + "/sitemap.xml").mock(return_value=httpx.Response(200, text=_many(len(statuses))))
    return respx.get(url__startswith=BASE + "/job/").mock(
        side_effect=[httpx.Response(s, text=JOB_HTML if s == 200 else "") for s in statuses])


@respx.mock
def test_three_failures_in_a_row_stop_and_keep_what_was_read():
    route = _details([200, 202, 202, 202, 200])
    with pytest.raises(httpx.HTTPStatusError) as err:
        run()
    assert route.call_count == 4 and [j.external_id for j in err.value.partial] == ["4"]


@respx.mock
def test_scattered_failures_do_not_stop():
    _details([202, 202, 200, 202, 202, 200])
    assert [j.external_id for j in run()] == ["3", "0"]


@respx.mock
def test_refusal_keeps_the_postings_past_the_detail_cap(monkeypatch):
    monkeypatch.setattr(radancy, "MAX_DETAILS", 2)
    _details([403, 200, 200])
    with pytest.raises(httpx.HTTPStatusError) as err:
        run()
    assert [j.external_id for j in err.value.partial] == ["0"]
