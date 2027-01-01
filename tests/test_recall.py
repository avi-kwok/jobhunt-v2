"""`jobhunt recall`: listings on SimplifyJobs that we never stored."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from jobhunt import cli, db, recall
from jobhunt.config import load_config
from jobhunt.models import CompanyConfig, Job

runner = CliRunner()
NOW = datetime.now(timezone.utc)


def row(i, company="Acme", title="Software Engineer Intern", location="Toronto, ON", age=timedelta(days=2),
        url=None, **kw):
    return {"id": f"s{i}", "company_name": company, "title": title, "locations": [location], "active": True,
            "is_visible": True, "date_posted": int((NOW - age).timestamp()),
            "url": url or f"https://boards.example/acme/jobs/{1000000 + i}?utm_source=Simplify", **kw}


@pytest.fixture
def cfg():
    c = load_config()
    c.companies = [CompanyConfig(name="Acme", ats="greenhouse"), CompanyConfig(name="Sub", covered_by="Acme"),
                   CompanyConfig(name="Walmart Global Tech"), CompanyConfig(name="SimplifyJobs", ats="simplify")]
    return c


def store(conn, ext, url="https://elsewhere.example/1", company="Acme", source="greenhouse"):
    db.insert_new_postings(conn, [Job(source=source, company=company, external_id=ext, title="t", url=url)])


def missed(cfg, conn, rows):
    return [j.external_id for j in recall.missing(conn, recall.listings(rows, cfg, NOW))]


def test_only_recent_active_matching_tracked_listings_count(cfg, conn):
    rows = [row(1), row(2, age=timedelta(hours=5)), row(3, age=timedelta(days=15)), row(4, active=False),
            row(5, is_visible=False), row(6, company="Nobody"), row(7, title="Marketing Intern"),
            row(8, location="Berlin, Germany"), row(9, degrees=["PhD"]), row(10, company="Walmart"),
            row(11, company="Sub"), row(12, age=timedelta(days=13)), row(13, date_posted=None),
            row(14, age=timedelta(hours=7))]
    assert missed(cfg, conn, rows) == ["s1", "s10", "s11", "s12", "s14"]


@pytest.mark.parametrize("external_id,url", [
    ("1000001", "https://boards.example/acme/jobs/1000001?utm_source=Simplify"),
    ("JR2028974", "https://a.wd5.myworkdayjobs.com/en-US/x/job/Y/Software-Intern_JR2028974-1?source=s"),
    ("a1b2c3d4-0000-1111-2222-333344445555", "https://jobs.example/a1b2c3d4-0000-1111-2222-333344445555/apply"),
])
def test_stored_by_id(cfg, conn, external_id, url):
    store(conn, external_id)
    assert missed(cfg, conn, [row(1, url=url)]) == []


def test_stored_by_url(cfg, conn):
    store(conn, "/job/x", url="https://www.Boards.example/Path/77/")
    rows = [row(1, url="https://boards.example/Path/77/apply?utm_source=Simplify&ref=Simplify"),
            row(2, url="https://boards.example/Path/77?gh_jid=9")]
    assert missed(cfg, conn, rows) == ["s2"]


def test_id_must_match_whole_and_same_company(cfg, conn):
    store(conn, "100000")
    store(conn, "1000002", company="Other")
    store(conn, "2027")
    assert missed(cfg, conn, [row(1), row(2), row(3, url="https://x.example/intern-2027")]) == ["s1", "s2", "s3"]


def test_subsidiary_listing_is_looked_up_on_the_parent_board(cfg, conn):
    store(conn, "1000001")
    assert missed(cfg, conn, [row(1, company="Sub")]) == []


def test_short_ids_prove_nothing(cfg, conn):
    store(conn, "123")
    assert missed(cfg, conn, [row(1, url="https://x.example/team/123/role")]) == ["s1"]


@pytest.fixture
def env(monkeypatch, tmp_path, cfg):
    path = tmp_path / "r.db"
    db.connect(path).close()
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    sent: list[str] = []
    state = SimpleNamespace(ok=True)

    def admin(title, fields, color):
        sent.append(fields[0][1])
        return state.ok

    monkeypatch.setattr(cli, "_admin_status", admin)

    def run(rows):
        (tmp_path / "simplify_cache.json").write_text(json.dumps(rows))
        r = runner.invoke(cli.app, ["recall", "--db", str(path)])
        assert r.exit_code == 0, r.output

    return SimpleNamespace(run=run, sent=sent, state=state, path=path, tmp=tmp_path)


def test_each_miss_is_reported_once(env):
    env.run([])
    assert env.sent == []
    env.run([row(1)])
    env.run([row(1)])
    assert len(env.sent) == 1 and "Acme: Software Engineer Intern" in env.sent[0]
    env.run([row(1), row(2)])
    assert len(env.sent) == 2 and "1000002" in env.sent[1] and "1000001" not in env.sent[1]


def test_failed_message_is_tried_again(env):
    env.state.ok = False
    env.run([row(1)])
    env.state.ok = True
    env.run([row(1)])
    assert len(env.sent) == 2


def test_long_list_is_reported_over_several_days(env):
    rows = [row(i, title=f"Software Engineer Intern [{i}] " + "x" * 80) for i in range(30)]
    for _ in range(10):
        env.run(rows)
    assert all(len(m) <= 1024 for m in env.sent) and 1 < len(env.sent) < 10
    joined = "\n".join(env.sent)
    assert all(joined.count(f"/jobs/{1000000 + i}?") == 1 for i in range(30))
    assert r"\[0\]" in joined


def test_recall_does_not_write_to_the_database(env):
    conn = db.connect(env.path)
    conn.execute("DROP TABLE meta")  # a schema step would bring it back
    conn.commit()
    conn.close()
    before = env.path.read_bytes()
    env.run([row(1)])
    assert env.path.read_bytes() == before


def test_missing_cache_is_not_an_error_message(env):
    r = runner.invoke(cli.app, ["recall", "--db", str(env.path)])
    assert r.exit_code == 1 and env.sent == []
