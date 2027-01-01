"""Workday early stop with a daily full read, and the three-hourly retry of failing companies."""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import respx
from test_adapters import _FACETS, _WD_URL
from test_lane import _cfg, _ingest, _lane_dir
from test_workday_challenge import BASE, _board, acme, challenge_response, posting
from typer.testing import CliRunner

from jobhunt import cli, health, pipeline
from jobhunt.adapters import base, workday
from jobhunt.adapters.workday import WorkdayAdapter

T0 = datetime(2026, 12, 1, 0, 7, tzinfo=timezone.utc)
ROOT = Path(__file__).parents[1]
runner = CliRunner()


def clock(monkeypatch, module, start=T0):
    now = [start]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr(module, "datetime", Clock)
    return now


def read(tmp_path, company=None):
    adapter = WorkdayAdapter(client=httpx.Client())
    adapter.state_dir = tmp_path
    return adapter.fetch(company or acme())


def recorded(tmp_path):
    path = tmp_path / workday.FULL_READS_FILE
    return json.loads(path.read_text()) if path.exists() else {}


def mark_read(tmp_path, *keys, age=timedelta(hours=1), now=T0):
    (tmp_path / workday.FULL_READS_FILE).write_text(json.dumps(dict.fromkeys(keys or ["acme/careers"], (now - age).isoformat())))


def serve(ages, url=_WD_URL, facets=None):
    """A whole board whose i-th posting is `ages[i]` days old (None: unknown age)."""
    offsets = []

    def responder(request):
        body = json.loads(request.content)
        offsets.append(body["offset"])
        page = [posting(i, "Posted recently" if a is None else f"Posted {a} Days Ago")
                for i, a in enumerate(ages)][body["offset"]: body["offset"] + 20]
        return httpx.Response(200, json={"total": len(ages), "jobPostings": page, "facets": facets or []})

    respx.post(url).mock(side_effect=responder)
    return offsets


# ---- A: early stop -----------------------------------------------------------


@respx.mock
@pytest.mark.parametrize("ages,pages", [
    ([0] * 20 + [4] * 20 + [9] * 60, 2),
    ([0] * 20 + [3] * 20 + [9] * 60, 3),
    ([9] * 20 + [0] * 20 + [9] * 60, 3),            # pinned old jobs fill page one
    ([0] * 20 + [5] * 19 + [3] + [5] * 60, 3),      # one posting out of order
    ([0] * 20 + [9] * 19 + [None] + [9] * 60, 3),   # unknown age counts as fresh
    ([0] * 20 + [None] * 80, 5),
    ([9] * 20, 1),
])
def test_hourly_read_stops_after_the_first_old_page(tmp_path, monkeypatch, ages, pages):
    clock(monkeypatch, workday)
    mark_read(tmp_path)
    offsets = serve(ages)
    jobs = read(tmp_path)
    assert offsets == [20 * i for i in range(pages)] and len(jobs) == min(len(ages), 20 * pages)


@respx.mock
@pytest.mark.parametrize("new_at", [0, 19, 20, 39, 45, 59])
def test_a_new_job_before_the_stop_is_read(tmp_path, monkeypatch, new_at):
    clock(monkeypatch, workday)
    mark_read(tmp_path)
    ages = [9 if i < 20 else 2 for i in range(60)] + [8] * 40
    ages[new_at] = 0
    serve(ages)
    assert f"R{new_at}" in {j.external_id for j in read(tmp_path)}


@respx.mock
@pytest.mark.parametrize("state", [
    None, "not json", "[]", '{"acme/careers": 5}', '{"acme/careers": "soon"}',
    '{"acme/careers": "2026-11-30T23:00:00"}',
    json.dumps({"acme/careers": (T0 + timedelta(hours=1)).isoformat()}),
    json.dumps({"acme/careers": (T0 - timedelta(hours=25)).isoformat()}),
    json.dumps({"other/careers": T0.isoformat()}),
])
def test_full_read_when_no_trustworthy_recent_one(tmp_path, monkeypatch, state):
    clock(monkeypatch, workday)
    if state is not None:
        (tmp_path / workday.FULL_READS_FILE).write_text(state)
    offsets = serve([9] * 100)
    assert len(read(tmp_path)) == 100 and len(offsets) == 5
    assert recorded(tmp_path)["acme/careers"] == T0.isoformat()


@respx.mock
def test_full_read_is_due_only_after_24_hours_and_early_reads_do_not_refresh_it(tmp_path, monkeypatch):
    now = clock(monkeypatch, workday)
    serve([9] * 100)
    sizes = []
    for hours in (0, 23, 24, 25, 26):
        now[0] = T0 + timedelta(hours=hours)
        sizes.append(len(read(tmp_path)))
    assert sizes == [100, 40, 40, 100, 40]


@respx.mock
def test_without_a_state_folder_every_read_is_full_and_unrecorded(tmp_path, monkeypatch):
    clock(monkeypatch, workday)
    serve([9] * 100)
    mark_read(tmp_path)
    before = recorded(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert len(WorkdayAdapter(client=httpx.Client()).fetch(acme())) == 100
    assert recorded(tmp_path) == before


@respx.mock
@pytest.mark.parametrize("failure", [challenge_response(), httpx.Response(500)])
def test_an_interrupted_full_read_is_not_recorded(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    responder, _ = _board(100)
    respx.post(_WD_URL).mock(side_effect=lambda r: failure if json.loads(r.content)["offset"] == 40 else responder(r))
    with pytest.raises(httpx.HTTPStatusError):
        read(tmp_path)
    assert recorded(tmp_path) == {}


def _extra(site):
    return f"https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/{site}/jobs"


@respx.mock
def test_extra_sites_are_tracked_separately(tmp_path, monkeypatch):
    clock(monkeypatch, workday)
    mark_read(tmp_path)
    main, campus = serve([9] * 100), serve([9] * 100, url=_extra("campus"))
    read(tmp_path, acme(workday_extra_sites=["campus"]))
    assert (len(main), len(campus)) == (2, 5)
    assert set(recorded(tmp_path)) == {"acme/careers", "acme/campus"}


@respx.mock
def test_a_failed_extra_site_is_not_recorded(tmp_path):
    serve([9] * 40)
    respx.post(_extra("campus")).mock(return_value=httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        read(tmp_path, acme(workday_extra_sites=["campus"]))
    assert set(recorded(tmp_path)) == {"acme/careers"}


@respx.mock
def test_a_challenge_on_an_extra_site_records_nothing(tmp_path):
    serve([9] * 40)
    respx.post(_extra("campus")).mock(return_value=challenge_response())
    with pytest.raises(base.BotChallenge):
        read(tmp_path, acme(workday_extra_sites=["campus"]))
    assert recorded(tmp_path) == {}


@respx.mock
def test_facet_boards_are_unaffected(tmp_path, monkeypatch):
    clock(monkeypatch, workday)
    mark_read(tmp_path, age=timedelta(hours=30))
    before = recorded(tmp_path)
    offsets = serve([9] * 100, facets=_FACETS)
    assert len(read(tmp_path)) == 100
    stale = offsets[:]
    mark_read(tmp_path)
    offsets.clear()
    assert len(read(tmp_path)) == 100 and offsets == stale and offsets[-1] == 100
    assert before and set(recorded(tmp_path)) == {"acme/careers"}


def test_fetch_company_hands_the_state_folder_to_the_adapter(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(WorkdayAdapter, "fetch", lambda self, c: seen.append(self.state_dir) or [])
    pipeline.fetch_company(acme(), [], state_dir=tmp_path)
    pipeline.fetch_company(acme(), [])
    assert seen == [tmp_path, None]


@respx.mock
def test_simulated_three_days_of_hourly_scans_store_every_posting(tmp_path, monkeypatch):
    now = clock(monkeypatch, workday)
    rng = random.Random(7)
    # id -> (hour it appears, hour it claims to be posted, position in the list: higher is nearer the top)
    board = {i: (0, h, h) for i, h in enumerate(sorted(rng.randrange(-720, 0) for _ in range(300)))}
    pinned = [1000, 1001, 1002]
    board.update({i: (0, -900, 10_000) for i in pinned})
    disordered = []
    for hour in range(72):
        for _ in range(rng.choice([0, 0, 1, 2, 6])):
            shift = rng.choice([0] * 4 + [-24])
            board[len(board) + 2000] = (hour, hour, hour + shift)
            if shift:
                disordered.append(len(board) + 1999)
    backdated = 5000
    board[backdated] = (30, 30 - 9 * 24, 30 - 9 * 24)
    hour = [0]
    requests = []

    def responder(request):
        offset = json.loads(request.content)["offset"]
        requests.append(hour[0])
        live = sorted((i for i, (at, _, _) in board.items() if at <= hour[0]), key=lambda i: -board[i][2])
        page = [posting(i, f"Posted {(hour[0] - board[i][1]) // 24} Days Ago") for i in live[offset:offset + 20]]
        return httpx.Response(200, json={"total": len(live), "jobPostings": page, "facets": []})

    respx.post(_WD_URL).mock(side_effect=responder)
    first_seen: dict[int, int] = {}
    for h in range(72):
        hour[0] = h
        now[0] = T0 + timedelta(hours=h)
        for job in read(tmp_path):
            first_seen.setdefault(int(job.external_id[1:]), h)
    delays = {i: first_seen.get(i, 999) - at for i, (at, _, _) in board.items() if at <= 72 - 25}
    assert disordered and max(delays.values()) <= 24
    assert 0 < delays[backdated] <= 24
    late = {i for i, d in delays.items() if d}
    assert late <= set(disordered) | {backdated}
    assert {i for i, (at, _, _) in board.items() if at > 47 and i not in disordered} <= set(first_seen)
    assert sum(requests.count(h) for h in (1, 2, 3)) <= 15


# ---- A: scan wiring and health ----------------------------------------------


def _run_scan(monkeypatch, tmp_path, *flags, at=T0, last_ok=None, halted=None):
    """A lane scan at a fixed time with faked ingest: (fetched names, state_dir, outcomes)."""
    d = _lane_dir(monkeypatch, tmp_path)
    d.mkdir(exist_ok=True)
    if last_ok is not None:
        cli.COMPANY_LAST_OK_PATH.write_text(json.dumps(last_ok))
    if halted is not None:
        cli.HALTED_PATH.write_text(json.dumps(halted))
    monkeypatch.chdir(ROOT)
    cfg = _cfg()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "_in_quiet_hours", lambda s: False)
    real = cli.v2db.connect
    monkeypatch.setattr(cli.v2db, "connect", lambda *a, **k: real(tmp_path / "s.db"))
    clock(monkeypatch, cli, at)
    seen, fetches = [], []
    _ingest(monkeypatch, seen)
    fake = cli.pipeline.ingest
    monkeypatch.setattr(cli.pipeline, "ingest", lambda *a, **kw: fetches.append(kw["fetch"]) or fake(*a, **kw))
    result = runner.invoke(cli.app, ["scan", "--ats", "workday", *flags])
    assert result.exit_code == 0, result.output
    outcomes = json.loads(cli.COMPANY_OUTCOMES_PATH.read_text().splitlines()[-1])["c"] if cli.COMPANY_OUTCOMES_PATH.exists() else {}
    return {c.name for c in seen[0]}, fetches[0].keywords["state_dir"], outcomes


@pytest.mark.parametrize("flags", [["--seed"], ["--force"], ["--no-notify"], ["--no-jitter"],
                                   ["--max-priority", "9"], ["--db", "x.db"]])
def test_manual_scans_read_in_full_and_skip_no_failing_company(tmp_path, monkeypatch, flags):
    old = (T0 - timedelta(hours=48)).isoformat()
    at = T0.replace(hour=1)
    fetched, state_dir, _ = _run_scan(monkeypatch, tmp_path, *flags, at=at,
                                      last_ok={"W0": old, "W1": at.isoformat()})
    assert fetched == {"W0", "W1", "W2"} and state_dir is None


def test_scheduled_scan_uses_the_lane_folder(tmp_path, monkeypatch):
    _, state_dir, _ = _run_scan(monkeypatch, tmp_path)
    assert state_dir == tmp_path / "workday"


def test_volume_alert_allows_the_clustered_daily_full_read(monkeypatch):
    def line(i, requests):
        return {"ts": (T0 - timedelta(hours=i)).isoformat(),
                "ats": {a: {"configured": 3, "scanned": 3, "requests": requests} for a in ("workday", "lever")}}

    history = [line(i, 1000 if i % 25 == 0 else 200) for i in range(100, 0, -1)]
    assert [k for k, _, _ in health.alerts(history + [line(0, 1000)], T0)] == ["volume:lever"]
    assert [k for k, _, _ in health.alerts(history + [line(0, 1501)], T0)] == ["volume:lever", "volume:workday"]


# ---- B: failing companies ----------------------------------------------------


def _ago(hours, now):
    return (now - timedelta(hours=hours)).isoformat()


@pytest.mark.parametrize("minutes", [(0, 30), (7,)])
def test_failing_companies_are_tried_once_every_three_hours(minutes):
    day = T0.replace(hour=0, minute=0)
    tried = []
    for hour in range(24):
        for minute in minutes:
            now = day + timedelta(hours=hour, minutes=minute, seconds=59)
            if "dead" not in cli._skipped_as_failing({"dead": _ago(48, now), "live": _ago(1, now)}, [], now):
                tried.append((hour, minute))
    assert tried == [(h, minutes[0]) for h in range(0, 24, 3)]


def test_only_companies_unread_for_over_24_hours_are_skipped():
    now = T0.replace(hour=1)
    last_ok = {"a": _ago(23, now), "b": _ago(25, now), "c": "junk", "d": 3, "e": _ago(24, now)}
    assert cli._skipped_as_failing(last_ok, [], now) == {"b"}


def test_after_a_worker_outage_nothing_is_skipped():
    now = T0.replace(hour=1)
    assert cli._skipped_as_failing({"a": _ago(30, now), "b": _ago(72, now)}, [], now) == set()


def test_a_company_that_returned_jobs_lately_is_not_skipped():
    now = T0.replace(hour=1)
    last_ok = dict.fromkeys(["partial", "empty", "old", "undated"], _ago(48, now)) | {"live": _ago(1, now)}
    outcomes = [
        {"ts": _ago(25, now), "c": {"old": ["err:ReadTimeout", 5]}},
        {"ts": "junk", "c": {"undated": ["err:ReadTimeout", 5]}},
        {"ts": _ago(24, now), "c": {"partial": ["err:HTTP 404", 5], "empty": ["err:HTTP 404", 0]}},
        {"ts": _ago(1, now), "c": {"partial": ["skip_deadline", 0]}},
        {"ts": _ago(1, now)},
    ]
    assert cli._skipped_as_failing(last_ok, outcomes, now) == {"empty", "old", "undated"}


@pytest.mark.parametrize("jobs,tried", [(3, True), (0, False)])
def test_scheduled_scan_keeps_reading_a_partly_failing_company(tmp_path, monkeypatch, jobs, tried):
    at = T0.replace(hour=1)
    lane = tmp_path / "workday"
    lane.mkdir()
    (lane / "company_outcomes.jsonl").write_text(
        json.dumps({"ts": _ago(1, at), "c": {"W0": ["err:HTTP 404", jobs]}}) + "\n")
    fetched, _, _ = _run_scan(monkeypatch, tmp_path, at=at, last_ok={"W0": _ago(25, at), "W1": _ago(1, at)})
    assert ("W0" in fetched) is tried


def test_scan_skips_a_failing_company_with_its_own_state(tmp_path, monkeypatch):
    at = T0.replace(hour=1)
    last_ok = {"W0": _ago(25, at), "W1": _ago(23, at)}
    fetched, _, outcomes = _run_scan(monkeypatch, tmp_path, at=at, last_ok=last_ok)
    assert fetched == {"W1", "W2"}  # W2 has no record
    assert outcomes["W0"] == ["skip_dead", 0]
    assert cli._read_json(cli.COMPANY_LAST_OK_PATH)["W0"] == last_ok["W0"]


def test_one_successful_read_returns_a_company_to_normal(tmp_path, monkeypatch):
    fetched, _, _ = _run_scan(monkeypatch, tmp_path, last_ok={"W0": _ago(48, T0), "W1": _ago(1, T0)})
    assert "W0" in fetched
    fetched, _, _ = _run_scan(monkeypatch, tmp_path, at=T0 + timedelta(hours=1))
    assert "W0" in fetched


@pytest.mark.parametrize("hour", [0, 1])
@pytest.mark.parametrize("info,state", [({"manual": True, "since": "2099-01-01T00:00:00+00:00"}, "halt_manual"),
                                        ({"reason": "challenge", "since": "2099-01-01T00:00:00+00:00"}, "halt_challenge")])
def test_halts_take_precedence(tmp_path, monkeypatch, hour, info, state):
    at = T0.replace(hour=hour)
    fetched, _, outcomes = _run_scan(monkeypatch, tmp_path, at=at, halted={"W0": info},
                                     last_ok={"W0": _ago(48, at), "W1": _ago(1, at)})
    assert "W0" not in fetched and outcomes["W0"] == [state, 0]


@pytest.mark.parametrize("lane", [None, "workday"])
def test_heartbeat_names_failing_companies(tmp_path, monkeypatch, lane):
    now = datetime.now(timezone.utc)
    d = tmp_path / lane if lane else tmp_path
    d.mkdir(exist_ok=True)
    name, paused = ("W0", "W1") if lane else ("G0", "G1")
    (d / "company_last_ok.json").write_text(json.dumps(
        {name: _ago(30, now), paused: _ago(30, now), "Removed": _ago(30, now),
         ("W2" if lane else "G2"): _ago(1, now)}))
    (d / "halted_companies.json").write_text(json.dumps({paused: {"manual": True, "since": "2099-01-01T00:00:00+00:00"}}))
    monkeypatch.setattr(cli, "load_config", _cfg)
    result = runner.invoke(cli.app, ["heartbeat", "--no-notify", "--db", str(tmp_path / "h.db")], env={"COLUMNS": "300"})
    rows = [line for line in result.output.splitlines() if "failing over 24 h" in line.lower()]
    assert len(rows) == 2, result.output
    row = rows[1 if lane else 0]
    assert f"1: {name}" in row and "Removed" not in row
