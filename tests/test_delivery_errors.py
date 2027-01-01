"""Which Discord failures count against a subscriber, and rejected embeds."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from conftest import hook_url, make_sub

from jobhunt import db, pipeline
from jobhunt.classify import Classification
from jobhunt.models import Job
from jobhunt.notifier import alert_embed

URL = hook_url(1)
LATER = datetime.now(timezone.utc) + timedelta(days=2)


def candidates(conn, n=3):
    jobs = [Job(source="x", company="Acme", external_id=str(i), title=f"SWE Intern {i}", url=f"https://x.example/{i}")
            for i in range(n)]
    db.insert_new_postings(conn, jobs)
    return [pipeline.Candidate(j, Classification(eligible=True, level="internship")) for j in jobs]


def deliver(conn, sid, cands, log=lambda m: None):
    return pipeline.deliver(conn, db.get_subscriber(conn, sid), cands, log=log)


@pytest.mark.parametrize("answer", [429, 500, 502, 503, httpx.ConnectError("x"), httpx.ReadTimeout("x")])
@respx.mock
def test_outages_never_disable(conn, answer):
    sid, cands = make_sub(conn), candidates(conn)
    route = respx.post(URL)
    route.mock(side_effect=answer if isinstance(answer, Exception) else [httpx.Response(answer)] * 7)
    for _ in range(7):
        res = deliver(conn, sid, cands)
        assert res.failed == 3 and not res.disabled
    s = db.get_subscriber(conn, sid)
    assert s.status == "active" and s.fail_count == 0
    route.mock(side_effect=None, return_value=httpx.Response(204))
    assert deliver(conn, sid, cands).sent == 3


@pytest.mark.parametrize("status", [401, 404])
@respx.mock
def test_gone_webhook_disables(conn, status):
    sid = make_sub(conn)
    respx.post(URL).respond(status)
    assert deliver(conn, sid, candidates(conn)).disabled


@respx.mock
def test_other_client_error_still_counts(conn):
    sid, cands = make_sub(conn), candidates(conn)
    respx.post(URL).respond(403)
    for _ in range(5):
        deliver(conn, sid, cands)
    assert db.get_subscriber(conn, sid).status == "disabled"


def reject(bad: set[str], other=204):
    def answer(request):
        titles = [e["title"] for e in json.loads(request.content)["embeds"]]
        return httpx.Response(400 if any(t.endswith(tuple(bad)) for t in titles) else other)

    return answer


@respx.mock
def test_rejected_embed_is_marked_done_and_the_rest_sent(conn):
    sid, cands = make_sub(conn), candidates(conn, 12)
    route = respx.post(URL).mock(side_effect=reject({"SWE Intern 1"}))
    logged: list[str] = []
    res = deliver(conn, sid, cands, log=logged.append)
    assert (res.sent, res.failed, res.disabled) == (11, 0, False)
    assert route.call_count == 1 + 10 + 1
    assert db.blocked_uids(conn, sid, now=LATER) == {c.job.uid for c in cands}
    assert any("x:Acme:1" in line and "400" in line for line in logged)
    assert conn.execute("SELECT COUNT(*) FROM deliveries WHERE sent_at IS NOT NULL").fetchone()[0] == 11
    assert db.get_subscriber(conn, sid).fail_count == 0


@respx.mock
def test_single_rejected_embed_is_done(conn):
    sid, cands = make_sub(conn), candidates(conn, 1)
    respx.post(URL).respond(400)
    assert deliver(conn, sid, cands).failed == 0
    assert db.blocked_uids(conn, sid, now=LATER) == {cands[0].job.uid}


@respx.mock
def test_every_embed_rejected_keeps_them_all_for_later(conn):
    """A webhook that refuses all messages is not a bad posting."""
    sid, cands = make_sub(conn), candidates(conn, 3)
    respx.post(URL).respond(400)
    res = deliver(conn, sid, cands)
    assert (res.sent, res.failed) == (0, 3)
    assert db.blocked_uids(conn, sid) == set() and db.get_subscriber(conn, sid).fail_count == 1


@respx.mock
def test_outage_while_sending_one_by_one(conn):
    sid, cands = make_sub(conn), candidates(conn, 3)
    respx.post(URL).mock(side_effect=[httpx.Response(400), httpx.Response(204), httpx.Response(429)])
    res = deliver(conn, sid, cands)
    assert (res.sent, res.failed) == (1, 2)
    assert db.blocked_uids(conn, sid) == {cands[0].job.uid}
    assert db.get_subscriber(conn, sid).fail_count == 0


def test_title_markdown_is_escaped():
    job = Job(source="x", company="A", external_id="1", title="[x](y) **Intern**", url="u")
    assert alert_embed(job, [], None, [])["title"].endswith(r"\[x\]\(y\) \*\*Intern\*\*")
