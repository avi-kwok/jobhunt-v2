from pathlib import Path

import httpx
import pytest
import respx

from jobhunt.adapters import base, oneqbit
from jobhunt.models import CompanyConfig

FIX = Path(__file__).parent / "fixtures" / "oneqbit"
LIST = "https://1qbit.com/careers/current-openings/"
SENIOR = LIST + "job-description-senior-infrastructure-developer/"
CO = CompanyConfig(name="1QBit", ats="oneqbit", host="1qbit.com")
LISTING = (FIX / "listing.html").read_text()
DETAIL = (FIX / "detail.html").read_text()


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    calls: list[float] = []
    monkeypatch.setattr(oneqbit.time, "sleep", calls.append)
    return calls


def mock(url, text):
    return respx.get(url).mock(return_value=httpx.Response(200, text=text))


def run():
    return oneqbit.OneQBitAdapter(httpx.Client()).fetch(CO)


@respx.mock
def test_parse_without_detail_fetch(sleeps):
    mock(LIST, LISTING)
    [j] = run()
    assert j.external_id == "job-description-senior-infrastructure-developer"
    assert j.title == "Senior Infrastructure Developer" and j.url == SENIOR
    assert j.location is None and j.posted_at is None and not sleeps
    assert len(respx.calls) == 1


@pytest.mark.parametrize("title", ["Software Developer Intern", "Stagiaire en logiciel", "Étudiant en informatique"])
@respx.mock
def test_intern_detail_after_crawl_delay(sleeps, title):
    mock(LIST, LISTING.replace(">Senior Infrastructure Developer</a>", f">{title}</a>"))
    mock(SENIOR, DETAIL)
    [j] = run()
    assert j.location == "Fully Remote within Canada"
    assert j.employment_type == "Full-time, Permanent" and "TopQAD" in j.description
    assert sleeps == [10.0]


@respx.mock
def test_detail_without_meta_line():
    mock(LIST, LISTING.replace(">Senior Infrastructure Developer</a>", ">Intern</a>"))
    mock(SENIOR, DETAIL.replace("1QBit |", "1QBit"))
    [j] = run()
    assert j.location is None and j.description


@respx.mock
def test_several_and_duplicate_links():
    extra = f'<a href="{SENIOR}">Again</a> <a href="/careers/current-openings/qa/">QA Developer</a>'
    mock(LIST, LISTING.replace("</b>", "</b>" + extra, 1))
    assert [j.title for j in run()] == ["Senior Infrastructure Developer", "QA Developer"]


@pytest.mark.parametrize("html", [
    "<html><body>Just a moment</body></html>",
    # no links left: there is no known empty-board message
    LISTING.replace(f'href="{SENIOR}"', ""),
    LISTING.replace("subpage-intro-paragraph", "other"),
    # an opening that links somewhere else must not be dropped
    LISTING.replace("</b>", '</b><a href="https://forms.gle/x">Intern</a>', 1),
])
@respx.mock
def test_changed_or_empty_page_raises(html):
    mock(LIST, html)
    with pytest.raises(ValueError):
        run()


@respx.mock
def test_http_error_propagates():
    respx.get(LIST).mock(return_value=httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        run()


@respx.mock
def test_bot_challenge_after_one_request():
    route = respx.get(LIST).mock(return_value=httpx.Response(403, headers={"cf-mitigated": "challenge"}))
    with pytest.raises(base.BotChallenge):
        run()
    assert route.call_count == 1


def test_needs_host():
    with pytest.raises(ValueError):
        oneqbit.OneQBitAdapter(httpx.Client()).fetch(CompanyConfig(name="x", ats="oneqbit"))


@respx.mock
def test_truncated_listing_raises():
    cut = LISTING.index(f'href="{SENIOR}"')
    mock(LIST, LISTING[: LISTING.index("</a>", cut) + 4])
    with pytest.raises(ValueError):
        run()


@respx.mock
def test_retries_back_off_by_the_crawl_delay(sleeps):
    respx.get(LIST).mock(return_value=httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):
        run()
    assert len(sleeps) == 2 and min(sleeps) >= 10


def with_links(*links):
    """The listing with extra (slug, title) postings in the openings section."""
    extra = "".join(f'<a href="/careers/current-openings/{s}/">{t}</a>' for s, t in links)
    return LISTING.replace("</b>", "</b>" + extra, 1)


def detail(slug, status=200):
    return respx.get(LIST + slug + "/").mock(return_value=httpx.Response(status, text=DETAIL))


@pytest.mark.parametrize("status", [404, 410])
@respx.mock
def test_stale_intern_link_drops_only_that_posting(status):
    mock(LIST, with_links(("gone", "Intern"), ("here", "QA Intern")))
    detail("gone", status)
    detail("here")
    assert [j.title for j in run()] == ["Senior Infrastructure Developer", "QA Intern"]


@pytest.mark.parametrize("response", [
    httpx.Response(500), httpx.Response(404, headers={"cf-mitigated": "challenge"}),
])
@respx.mock
def test_other_detail_failures_still_raise(response):
    mock(LIST, with_links(("x", "Intern")))
    respx.get(LIST + "x/").mock(return_value=response)
    with pytest.raises(httpx.HTTPStatusError):
        run()


@pytest.mark.parametrize("link", [
    "<a href='/careers/current-openings/qa/'>QA Intern</a>",
    "<a href=/careers/current-openings/qa/>QA Intern</a>",
])
@respx.mock
def test_unreadable_link_in_openings_raises(link):
    mock(LIST, LISTING.replace("</b>", "</b>" + link, 1))
    with pytest.raises(ValueError):
        run()


@pytest.mark.parametrize("title", [
    "Software Developer Co op", "Software Developer Coop", "Campus Software Developer",
    "Werkstudent Software", "Stage en logiciel",
])
@respx.mock
def test_every_intern_wording_gets_a_detail_fetch(title):
    mock(LIST, with_links(("x", title)))
    detail("x")
    assert run()[-1].location == "Fully Remote within Canada"


@respx.mock
def test_detail_cap_raises_and_keeps_only_located_postings():
    mock(LIST, with_links(*((f"i{n}", f"Intern {n}") for n in range(12))))
    respx.get(url__startswith=LIST + "i").mock(return_value=httpx.Response(200, text=DETAIL))
    with pytest.raises(ValueError, match="cap") as exc:
        run()
    assert len(respx.calls) == 1 + oneqbit.MAX_DETAILS
    assert len(exc.value.partial) == oneqbit.MAX_DETAILS + 1
    assert all(j.location for j in exc.value.partial if j.title.startswith("Intern"))


@respx.mock
def test_links_after_the_openings_section_are_not_checked():
    html = LISTING.replace('<div class="et_pb_row et_pb_row_3',
                           '<a href="https://example.com/x">About</a><div class="et_pb_row et_pb_row_3')
    assert html != LISTING
    mock(LIST, html)
    assert len(run()) == 1


@respx.mock
def test_openings_section_without_links_is_an_empty_board():
    start = LISTING.index("<a href=\"" + SENIOR)
    html = LISTING[:start] + LISTING[LISTING.index("</a>", start) + 4:]
    mock(LIST, html)
    assert run() == [] and len(respx.calls) == 1
