"""Heartbeat verdicts, job count drops and the location-reject log."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from typer.testing import CliRunner

from jobhunt import cli, health
from jobhunt import db as v2db
from jobhunt.classify import Classification
from jobhunt.models import Job

runner = CliRunner()
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


def heartbeat(monkeypatch, tmp_path, scan_age_min=5, names=("A", "B"), lanes=()):
    db = str(tmp_path / "h.db")
    v2db.connect(db).close()
    cli.CRON_LOG_PATH.write_text("fired\n")
    if scan_age_min is not None:
        ts = datetime.now(timezone.utc) - timedelta(minutes=scan_age_min)
        cli.LAST_RUN_PATH.write_text(json.dumps({"ts": ts.isoformat()}))
    cfg = SimpleNamespace(companies=[SimpleNamespace(name=n, ats="greenhouse") for n in names]
                          + [SimpleNamespace(name=n, ats="workday") for n in lanes],
                          politeness=SimpleNamespace(separate_ats=["workday"] if lanes else []))
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    return runner.invoke(cli.app, ["heartbeat", "--no-notify", "--db", db], env={"COLUMNS": "200"}).output


def outcomes(path, *lines):
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(json.dumps({"ts": ts.isoformat(), "c": c}) + "\n" for ts, c in lines))


def test_recent_scan_is_healthy(monkeypatch, tmp_path):
    out = heartbeat(monkeypatch, tmp_path, scan_age_min=85)
    assert "healthy" in out and "degraded" not in out


def test_old_or_missing_completed_scan_is_degraded(monkeypatch, tmp_path):
    for age in (95, None):
        cli.LAST_RUN_PATH.unlink(missing_ok=True)
        out = heartbeat(monkeypatch, tmp_path, scan_age_min=age)
        assert "degraded: main scan stale" in out


def test_status_counts_failing_and_never_read_companies(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    cli.COMPANY_LAST_OK_PATH.write_text(json.dumps({"A": (now - timedelta(hours=30)).isoformat()}))
    outcomes(cli.COMPANY_OUTCOMES_PATH,
             (now - timedelta(hours=26), {"A": ["err:x", 0], "B": ["err:x", 0], "C": ["ok", 3]}),
             (now - timedelta(hours=1), {"B": ["err:x", 0], "D": ["err:x", 0]}))
    cli.COMPANY_LAST_OK_PATH.write_text(json.dumps({"A": (now - timedelta(hours=30)).isoformat(),
                                                    "C": now.isoformat()}))
    out = heartbeat(monkeypatch, tmp_path, names=("A", "B", "C", "D"))
    assert "degraded: 2 companies failing over 24 h" in out and "2: A, B" in out


def test_lane_failures_reach_the_status(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    outcomes(tmp_path / "workday" / cli.COMPANY_OUTCOMES_PATH.name, (now - timedelta(hours=25), {"W": ["429", 0]}))
    out = heartbeat(monkeypatch, tmp_path, lanes=("W",))
    assert "1 workday companies failing over 24 h" in out


def history(counts_by_hours_ago: dict[float, int], name="Acme", state="ok"):
    return [{"ts": (NOW - timedelta(hours=h)).isoformat(), "c": {name: [state, n]}}
            for h, n in sorted(counts_by_hours_ago.items(), reverse=True)]


def days(n, count=100, start=31):
    return {start + 24 * d: count for d in range(n)}


def test_job_drop_is_found():
    assert health.job_drops(history({**days(5), 1: 29, 10: 20}), NOW) == {"Acme": (29, 100)}


def test_no_drop_cases():
    assert health.job_drops(history({**days(5), 1: 30}), NOW) == {}, "at the threshold"
    assert health.job_drops(history({**days(5), 1: 8, 2: 9, 25: 100}), NOW) == {}, "one full read a day"
    assert health.job_drops(history({**days(2), 1: 0}), NOW) == {}, "too little history"
    assert health.job_drops(history({**days(5, 9), 1: 0}), NOW) == {}, "small board"
    assert health.job_drops(history(days(5)), NOW) == {}, "not read lately"
    assert health.job_drops(history({**days(5), 1: 0}, state="err:x"), NOW) == {}
    assert health.job_drops(history({**days(5), 1: 0}, name="SimplifyJobs"), NOW) == {}
    assert health.job_drops(history({**days(3, 10, start=31 + 24 * 7), 1: 0}), NOW) == {}, "older than 7 days"


def test_job_drop_pings_once_per_incident(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(cli, "_admin_status", lambda title, fields, color: sent.append(fields[0][1]) or True)

    def run(current):
        outcomes(cli.COMPANY_OUTCOMES_PATH,
                 *[(datetime.now(timezone.utc) - timedelta(hours=h), {"Acme": ["ok", n]})
                   for h, n in sorted({**days(5), 1: current}.items(), reverse=True)])
        cli._job_drop_followup()

    run(10)
    run(10)
    assert len(sent) == 1 and "Acme: 10 (7-day median 100)" in sent[0]
    run(90)
    run(5)
    assert len(sent) == 2


def test_unsent_job_drop_ping_is_tried_again(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(cli, "_admin_status", lambda *a: calls.append(1) and False)
    outcomes(cli.COMPANY_OUTCOMES_PATH,
             *[(datetime.now(timezone.utc) - timedelta(hours=h), {"Acme": ["ok", n]})
               for h, n in sorted({**days(5), 1: 1}.items(), reverse=True)])
    cli._job_drop_followup()
    cli._job_drop_followup()
    assert len(calls) == 2


def test_location_reject_log_is_bounded(monkeypatch):
    monkeypatch.setattr(cli, "LOCATION_REJECTS_MAX", 3)

    def item(location, why="outside CA/US"):
        j = Job(source="x", company="Acme", external_id="1", title="SWE Intern", url="u", location=location)
        return j, Classification(eligible=why is None, reject_reason=why)

    cli._log_location_rejects([item("Atlantis"), item("Toronto", None), item("Mu", "no intern/co-op term in title")])
    cli._log_location_rejects([item("B"), item("Atlantis"), item("C"), item("D" * 500)])
    data = json.loads(cli.LOCATION_REJECTS_PATH.read_text())
    assert list(data) == ["Atlantis", "C", "D" * 200]
    assert data["C"] == "Acme | SWE Intern"
