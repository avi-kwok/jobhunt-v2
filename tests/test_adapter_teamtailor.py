import re
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx

from jobhunt.adapters import base, teamtailor
from jobhunt.adapters.teamtailor import TeamtailorAdapter
from jobhunt.models import CompanyConfig

HOST = "vention.na.teamtailor.com"
URL = f"https://{HOST}/jobs.rss"
CO = CompanyConfig(name="Vention", ats="teamtailor", host=HOST)
FIXTURES = Path(__file__).parent / "fixtures" / "teamtailor"
FEED = (FIXTURES / "feed.rss").read_text(encoding="utf-8")
EMPTY = (FIXTURES / "empty.rss").read_text(encoding="utf-8")
ITEMS = re.findall(r"<item>.*?</item>", FEED, re.S)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(teamtailor.time, "sleep", lambda s: None)


def feed(*items):
    return EMPTY.replace("</channel>", "".join(items) + "</channel>")


def serve(*pages):
    """One response per request, in order."""
    return respx.get(url__startswith=URL).mock(
        side_effect=[httpx.Response(200, text=p) for p in pages])


def run(company=CO):
    return TeamtailorAdapter(client=httpx.Client()).fetch(company)


@respx.mock
def test_parse():
    serve(FEED, EMPTY)
    jobs = run()
    assert [j.external_id for j in jobs][:2] == ["762528", "664946"]
    assert len(jobs) == 3
    j = jobs[0]
    assert j.uid == "teamtailor:Vention:762528"
    assert j.title == "Deployment Specialist / Spécialiste en déploiement"
    assert j.url == f"https://{HOST}/jobs/762528-deployment-specialist-specialiste-en-deploiement"
    assert j.location == "Montreal, Canada"
    assert j.department == "Client Engineering"
    assert j.description == "Company Description"
    assert j.posted_at.year == 2026 and j.posted_at.utcoffset() == timedelta(hours=-5)
    assert jobs[1].location == "Detroit, United States | Montréal, Canada"


@respx.mock
def test_pages_by_rows_returned_and_dedupes():
    route = serve(feed(*ITEMS[:2]), feed(*ITEMS[1:]), EMPTY)
    assert len(run()) == 3
    assert [c.request.url.params["offset"] for c in route.calls] == ["0", "2", "4"]


@respx.mock
def test_repeated_page_raises():
    serve(FEED, FEED)
    with pytest.raises(ValueError, match="repeats"):
        run()


@respx.mock
def test_page_cap_raises(monkeypatch):
    monkeypatch.setattr(teamtailor, "MAX_PAGES", 2)
    serve(feed(ITEMS[0]), feed(ITEMS[1]))
    with pytest.raises(ValueError, match="exceeds"):
        run()


@respx.mock
def test_missing_optional_fields_and_remote():
    bare = f"<item><title>Stagiaire</title><link>https://{HOST}/jobs/1-stage</link></item>"
    remote = bare.replace("jobs/1-", "jobs/2-").replace(
        "</item>", "<remoteStatus>fully</remoteStatus></item>")
    serve(feed(bare, remote, ITEMS[0]), EMPTY)
    first, second, _ = run()
    assert (first.location, first.department, first.description, first.posted_at) == (None,) * 4
    assert second.location == "Remote"


@respx.mock
def test_empty_feed():
    route = serve(EMPTY)
    assert run() == []
    assert route.call_count == 1


@pytest.mark.parametrize("body", [
    "<html><body>Just a moment</body></html>",
    "not xml <",
    "<rss version='2.0'/>",
    feed("<item><title>x</title><link>https://example.com/about</link></item>"),
    feed(f"<item><link>https://{HOST}/jobs/1-x</link></item>"),
])
@respx.mock
def test_changed_layout_raises(body):
    serve(body)
    with pytest.raises(ValueError):
        run()


@respx.mock
def test_http_error_propagates_from_later_page():
    respx.get(url__startswith=URL).mock(
        side_effect=[httpx.Response(200, text=FEED), httpx.Response(404)])
    with pytest.raises(httpx.HTTPStatusError):
        run()


@respx.mock
def test_bot_challenge_propagates_after_one_request():
    route = respx.get(url__startswith=URL).mock(
        return_value=httpx.Response(403, headers={"cf-mitigated": "challenge"}))
    with pytest.raises(base.BotChallenge):
        run()
    assert route.call_count == 1


def test_needs_host():
    with pytest.raises(ValueError, match="host"):
        run(CompanyConfig(name="Vention", ats="teamtailor"))


def item(n, inner=""):
    return f"<item><title>Intern</title><link>https://{HOST}/jobs/{n}-x</link>{inner}</item>"


def places(*cities):
    return "<tt:locations>" + "".join(
        f"<tt:location>{c}<tt:country>Canada</tt:country></tt:location>" for c in cities
    ) + "</tt:locations>"


@respx.mock
def test_job_published_between_pages_does_not_fail_the_board():
    serve(FEED, feed(ITEMS[-1]), EMPTY)
    assert len(run()) == 3


@respx.mock
def test_waits_between_pages(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(teamtailor.time, "sleep", waits.append)
    serve(FEED, EMPTY)
    run()
    assert waits == [teamtailor.PAGE_DELAY]


@respx.mock
def test_remote_with_places_name_fallback_and_accented_duplicates():
    remote = item(1, places("<tt:city>Montreal</tt:city>", "<tt:city>Montréal</tt:city>")
                  + "<remoteStatus>fully</remoteStatus>")
    named = item(2, places("<tt:name>Lachine office</tt:name>"))
    serve(feed(remote, named), EMPTY)
    assert [j.location for j in run()] == ["Montreal, Canada (Remote)", "Lachine office, Canada"]


@pytest.mark.parametrize("body", [
    "<feed><channel/></feed>",
    FEED.replace("https://teamtailor.com/locations", "https://teamtailor.com/locations/v2"),
])
@respx.mock
def test_wrong_root_or_namespace_raises(body):
    serve(body, EMPTY)
    with pytest.raises(ValueError):
        run()


@respx.mock
def test_two_jobs_sharing_an_id_raise():
    serve(feed(item(1, places()), item(1).replace("1-x", "1-y")), EMPTY)
    with pytest.raises(ValueError, match="share"):
        run()
