"""Late-dated postings, boards read OK but empty, and retagging after a rules change."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from conftest import make_sub

from jobhunt import db, pipeline
from jobhunt.adapters.base import Adapter, register
from jobhunt.classify import RULES_VERSION, Classification
from jobhunt.config import load_config
from jobhunt.models import CompanyConfig, Job, PolitenessConfig

T0 = datetime(2026, 11, 1, 12, 30, tzinfo=timezone.utc)
DAY = timedelta(days=1)


@register
class BoardAdapter(Adapter):
    ats = "board"
    JOBS: dict[str, list[Job]] = {}
    DOWN: set[str] = set()

    def fetch(self, company):
        if company.name in BoardAdapter.DOWN:
            raise ValueError("down")
        return list(BoardAdapter.JOBS.get(company.name, []))


@pytest.fixture(autouse=True)
def _boards():
    BoardAdapter.JOBS, BoardAdapter.DOWN = {}, set()
    yield


@pytest.fixture
def cfg():
    from pathlib import Path

    c = load_config(Path("config.yaml"), resolved_path=Path("/nonexistent.yaml"))
    c.companies = [CompanyConfig(name="Acme", ats="board", slug="acme")]
    c.politeness = PolitenessConfig(enabled=False)
    return c


def job(i, company="Acme", posted=None, location="Toronto, ON", title=None, **kw):
    return Job(source="board", company=company, external_id=str(i), title=title or f"Software Engineer Intern {i}",
               url=f"https://jobs.example/{company}/{i}", location=location, posted_at=posted, **kw)


def scan(cfg, conn, now) -> list[str]:
    new = pipeline.ingest(cfg, conn, [], cfg.companies, now=now)
    return [j.external_id for j in new]


def reason(conn, i, company="Acme"):
    return conn.execute("SELECT reject_reason FROM posting_tags WHERE uid = ?",
                        (f"board:{company}:{i}",)).fetchone()[0]


# ---- 14 day window ----------------------------------------------------------


@pytest.mark.parametrize("age,alerts", [
    (timedelta(hours=40), True), (13 * DAY + timedelta(hours=23), True), (14 * DAY + timedelta(minutes=1), False),
])
def test_known_board_alerts_postings_up_to_14_days_old(cfg, conn, age, alerts):
    BoardAdapter.JOBS["Acme"] = [job(0, posted=T0)]
    scan(cfg, conn, T0)
    BoardAdapter.JOBS["Acme"].append(job(1, posted=T0 + DAY - age))
    assert scan(cfg, conn, T0 + DAY) == (["1"] if alerts else [])
    if not alerts:
        assert reason(conn, 1) == pipeline.STALE_REASON


def test_new_board_stays_silent_inside_the_window(cfg, conn):
    BoardAdapter.JOBS["Acme"] = [job(1, posted=T0 - 2 * DAY), job(2), job(3, posted=T0 - 30 * DAY),
                                 job(4, posted=T0 - timedelta(hours=2))]
    assert scan(cfg, conn, T0) == ["4"]
    assert reason(conn, 1) == reason(conn, 2) == pipeline.FIRST_SCAN_REASON
    assert reason(conn, 3) == pipeline.STALE_REASON
    assert scan(cfg, conn, T0 + DAY) == []


def test_untagged_posting_uses_the_same_window(cfg, conn):
    old, recent = job(1, posted=T0 - 15 * DAY), job(2, posted=T0 - 10 * DAY)
    db.insert_new_postings(conn, [old, recent], seen_at=db.to_iso(T0 - timedelta(hours=2)))
    pipeline.classify_untagged(cfg, conn, now=T0)
    assert reason(conn, 1) == pipeline.STALE_REASON and reason(conn, 2) is None


# ---- boards read OK but empty ----------------------------------------------


def test_board_read_empty_then_alerts_its_first_posting(cfg, conn):
    assert scan(cfg, conn, T0) == []
    BoardAdapter.JOBS["Acme"] = [job(1), job(2, posted=T0 - 3 * DAY)]
    assert scan(cfg, conn, T0 + DAY) == ["1", "2"]


def test_failed_read_does_not_make_a_board_known(cfg, conn):
    BoardAdapter.DOWN = {"Acme"}
    scan(cfg, conn, T0)
    BoardAdapter.DOWN = set()
    BoardAdapter.JOBS["Acme"] = [job(1)]
    assert scan(cfg, conn, T0 + DAY) == []


@pytest.mark.parametrize("change", [{"slug": "acme2"}, {"host": "x.example"}, {"tenant": "t"}, {"wd": "wd5"}, {"site": "s"}])
def test_changed_endpoint_is_a_new_board(cfg, conn, change):
    scan(cfg, conn, T0)
    cfg.companies = [cfg.companies[0].model_copy(update=change)]
    BoardAdapter.JOBS["Acme"] = [job(1)]
    assert scan(cfg, conn, T0 + DAY) == []


def test_lost_read_record_stays_silent(cfg, conn):
    scan(cfg, conn, T0)
    conn.execute("DELETE FROM meta")
    conn.commit()
    BoardAdapter.JOBS["Acme"] = [job(1)]
    assert scan(cfg, conn, T0 + DAY) == []


def test_listed_names_are_recorded_one_by_one(cfg, conn):
    """One source that serves many companies (the Simplify fallback): a name added later is a new board."""
    cfg.companies = [CompanyConfig(name="Feed", ats="board", simplify_companies=["Acme"])]
    scan(cfg, conn, T0)
    cfg.companies = [CompanyConfig(name="Feed", ats="board", simplify_companies=["Acme", "Beta"])]
    BoardAdapter.JOBS["Feed"] = [job(1), job(2, company="Beta")]
    assert scan(cfg, conn, T0 + DAY) == ["1"]


def test_new_workday_extra_site_is_still_gated(cfg, conn):
    class Workday(Adapter):
        def fetch(self, company):
            return list(BoardAdapter.JOBS.get(company.name, []))

    cfg.companies = [CompanyConfig(name="Acme", ats="board", tenant="acme", wd="wd1", site="main",
                                   workday_extra_sites=["campus"])]
    scan(cfg, conn, T0)

    def wd(i, site):
        return Job(source="workday", company="Acme", external_id=str(i), title="Software Engineer Intern",
                   url=f"https://acme.wd1.myworkdayjobs.com/{site}/job/x/y_{i}", location="Toronto, ON")

    BoardAdapter.JOBS["Acme"] = [wd(1, "main"), wd(2, "campus")]
    assert scan(cfg, conn, T0 + DAY) == ["1"]


# ---- retag after a rules change --------------------------------------------


def old_reject(conn, i, seen, why="outside CA/US", version=RULES_VERSION - 1, location="Plano"):
    j = job(i, location=location)
    db.insert_new_postings(conn, [j], seen_at=db.to_iso(seen))
    db.upsert_tags(conn, j.uid, Classification(eligible=False, reject_reason=why, level="internship",
                                               categories=["swe"], rules_version=version))


def eligible(conn) -> set[str]:
    return {r[0].rsplit(":", 1)[1] for r in conn.execute("SELECT uid FROM posting_tags WHERE eligible = 1")}


def test_retag_covers_only_recent_location_rejects(cfg, conn):
    old_reject(conn, 1, T0 - timedelta(hours=47))
    old_reject(conn, 2, T0 - timedelta(hours=49))
    old_reject(conn, 3, T0, why=pipeline.STALE_REASON)
    old_reject(conn, 4, T0, why=pipeline.FIRST_SCAN_REASON)
    old_reject(conn, 5, T0, why="requires 3+ years of experience")
    old_reject(conn, 6, T0, version=RULES_VERSION)
    old_reject(conn, 7, T0, location="Berlin, Germany")
    assert pipeline.retag_recent(cfg, conn, now=T0) == 2
    assert eligible(conn) == {"1"}
    assert pipeline.retag_recent(cfg, conn, now=T0) == 0


def test_retag_alerts_recent_once_and_keeps_retries(cfg, conn):
    sid = make_sub(conn, 1, activated_at=T0 - 30 * DAY)
    late = make_sub(conn, 2, activated_at=T0)
    db.insert_new_postings(conn, [job(9)], seen_at=db.to_iso(T0 - 5 * DAY))
    db.upsert_tags(conn, "board:Acme:9", Classification(eligible=True, level="internship", countries=["CA"],
                                                       rules_version=RULES_VERSION - 1))
    db.reserve_delivery(conn, sid, "board:Acme:9")
    db.mark_failed(conn, sid, ["board:Acme:9"])
    old_reject(conn, 1, T0 - timedelta(hours=1))
    old_reject(conn, 2, T0 - 3 * DAY)
    pipeline.retag_recent(cfg, conn, now=T0)
    plan = pipeline.match_subscribers(cfg, conn)
    assert sorted(c.job.external_id for c in plan[sid]) == ["1", "9"]
    assert plan[late] == []


# ---- first scan after release: extra boards and sites ----------------------


def test_first_scan_after_release_with_a_new_extra_board_or_site(conn):
    """A company already tracked, with postings stored and no `read:` record yet. An extra Greenhouse
    board shares the company's (source, company) key, so it is not gated: anything edited inside the
    window alerts. An extra Workday site is its own board, so only "Posted Today" alerts."""
    from pathlib import Path

    cfg = load_config(Path("config.yaml"))
    dash, soti = (next(c for c in cfg.companies if c.name == n) for n in ("DoorDash", "SOTI"))
    assert dash.greenhouse_extra_slugs == ["doordashcanada"] and soti.workday_extra_sites == ["SOTI-Next-Gen"]
    cfg.politeness = PolitenessConfig(enabled=False)

    def gh(i, board, age):
        return Job(source="greenhouse", company="DoorDash", external_id=str(i), title="Software Engineer Intern",
                   url=f"https://job-boards.greenhouse.io/{board}/jobs/{i}", location="Toronto, ON",
                   posted_at=T0 - age)

    def wd(i, site, note):
        return Job(source="workday", company="SOTI", external_id=str(i), title="Software Developer Intern",
                   url=f"https://soti.wd3.myworkdayjobs.com/{site}/job/x/y_{i}", location="Toronto, ON",
                   posted_note=note)

    listed = {"DoorDash": [gh(1, "doordashusa", DAY)], "SOTI": [wd(1, "Careers", "Posted Today")]}

    def run(now):
        new = pipeline.ingest(cfg, conn, [], [dash, soti], now=now, fetch=lambda c, errors: listed[c.name])
        return sorted(j.uid for j in new)

    run(T0 - 3 * DAY)
    conn.execute("DELETE FROM meta")
    conn.commit()
    listed["DoorDash"] += [gh(2, "doordashcanada", 13 * DAY), gh(3, "doordashcanada", 15 * DAY)]
    listed["SOTI"] += [wd(2, "SOTI-Next-Gen", "Posted Today"), wd(3, "SOTI-Next-Gen", "Posted 3 Days Ago"),
                       wd(4, "SOTI-Next-Gen", None), wd(5, "Careers", "Posted 3 Days Ago")]
    assert run(T0) == ["greenhouse:DoorDash:2", "workday:SOTI:2", "workday:SOTI:5"]
    why = dict(conn.execute("SELECT uid, reject_reason FROM posting_tags").fetchall())
    assert why["greenhouse:DoorDash:3"] == pipeline.STALE_REASON
    assert why["workday:SOTI:3"] == why["workday:SOTI:4"] == pipeline.FIRST_SCAN_REASON
