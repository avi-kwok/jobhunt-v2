from pathlib import Path

import httpx
import pytest
import respx

import jobhunt.adapters.lucidvision as lv
from jobhunt.adapters.base import BotChallenge
from jobhunt.models import CompanyConfig

PAGE = (Path(__file__).parent / "fixtures" / "lucidvision" / "careers.html").read_text()
URL = "https://thinklucid.com/careers/"
CO = CompanyConfig(name="LUCID Vision Labs", ats="lucidvision", host="thinklucid.com")


def run(page=PAGE, status=200):
    respx.get(URL).mock(return_value=httpx.Response(status, text=page))
    return lv.LucidVisionAdapter(httpx.Client()).fetch(CO)


@respx.mock
def test_parse_panels():
    jobs = run()
    assert [j.external_id for j in jobs] == [
        "1796081792092-10616be9-fcd6", "gs-field-009", "gs-field-57", "gs-field-42", "gs-field-5",
    ]
    assert [j.location for j in jobs] == [
        "Burnaby, BC", "China", "Burnaby, BC", "Burnaby, BC", "Australia & New Zealand",
    ]
    j = jobs[3]
    assert j.title == "Firmware Engineer Co-Op/Internship - Burnaby, BC"
    assert j.url == "https://thinklucid.com/careers/#gs-field-42"
    assert j.source == "lucidvision" and j.company == "LUCID Vision Labs" and j.posted_at is None
    assert j.description.startswith("Job Title: Firmware Engineer Co-Op/Internship\nReports To:")
    assert "Stay Lucid" not in jobs[-1].description


@pytest.mark.parametrize("title,location", [
    ("Software Co-Op – Richmond BC", "Richmond BC"),
    ("Field Application Engineer – Tokyo", "Tokyo"),
    ("Software Intern", None),
    ("Software Intern - Summer 2027", None),
    ("Software Intern – Embedded Systems", None),
    ("Computer Vision Engineer, FPGA", None),
    ("Software Intern – Taiwan", "Taiwan"),
    ("Software Co-Op - India", "India"),
    ("Software Intern - Europe", "Europe"),
    ("Software Intern — Tokyo", "Tokyo"),
    ("Field Application Engineer (FAE) – Korea/Asia", "Korea/Asia"),
    ("Sales Engineer - Germany", "Germany"),
    ("Sales Engineer - APAC", "APAC"),
])
@respx.mock
def test_location_from_title(title, location):
    page = PAGE.replace("Firmware Engineer Co-Op/Internship - Burnaby, BC", title)
    assert run(page)[3].location == location


@respx.mock
def test_repeated_panel_listed_once():
    start = PAGE.index('<div class="vc_tta-panel" id="gs-field-5"')
    end = PAGE.index("<footer>")
    assert len(run(PAGE[:end] + PAGE[start:end] + PAGE[end:])) == 5


@pytest.mark.parametrize("page,message", [
    (PAGE.replace('id="gs-field-5"', 'id="gs-field-42"'), "two jobs"),
    (PAGE.replace(' id="gs-field-5"', ""), "without id or title"),
    (PAGE.replace("Firmware Engineer Co-Op/Internship - Burnaby, BC", ""), "without id or title"),
    (PAGE.replace('class="vc_tta-panel"', 'class="job"'), "no job panels"),
    (PAGE.replace("Current Positions", "Blog"), "not the careers page"),
    (PAGE[: PAGE.index("gs-field-42")], "cut off"),
    ("<html><body>Checking your browser</body></html>", "not the careers page"),
])
@respx.mock
def test_bad_page_raises(page, message):
    with pytest.raises(ValueError, match=message):
        run(page)


@respx.mock
def test_http_error_propagates():
    with pytest.raises(httpx.HTTPStatusError):
        run(status=404)


@respx.mock
def test_bot_challenge_after_one_request():
    route = respx.get(URL).mock(return_value=httpx.Response(403, headers={"cf-mitigated": "challenge"}))
    with pytest.raises(BotChallenge):
        lv.LucidVisionAdapter(httpx.Client()).fetch(CO)
    assert route.call_count == 1


def test_needs_host():
    with pytest.raises(ValueError, match="host"):
        lv.LucidVisionAdapter(httpx.Client()).fetch(CompanyConfig(name="x", ats="lucidvision"))


@respx.mock
def test_long_and_empty_descriptions():
    long = run(PAGE.replace("Reports To:", "Reports To:   \n\n " + "x" * 5000, 5))[3]
    assert len(long.description) == lv.DESCRIPTION_MAX_CHARS and "\n\n" not in long.description
    bare = '<html>Current Positions<div class="vc_tta-panel" id="a"><span class="vc_tta-title-text">Software\n  Intern</span></div></html>'
    job = run(bare)[0]
    assert job.title == "Software Intern" and job.description is None
