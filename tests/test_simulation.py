"""14 days of half-hourly scans: late dates, a new board, an emptied board, an outage and a retag.

Every posting the subscriber should get arrives once, on the first scan that could see it; nothing else
arrives."""

from __future__ import annotations

import json
from collections import Counter
from datetime import timedelta

import httpx
import respx
from conftest import hook_url, make_sub
from test_late_and_boards import T0, BoardAdapter, _boards, cfg, job  # noqa: F401 - fixtures

from jobhunt import pipeline
from jobhunt.classify import RULES_VERSION, Classification
from jobhunt import db
from jobhunt.models import CompanyConfig

STEP = timedelta(hours=4)
DAY = timedelta(days=1)


@respx.mock
def test_two_weeks_of_scans(cfg, conn):
    sent: list[str] = []
    outage = {"discord": False}

    def discord(request):
        if outage["discord"]:
            return httpx.Response(503)
        sent.extend(e["url"].split("/", 3)[3] for e in json.loads(request.content)["embeds"])
        return httpx.Response(204)

    respx.post(hook_url(1)).mock(side_effect=discord)
    sid = make_sub(conn, 1, activated_at=T0 - DAY)
    cfg.companies = [CompanyConfig(name=n, ats="board", slug=n) for n in ("Old", "Quiet", "Empties", "Flaky")]
    due: dict[str, object] = {}  # path -> when it should arrive
    open_: dict[str, list] = {c.name: [] for c in cfg.companies}

    def post(company, i, now, age=None, alert=True, **kw):
        open_[company].append(job(i, company=company, posted=None if age is None else now - age, **kw))
        if alert:
            due[f"{company}/{i}"] = now

    for i in range(20):  # backlog at the first scan: silent
        post("Old", i, T0, age=(i + 2) * DAY, alert=False)
        post("Flaky", i, T0, alert=False)
    post("Empties", 0, T0, age=5 * DAY, alert=False)

    for step in range(14 * 6):
        now = T0 + step * STEP
        day, first = divmod(step, 6)
        BoardAdapter.DOWN = {"Flaky"} if 4 <= day < 7 else set()
        outage["discord"] = step in (48, 49)
        if first == 0 and day:
            post("Old", 100 + day, now, age=(day % 13) * DAY + timedelta(hours=3))  # late-dated
            post("Old", 200 + day, now, age=20 * DAY, alert=False)  # too old
        if step == 13:
            post("Quiet", 1, now, age=4 * DAY)  # first ever posting of a board that read empty
            post("Quiet", 2, now)
        if step == 20:
            open_["Empties"] = []
        if step == 40:
            post("Empties", 1, now, age=6 * DAY)
            open_["Empties"].append(job(0, company="Empties", posted=T0 - 5 * DAY))  # back again
        if day == 5 and first == 0:
            post("Flaky", 300, now, alert=False)
            due["Flaky/300"] = T0 + 7 * 6 * STEP  # the first scan after the outage
        if step == 30:
            cfg.companies = [*cfg.companies, CompanyConfig(name="New", ats="board", slug="new")]
            open_["New"] = []
            for i in range(50):
                post("New", i, now, age=(i % 10 + 2) * DAY, alert=False)
            post("New", 99, now, age=timedelta(hours=1))
        if step == 60:  # a release with new rules finds rows rejected for location
            for i, seen in ((900, now - timedelta(hours=10)), (901, now - 5 * DAY)):
                stored = job(i, company="Old", location="Plano")
                db.insert_new_postings(conn, [stored], seen_at=db.to_iso(seen))
                db.upsert_tags(conn, stored.uid, Classification(
                    eligible=False, reject_reason="outside CA/US", level="internship",
                    rules_version=RULES_VERSION - 1))
                open_["Old"].append(stored)
            due["Old/900"] = now

        BoardAdapter.JOBS = {k: list(v) for k, v in open_.items()}
        new = pipeline.ingest(cfg, conn, [], cfg.companies, now=now)
        pipeline.classify_new(cfg, conn, new)
        pipeline.retag_recent(cfg, conn, now=now)
        before = len(sent)
        for s, cands in pipeline.match_subscribers(cfg, conn).items():
            pipeline.deliver(conn, db.get_subscriber(conn, s), cands, log=lambda m: None)
        arrived = set(sent[before:])
        if not outage["discord"]:
            expected = {p for p, when in due.items() if when <= now and p not in sent[:before]}
            assert arrived == expected, f"scan {step}"

    assert Counter(sent) == Counter(due.keys()), "each once, none lost, none extra"
    assert db.get_subscriber(conn, sid).status == "active" and len(due) == 19
