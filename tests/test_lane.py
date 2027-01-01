"""Separate-ATS lane: `scan --ats NAME` with its own state folder, and the lane in heartbeat/doctor/halted."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from jobhunt import cli, health
from jobhunt import db as v2db
from jobhunt.config import load_config
from jobhunt.models import CompanyConfig

runner = CliRunner()
NOW = datetime.now(timezone.utc)


def _cfg(separate=("workday",)):
    cfg = load_config()
    cfg.politeness.separate_ats = list(separate)
    cfg.politeness.startup_jitter_seconds = 0
    cfg.companies = (
        [CompanyConfig(name=f"W{i}", ats="workday", tenant=f"w{i}", wd="wd5", site="s") for i in range(3)]
        + [CompanyConfig(name=f"G{i}", ats="greenhouse", board=f"g{i}") for i in range(4)]
    )
    return cfg


def _lane_dir(monkeypatch, tmp_path, lane="workday"):
    """Point the CLI at tmp_path/lane (as JOBHUNT_LOGS_DIR=logs/lane would), every state path with it."""
    d = tmp_path / lane
    for name in dir(cli):
        v = getattr(cli, name)
        if name.endswith("_PATH") and isinstance(v, Path) and v.parent == tmp_path:
            monkeypatch.setattr(cli, name, d / v.name)
    monkeypatch.setattr(cli, "LOGS_DIR", d)
    return d


def _ingest(monkeypatch, seen, extra=None):
    def ingest(cfg, conn, errors, resolved, *, report, **kw):
        seen.append(list(resolved))
        report.scanned = len(resolved)
        report.companies = [{"name": c.name, "host": f"{c.ats}.example", "seconds": 1.0, "jobs": 1,
                             "error": None, "ats": c.ats} for c in resolved]
        report.hosts = {}
        if extra:
            extra()
        return []

    monkeypatch.setattr(cli.pipeline, "ingest", ingest)


def _scan(tmp_path, *extra):
    args = ["scan", "--db", str(tmp_path / "s.db"), "--force", "--no-jitter", "--no-notify", *extra]
    return runner.invoke(cli.app, args, env={"COLUMNS": "300"})


def test_plain_scan_skips_the_separate_ats(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_config", _cfg)
    seen = []
    _ingest(monkeypatch, seen)
    r = _scan(tmp_path)
    assert r.exit_code == 0, r.output
    assert {c.ats for c in seen[0]} == {"greenhouse"} and len(seen[0]) == 4
    assert "3 workday" in r.output
    (line,) = [json.loads(x) for x in cli.SCAN_HISTORY_PATH.read_text().splitlines()]
    assert "workday" not in line["ats"]
    assert health.coverage([line]) == (4, 4)
    line["ats"]["simplify"] = {"configured": 0, "scanned": 1}
    line["companies_scanned"] += 1
    assert health.coverage([line]) == (4, 4)


def test_lane_scan_fetches_only_its_ats_into_its_own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_config", _cfg)
    lane = _lane_dir(monkeypatch, tmp_path)
    seen = []

    _ingest(monkeypatch, seen)
    monkeypatch.setattr(cli, "_rate_limit_followup", lambda report, companies, halted: cli._write_json(
        cli.HALTED_PATH, {"W0": {"since": NOW.isoformat(), "host": "h"}}))
    r = _scan(tmp_path, "--ats", "workday")
    assert r.exit_code == 0, r.output
    assert {c.ats for c in seen[0]} == {"workday"} and len(seen[0]) == 3
    assert {p.name for p in lane.iterdir()} >= {"last_run.json", "scan_history.jsonl", "halted_companies.json",
                                                  "company_outcomes.jsonl", "company_last_ok.json"}
    (out,) = [json.loads(x) for x in (lane / "company_outcomes.jsonl").read_text().splitlines()]
    assert out["lane"] == "workday" and out["c"]["W1"] == ["ok", 1]
    (line,) = [json.loads(x) for x in (lane / "scan_history.jsonl").read_text().splitlines()]
    assert list(line["ats"]) == ["workday"]
    assert [p.name for p in tmp_path.iterdir() if p.is_file() and not p.name.startswith("s.db")] == []


@pytest.mark.parametrize("ats, folder", [("greenhouse", "greenhouse"), ("workday", None)])
def test_lane_guards_exit_2_without_fetching(tmp_path, monkeypatch, ats, folder):
    monkeypatch.setattr(cli, "load_config", _cfg)
    if folder:
        _lane_dir(monkeypatch, tmp_path, folder)
    seen = []
    _ingest(monkeypatch, seen)
    r = _scan(tmp_path, "--ats", ats)
    assert r.exit_code == 2 and not seen
    if folder is None:  # state folder is the main one
        assert "JOBHUNT_LOGS_DIR=logs/workday jobhunt scan --ats workday" in r.output


def test_admin_ping_title_carries_the_lane_only_in_a_lane_scan(tmp_path, monkeypatch):
    titles = []

    class Fake:
        def __init__(self, url):
            pass

        def send_status(self, title, fields, color):
            titles.append(title)

    monkeypatch.setattr(cli, "DiscordNotifier", Fake)
    monkeypatch.setenv("ADMIN_WEBHOOK_URL", __import__("conftest").hook_url(9))
    monkeypatch.setattr(cli, "load_config", _cfg)
    _ingest(monkeypatch, [], lambda: cli._admin_status("T", [("a", "b")], 0))
    assert _scan(tmp_path).exit_code == 0
    _lane_dir(monkeypatch, tmp_path)
    assert _scan(tmp_path, "--ats", "workday").exit_code == 0
    assert titles == ["T", "T [workday]"]


# ---- heartbeat / doctor / halted -----------------------------------------------


def _lane_state(tmp_path, *, age=timedelta(minutes=20), scanned=3, configured=3, halted=None):
    d = tmp_path / "workday"
    d.mkdir(exist_ok=True)
    if age is not None:
        (d / "last_run.json").write_text(json.dumps({"ts": (NOW - age).isoformat()}))
    (d / "scan_history.jsonl").write_text(json.dumps({
        "ts": (NOW - (age or timedelta())).isoformat(), "companies_scanned": scanned, "companies_errored": 1,
        "ats": {"workday": {"configured": configured, "scanned": scanned}}}) + "\n")
    (d / "halted_companies.json").write_text(json.dumps(halted or {}))


def _beat(monkeypatch, tmp_path):
    out = {}

    class Fake:
        def __init__(self, url):
            pass

        def send_status(self, title, fields, color):
            out.update(title=title, fields=dict(fields))

    db = str(tmp_path / "h.db")
    v2db.connect(db).close()
    cli.CRON_LOG_PATH.write_text("fired\n")
    cli.LAST_RUN_PATH.write_text(json.dumps({"ts": datetime.now(timezone.utc).isoformat()}))
    cfg = SimpleNamespace(
        companies=[SimpleNamespace(name=f"C{i}", ats="greenhouse") for i in range(3)]
        + [SimpleNamespace(name=f"W{i}", ats="workday") for i in range(3)],
        politeness=SimpleNamespace(separate_ats=["workday"]))
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "DiscordNotifier", Fake)
    monkeypatch.setenv("ADMIN_WEBHOOK_URL", __import__("conftest").hook_url(9))
    r = runner.invoke(cli.app, ["heartbeat", "--db", db])
    assert r.exit_code == 0, r.output
    return out


def test_heartbeat_fresh_lane_has_fields_and_is_not_degraded(tmp_path, monkeypatch):
    _lane_state(tmp_path, halted={"W1": {"since": NOW.isoformat(), "host": "h", "reason": "challenge"}})
    out = _beat(monkeypatch, tmp_path)
    f = out["fields"]
    assert out["title"].startswith("🟢") or "rate limited" in out["title"]
    assert "degraded" not in f["Status"] and f["Watchlist"] == "3"
    assert f["workday last scan"] == "20 min ago · 3 scanned / 1 errored"
    assert f["workday coverage"] == "3 of 3" and f["workday paused (manual)"] == "none"
    assert f["workday halted"] == "1: W1"


@pytest.mark.parametrize("age", [timedelta(hours=4), None])
def test_heartbeat_stale_or_missing_lane_is_degraded(tmp_path, monkeypatch, age):
    _lane_state(tmp_path, age=age)
    out = _beat(monkeypatch, tmp_path)
    assert "degraded: workday scan stale" in out["fields"]["Status"] and "degraded" in out["title"]


def test_heartbeat_lane_low_coverage_degrades_but_manual_pauses_do_not(tmp_path, monkeypatch):
    _lane_state(tmp_path, scanned=1, configured=3)
    assert "workday coverage 1 of 3" in _beat(monkeypatch, tmp_path)["fields"]["Status"]
    pause = {f"W{i}": {"since": (NOW + timedelta(days=3650)).isoformat(), "host": "h", "manual": "x"}
             for i in (1, 2)}
    _lane_state(tmp_path, scanned=1, configured=3, halted=pause)
    out = _beat(monkeypatch, tmp_path)
    assert "degraded" not in out["fields"]["Status"] and out["fields"]["workday coverage"] == "1 of 1"
    assert out["fields"]["workday paused (manual)"].startswith("2,")


def test_main_coverage_excludes_manual_pauses():
    hist = [{"companies_scanned": 8, "ats": {"greenhouse": {"configured": 10, "scanned": 8}}}]
    pause = {"A": {"manual": "x", "since": NOW.isoformat()}, "B": {"manual": "x", "since": NOW.isoformat()}}
    assert cli._coverage(hist, pause, NOW) == (8, 8) and cli._coverage(hist, {}, NOW) == (8, 10)


@pytest.mark.parametrize("age, status", [(timedelta(minutes=30), "PASS"), (timedelta(hours=5), "WARN"), (None, "WARN")])
def test_doctor_lane_row(tmp_path, monkeypatch, age, status):
    _lane_state(tmp_path, age=age)
    monkeypatch.setattr(cli, "load_config", _cfg)
    (row,) = [c for c in cli.run_doctor() if c[0] == "workday scan"]
    assert {True: "PASS", "warn": "WARN"}[row[1]] == status
    assert ("no scan yet" in row[2]) == (age is None)


def test_halted_hint_points_at_the_lane_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_config", _cfg)
    r = runner.invoke(cli.app, ["halted", "resume", "W1"], env={"COLUMNS": "300"})
    assert r.exit_code == 1
    assert 'JOBHUNT_LOGS_DIR=logs/workday jobhunt halted resume "W1"' in r.output
    r = runner.invoke(cli.app, ["halted", "resume", "G1"], env={"COLUMNS": "300"})
    assert "JOBHUNT_LOGS_DIR" not in r.output
    assert "JOBHUNT_LOGS_DIR=logs/workday jobhunt halted list" in runner.invoke(
        cli.app, ["halted", "list"], env={"COLUMNS": "300"}).output
    _lane_dir(monkeypatch, tmp_path)  # inside the lane folder: no hint
    assert "JOBHUNT_LOGS_DIR" not in runner.invoke(cli.app, ["halted", "resume", "W1"]).output


@pytest.mark.parametrize("extra, expect_deadline", [(("--ats", "workday"), 3000), ((), 1000)])
def test_each_scan_passes_its_own_deadline(tmp_path, monkeypatch, extra, expect_deadline):
    def cfg():
        c = _cfg()
        c.politeness.scan_deadline_seconds = 1000
        c.politeness.ats_scan_deadline_seconds = 3000
        return c

    monkeypatch.setattr(cli, "load_config", cfg)
    if extra:
        _lane_dir(monkeypatch, tmp_path)
    kws = []
    _ingest(monkeypatch, [])
    inner = cli.pipeline.ingest
    monkeypatch.setattr(cli.pipeline, "ingest", lambda *a, **kw: (kws.append(kw), inner(*a, **kw))[1])
    r = _scan(tmp_path, *extra)
    assert r.exit_code == 0, r.output
    assert kws[0]["deadline_seconds"] == pytest.approx(expect_deadline, abs=60)


def _deadline_kws(tmp_path, monkeypatch, cfg_fn, *extra):
    monkeypatch.setattr(cli, "load_config", cfg_fn)
    if extra:
        _lane_dir(monkeypatch, tmp_path)
    kws = []
    _ingest(monkeypatch, [])
    inner = cli.pipeline.ingest
    monkeypatch.setattr(cli.pipeline, "ingest", lambda *a, **kw: (kws.append(kw), inner(*a, **kw))[1])
    r = _scan(tmp_path, *extra)
    assert r.exit_code == 0, r.output
    return kws[0]["deadline_seconds"]


def test_lane_deadline_zero_is_explicit_not_the_plain_default(tmp_path, monkeypatch):
    def cfg():
        c = _cfg()
        c.politeness.ats_scan_deadline_seconds = 0
        return c

    assert _deadline_kws(tmp_path, monkeypatch, cfg, "--ats", "workday") == 0


@pytest.mark.parametrize("extra", [("--ats", "workday"), ()])
def test_exhausted_deadline_stays_a_tiny_deadline(tmp_path, monkeypatch, extra):
    ticks = iter(range(0, 10**9, 10**5))  # every clock read is 1e5 s after the last: scan_t0 is long past
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(ticks))
    got = _deadline_kws(tmp_path, monkeypatch, _cfg, *extra)
    assert 0 < got < 1
