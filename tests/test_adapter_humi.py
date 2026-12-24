import time
from pathlib import Path

import httpx
import pytest
import respx

from jobhunt.adapters import base
from jobhunt.adapters.humi import HumiAdapter
from jobhunt.models import CompanyConfig

FIX = Path(__file__).parent / "fixtures" / "humi"
URL = "https://ex.applytojobs.ca/"
CO = CompanyConfig(name="Ex", ats="humi", host="ex.applytojobs.ca")


def fixture(name):
    return (FIX / name).read_text()


def run(html=None):
    if html is not None:
        respx.get(URL).mock(return_value=httpx.Response(200, text=html))
    return HumiAdapter(httpx.Client()).fetch(CO)


@respx.mock
def test_parse_categories():
    jobs = run(fixture("board.html"))
    assert len(jobs) == 4 and len({j.department for j in jobs}) == 2
    j = jobs[0]
    assert j.external_id == "53134" and j.source == "humi"
    assert j.title == "Youth Experience Coordinator (Tampa)"
    assert j.location == "Tampa, Florida, United States"
    assert j.department == "Florida Summer Camp Staff" and j.employment_type == "internship"
    assert j.url == "https://ex.applytojobs.ca/florida+summer+camp+staff/53134"
    assert j.posted_at.date().isoformat() == "2026-12-21"


@respx.mock
def test_remote_badge():
    [j] = run(fixture("remote.html"))
    assert j.location == "Toronto, Ontario, Canada (Remote)"
    assert j.employment_type == "full-time" and j.department == "Engineering"


@respx.mock
def test_duplicate_row_kept_once():
    html = fixture("remote.html")
    row = html[html.index('<article class="job-posting'):]
    row = row[: row.index("</article>") + 10]
    html = html.replace(row, row + row).replace("1 Job Posting", "2 Job Postings")
    assert [j.external_id for j in run(html)] == ["53016"]


@respx.mock
def test_missing_location_and_date():
    html = fixture("remote.html").replace("Toronto, Ontario, Canada", "").replace("December 15, 2026", "")
    [j] = run(html)
    assert j.location == "(Remote)" and j.posted_at is None and j.employment_type == "full-time"


@respx.mock
def test_empty_board():
    assert run(fixture("empty.html")) == []


@pytest.mark.parametrize("html", [
    "<html><body>Checking your browser</body></html>",
    # rows renamed: the declared count no longer matches
    (FIX / "board.html").read_text().replace('class="job-posting', 'class="opening'),
    # fewer rows than declared
    (FIX / "board.html").read_text().replace("2 Job Postings", "3 Job Postings", 1),
    (FIX / "remote.html").read_text().replace('href="/engineering/53016"', 'href="/engineering/senior"'),
])
@respx.mock
def test_changed_layout_raises(html):
    with pytest.raises(ValueError):
        run(html)


@respx.mock
def test_http_error_propagates():
    respx.get(URL).mock(return_value=httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        run()


@respx.mock
def test_bot_challenge_after_one_request():
    route = respx.get(URL).mock(return_value=httpx.Response(403, headers={"cf-mitigated": "challenge"}))
    with pytest.raises(base.BotChallenge):
        run()
    assert route.call_count == 1


def test_needs_host():
    with pytest.raises(ValueError):
        HumiAdapter(httpx.Client()).fetch(CompanyConfig(name="x", ats="humi"))


@pytest.mark.parametrize("html", [
    # page cut at a category boundary: the remaining counts still add up
    (FIX / "board.html").read_text().split('<h1 class="category-header')[0]
    + '<h1 class="category-header' + (FIX / "board.html").read_text().split('<h1 class="category-header')[1],
    # meta-line separator changed
    (FIX / "board.html").read_text().replace(" .", " ·"),
])
@respx.mock
def test_truncated_page_or_new_separator_raises(html):
    with pytest.raises(ValueError):
        run(html)


BOARD = (FIX / "board.html").read_text()
TITLE = "Youth Experience Coordinator (Tampa)"
HREF = 'href="/florida+summer+camp+staff/53134">Youth'


@pytest.mark.parametrize("html", [
    BOARD.replace('<a class="text-lg', '<a class="[&>span]:underline text-lg'),
    BOARD.replace('<a class="text-lg', '<a title="Apply -> now" class="text-lg'),
    BOARD.replace('href="/florida+summer+camp+staff/53134">Youth',
                  "href='/florida+summer+camp+staff/53134'>Youth"),
    BOARD.replace('53134">Youth', '53134/">Youth'),
    BOARD.replace(f">{TITLE}</a>", "> </a>"),
    BOARD.replace("2 Job Postings", "1 Job Posting", 1),
    BOARD.replace('53133"', '53134"'),  # two different titles under one id
])
@respx.mock
def test_bad_row_raises(html):
    assert html != BOARD
    with pytest.raises(ValueError):
        run(html)


@respx.mock
def test_count_phrase_in_a_title_is_not_a_category_count():
    jobs = run(BOARD.replace(TITLE, "Coordinator for 5 Job Postings"))
    assert jobs[0].title == "Coordinator for 5 Job Postings" and len(jobs) == 4


@respx.mock
def test_entities_are_decoded_and_html_is_requested():
    jobs = run(BOARD.replace(HREF, 'href="/florida&amp;camp/53134">Youth').replace(
        TITLE, "R&amp;D Intern"))
    assert jobs[0].title == "R&D Intern"
    assert jobs[0].url == "https://ex.applytojobs.ca/florida&camp/53134"
    assert respx.calls[0].request.headers["accept"] == "text/html"


@respx.mock
def test_long_digit_run_is_parsed_quickly():
    start = time.monotonic()
    with pytest.raises(ValueError):
        run("1" * 100_000 + "</html>")
    assert time.monotonic() - start < 2
