"""Workday paging / whole-board listing / pacing, and the bot-challenge reaction
(request_with_retry -> adapter -> scheduler lane stop -> halts, strikes, caution file)."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import respx
from conftest import hook_url
from test_adapters import _FACETS, _WD_URL
from test_scheduler import T0, Probe, _wd, cfg_with, co, pol, run
from test_scheduler import job as fake_job
from typer.testing import CliRunner

from jobhunt import cli, health, pipeline, scheduler
from jobhunt.adapters import base, workday
from jobhunt.adapters.workday import WHOLE_BOARD_MAX_POSTED_DAYS, WorkdayAdapter, posted_days
from jobhunt.config import load_config
from jobhunt.models import CompanyConfig, Job

runner = CliRunner()
BASE = "https://acme.wd5.myworkdayjobs.com/careers"


def acme(**kw):
    return CompanyConfig(name="Acme", ats="workday", tenant="acme", wd="wd5", site="careers", **kw)


def posting(i, posted="Posted Today"):
    p = {"title": "Software Engineer Intern", "externalPath": f"/job/X_R{i}",
         "locationsText": "Toronto", "bulletFields": [f"R{i}"]}
    if posted is not None:
        p["postedOn"] = posted
    return p


def challenge_response(status=429):
    return httpx.Response(status, headers={"cf-mitigated": "challenge"}, text="<html>challenge</html>")


def challenge_exc():
    req = httpx.Request("POST", "https://a.example/x")
    return base.BotChallenge("bot challenge 429", request=req, response=challenge_response())


# ---- item 1: repeated page ---------------------------------------------------


@respx.mock
def test_search_stops_on_a_repeated_page():
    route = respx.post(_WD_URL).mock(return_value=httpx.Response(
        200, json={"total": 20, "jobPostings": [posting(i) for i in range(20)]}))
    jobs = WorkdayAdapter(client=httpx.Client())._search(_WD_URL, BASE, acme(), "software intern")
    assert route.call_count == 2 and len(jobs) == 20


# ---- item 2: whole-board listing ---------------------------------------------


def _board(n, total=None, posted="Posted Today", facets=None):
    """A fake n-job board; the discovery page (no appliedFacets, offset 0) carries total + facets."""
    seen = []

    def responder(request):
        body = json.loads(request.content)
        seen.append(body)
        page = [posting(i, posted) for i in range(n)][body["offset"]: body["offset"] + 20]
        out = {"total": n if total is None else total, "jobPostings": page}
        if body["offset"] == 0 and not body["appliedFacets"]:
            out["facets"] = facets or []
        return httpx.Response(200, json=out)

    return responder, seen


@respx.mock
def test_small_board_without_intern_facet_is_listed_whole():
    responder, seen = _board(25)
    respx.post(_WD_URL).mock(side_effect=responder)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(acme())
    assert len(jobs) == 25 and len(seen) == 2
    assert [b["offset"] for b in seen] == [0, 20] and all(b["searchText"] == "" for b in seen)


@respx.mock
def test_board_of_exactly_small_board_max_is_listed_whole_in_50_requests():
    responder, seen = _board(1000)
    respx.post(_WD_URL).mock(side_effect=responder)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(acme())
    assert len(jobs) == 1000 and len(seen) == 50
    assert all(b["searchText"] == "" for b in seen)


@respx.mock
def test_board_over_small_board_max_uses_term_searches():
    responder, seen = _board(25, total=workday.SMALL_BOARD_MAX + 1)
    respx.post(_WD_URL).mock(side_effect=responder)
    WorkdayAdapter(client=httpx.Client()).fetch(acme())
    assert {b["searchText"] for b in seen} == {"", *workday.SEARCH_TERMS}


@respx.mock
def test_discovery_posting_without_posted_on_uses_term_searches():
    def responder(request):
        body = json.loads(request.content)
        if not body["searchText"]:
            return httpx.Response(200, json={"total": 3, "facets": [], "jobPostings": [
                posting(1), posting(2, posted=None)]})
        return httpx.Response(200, json={"jobPostings": []})

    route = respx.post(_WD_URL).mock(side_effect=responder)
    WorkdayAdapter(client=httpx.Client()).fetch(acme())
    assert route.call_count == 1 + len(workday.SEARCH_TERMS)


@respx.mock
@pytest.mark.parametrize("kw", [{"workday_facets": False}, {"workday_search_terms": ["intern"]}])
def test_opt_outs_keep_the_term_searches(kw):
    responder, seen = _board(25)
    respx.post(_WD_URL).mock(side_effect=responder)
    WorkdayAdapter(client=httpx.Client()).fetch(acme(**kw))
    terms = kw.get("workday_search_terms") or workday.SEARCH_TERMS
    assert {b["searchText"] for b in seen} - {""} == set(terms)
    discovery = [b for b in seen if b["searchText"] == ""]
    assert len(discovery) == (0 if "workday_facets" in kw else 1)  # no discovery request when facets are off


@respx.mock
def test_intern_facet_path_is_unchanged():
    responder, seen = _board(25, facets=_FACETS)
    respx.post(_WD_URL).mock(side_effect=responder)
    WorkdayAdapter(client=httpx.Client()).fetch(acme())
    facet_bodies = [b for b in seen if b["appliedFacets"]]
    assert len(seen) == 1 + len(facet_bodies) and facet_bodies[0]["appliedFacets"] == {
        "workerSubType": ["intern-ft", "coop-ft"]}
    assert all(b["searchText"] == "" for b in seen)


@respx.mock
def test_whole_board_pages_with_the_applied_facets_and_stops_at_total():
    facet = {"locationCountry": ["ca"]}

    def responder(request):
        body = json.loads(request.content)
        assert body["appliedFacets"] == facet
        return httpx.Response(200, json={"total": 40, "facets": [], "jobPostings": [
            posting(body["offset"] + i) for i in range(20)]})

    route = respx.post(_WD_URL).mock(side_effect=responder)
    jobs = WorkdayAdapter(client=httpx.Client()).fetch(acme(workday_applied_facets=facet))
    assert route.call_count == 2 and len(jobs) == 40  # discovery + offset 20; total reached


@respx.mock
def test_whole_board_stale_guard():
    posts = [posting(1, "Posted 30+ Days Ago"), posting(2, "Posted 3 Days Ago"),
             posting(3, f"Posted {WHOLE_BOARD_MAX_POSTED_DAYS + 1} Days Ago"),
             posting(4, "Posted Today"), posting(5, f"Posted {WHOLE_BOARD_MAX_POSTED_DAYS - 4} Days Ago")]
    respx.post(_WD_URL).mock(return_value=httpx.Response(
        200, json={"total": 5, "facets": [], "jobPostings": posts}))
    jobs = {j.external_id: j for j in WorkdayAdapter(client=httpx.Client()).fetch(acme())}
    old = jobs["R1"].posted_at
    from jobhunt.matcher import is_date_only, is_fresh

    assert old is not None and is_date_only(old) and not is_fresh(jobs["R1"], 360)
    assert jobs["R3"].posted_at is not None
    assert jobs["R2"].posted_at is None and jobs["R4"].posted_at is None
    assert jobs["R5"].posted_at is None  # inside the window: boundary is days > MAX
    assert is_fresh(jobs["R2"], 360)


@pytest.mark.parametrize("text,days", [
    ("Posted Today", 0), ("posted yesterday", 1), ("Posted 2 Days Ago", 2), ("POSTED 7 DAYS AGO", 7),
    ("Posted 30+ Days Ago", 31), ("Posted 1 Day Ago", 1), ("Posted last week", None), ("", None),
    (None, None), ("Today", None),
])
def test_posted_days(text, days):
    assert posted_days(text) == days


# ---- item 3: pacing ----------------------------------------------------------


def test_request_gap_is_jittered_and_doubled_in_caution(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(workday.time, "sleep", sleeps.append)
    monkeypatch.setattr(workday, "REQUEST_GAP", (0.5, 0.5))
    base.begin_scan()
    workday._pace()
    base.STATS.caution("workday")
    workday._pace()
    assert sleeps == [0.5, 1.0]
    base.begin_scan()
    assert not base.STATS.in_caution("workday")  # cleared with the per-scan stats
    assert workday.SEARCH_CONCURRENCY == 1 and workday.REQUEST_GAP == (0.5, 0.5)


@respx.mock
def test_every_workday_request_is_paced(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(workday.time, "sleep", sleeps.append)
    responder, seen = _board(25)
    respx.post(_WD_URL).mock(side_effect=responder)
    WorkdayAdapter(client=httpx.Client()).fetch(acme())
    assert len(sleeps) == len(seen) == 2
    respx.get("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/careers/job/X_R1").mock(
        return_value=httpx.Response(200, json={}))
    workday.resolve_locations(BASE + "/job/X_R1")
    assert len(sleeps) == 3


# ---- item 4: a bot challenge is not retried ----------------------------------


@respx.mock
@pytest.mark.parametrize("status", [429, 403])
def test_request_with_retry_raises_bot_challenge_after_one_request(monkeypatch, status):
    monkeypatch.setattr(base.time, "sleep", lambda s: pytest.fail("slept before a challenge"))
    base.begin_scan()
    route = respx.get("https://x.example/a").mock(return_value=httpx.Response(
        status, headers={"CF-Mitigated": "Challenge"}))
    with pytest.raises(base.BotChallenge) as ei:
        base.request_with_retry(httpx.Client(), "GET", "https://x.example/a")
    assert route.call_count == 1 and ei.value.response.status_code == status
    assert base.STATS.count("x.example", "requests") == 1


@respx.mock
def test_plain_429_still_retries(monkeypatch):
    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    route = respx.get("https://x.example/a").mock(return_value=httpx.Response(429))
    with pytest.raises(httpx.HTTPStatusError) as ei:
        base.request_with_retry(httpx.Client(), "GET", "https://x.example/a")
    assert route.call_count == 3 and not isinstance(ei.value, base.BotChallenge)


@respx.mock
def test_workday_fetch_makes_one_request_on_a_challenge(monkeypatch):
    monkeypatch.setattr(workday.time, "sleep", lambda s: s and pytest.fail("cooled off after a challenge"))
    main = respx.post(_WD_URL).mock(return_value=challenge_response())
    alt = respx.post(url__regex=r".*myworkdaysite\.com.*").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(base.BotChallenge):
        WorkdayAdapter(client=httpx.Client()).fetch(acme(workday_extra_sites=["campus"]))
    assert main.call_count == 1 and alt.call_count == 0
    assert scheduler.error_class_of(base.BotChallenge("x", request=httpx.Request("GET", "https://a"),
                                                      response=challenge_response())) == "challenge"


@respx.mock
def test_workday_challenge_on_a_520_status_does_not_use_the_fallback(monkeypatch):
    main = respx.post(_WD_URL).mock(return_value=challenge_response(status=522))
    alt = respx.post(url__regex=r".*myworkdaysite\.com.*").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(base.BotChallenge):
        WorkdayAdapter(client=httpx.Client()).fetch(acme())
    assert main.call_count == 1 and alt.call_count == 0


@respx.mock
def test_detail_requests_make_one_request_on_a_challenge():
    url = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/careers/job/X_R1"
    route = respx.get(url).mock(return_value=challenge_response())
    assert workday.resolve_locations(BASE + "/job/X_R1") is None
    assert workday.fetch_description(BASE + "/job/X_R1") is None
    assert route.call_count == 2


# ---- item 5: lane-wide reaction ----------------------------------------------


def fetcher(challenged: set[str]):
    def fetch(company, errors):
        if company.name in challenged:
            raise challenge_exc()
        return []
    return fetch


def test_first_challenge_cautions_the_ats_and_the_stop_defers_the_rest(conn):
    names = [c.name for c in _wd(8)]
    called: list[str] = []

    def fetch(company, errors):
        called.append(company.name)
        if company.ats == "workday":
            raise challenge_exc()
        return []

    lever = [CompanyConfig(name="L", ats="lever", slug="l")]
    _, _, rep = run(conn, pol(challenge_stop_after=3), _wd(8) + lever, fetch)
    assert called.count("L") == 1 and [n for n in called if n in names] == names[:3]
    assert rep.challenge_stopped == ["workday"] and rep.deferred == names[3:]
    assert rep.skipped == dict.fromkeys(names[3:], "wave")
    assert rep.to_dict()["challenge_stopped"] == ["workday"]
    assert [c["error"] for c in rep.companies if c["name"] in names] == ["challenge"] * 3
    assert [c["error"] for c in rep.companies if c["name"] == "L"] == [None]
    assert base.STATS.in_caution("workday") and not base.STATS.in_caution("lever")


def test_challenges_below_the_limit_stop_nothing(conn):
    _, _, rep = run(conn, pol(challenge_stop_after=5), _wd(4), fetcher({"w0"}))
    assert rep.challenge_stopped == [] and rep.deferred == [] and rep.scanned == 4
    assert base.STATS.in_caution("workday")


def test_a_steady_challenge_rate_never_stops_the_ats(conn):
    wd = _wd(16)
    bad = {"w1", "w5", "w9", "w13"}  # 4 challenged among 12 clean ones
    _, _, rep = run(conn, pol(), wd, fetcher(bad))
    assert rep.challenge_stopped == [] and rep.deferred == [] and rep.scanned == 16


def test_a_wave_of_eight_challenges_in_a_row_stops_the_ats(conn):
    names = [c.name for c in _wd(14)]
    _, _, rep = run(conn, pol(), _wd(14), fetcher(set(names[:8])))
    assert rep.challenge_stopped == ["workday"] and rep.deferred == names[8:]


def test_seven_of_ten_do_not_stop_but_the_next_challenge_does(conn):
    names = [c.name for c in _wd(13)]
    # window of 10 after w9: 3 clean + 7 challenged; w10 challenged makes 8 of the last 10
    _, _, rep = run(conn, pol(max_workers=1), _wd(13), fetcher(set(names[3:11])))
    assert rep.challenge_stopped == ["workday"] and rep.deferred == names[11:]
    _, _, rep = run(conn, pol(max_workers=1), _wd(13), fetcher(set(names[3:10])))
    assert rep.challenge_stopped == [] and rep.deferred == []


# ---- caution effects ---------------------------------------------------------


def test_resolve_opaque_locations_makes_no_request_in_caution(conn):
    job = Job(source="workday", company="A", external_id="1", title="t", url=BASE + "/job/X_R1",
              location="2 Locations")
    calls: list[str] = []
    base.begin_scan()
    base.STATS.caution("workday")
    assert pipeline.resolve_opaque_locations(conn, [job], lambda u: calls.append(u) or "Canada") == 0
    assert calls == []
    base.begin_scan()
    assert pipeline.resolve_opaque_locations(conn, [job], lambda u: calls.append(u) or "Canada") == 1


@respx.mock
def test_workday_description_makes_no_request_in_caution():
    from jobhunt import llm_tiebreak

    url = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/careers/job/X_R1"
    route = respx.get(url).mock(return_value=httpx.Response(200, json={"jobPostingInfo": {
        "jobDescription": "<p>hello</p>"}}))
    job = Job(source="workday", company="A", external_id="1", title="t", url=BASE + "/job/X_R1")
    base.begin_scan()
    assert llm_tiebreak._workday_description(job) == "hello" and route.call_count == 1
    base.STATS.caution("workday")
    assert llm_tiebreak._workday_description(job) is None and route.call_count == 1


# ---- item 6: halts, strikes, ping --------------------------------------------


def challenge_report(*names, ats="workday", stopped=()):
    rep = scheduler.ScanReport()
    rep.companies = [{"name": n, "host": f"{n.lower()}.wd5.myworkdayjobs.com", "ats": ats,
                      "error": "challenge", "jobs": 0} for n in names]
    rep.challenge_stopped = list(stopped)
    return rep


def pings(monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_admin_status", lambda t, f, c: sent.append((t, dict(f), c)) or True)
    return sent


def test_strikes_count_up_with_a_flat_cooloff_and_a_clean_fetch_clears_them(monkeypatch):
    sent = pings(monkeypatch)
    halted: dict = {}
    for n, ordinal in enumerate(["1st", "2nd", "3rd", "4th"], start=1):
        cli._challenge_followup(challenge_report("NVIDIA", stopped=["workday"]), halted)
        assert halted["NVIDIA"]["strikes"] == n and halted["NVIDIA"]["reason"] == "challenge"
        assert sent[-1][1]["Companies"] == f"NVIDIA ({ordinal} scan in a row)"
        assert cli._halt_duration(halted["NVIDIA"]) == timedelta(minutes=30)
    assert json.loads(cli.CHALLENGE_STRIKES_PATH.read_text()) == {"NVIDIA": 4}
    ok = scheduler.ScanReport()
    ok.companies = [{"name": "NVIDIA", "host": "h", "ats": "workday", "error": None, "jobs": 3}]
    cli._challenge_followup(ok, halted)
    assert json.loads(cli.CHALLENGE_STRIKES_PATH.read_text()) == {}
    assert len(sent) == 4  # a clean scan pings nothing


def test_halt_expiry_per_kind():
    now = datetime.now(timezone.utc)

    def info(hours_ago, **kw):
        return {"since": (now - timedelta(hours=hours_ago)).isoformat(), "host": "h", **kw}

    ch = lambda strikes: {"reason": "challenge", "strikes": strikes}  # noqa: E731
    for strikes in (1, 2, 9):  # the cool-off is flat: 30 min whatever the strike count
        assert not cli._halt_expired(info(29 / 60, **ch(strikes)))
        assert cli._halt_expired(info(31 / 60, **ch(strikes)))
    assert cli._halt_expired(info(1.1)) and not cli._halt_expired(info(0.9))  # plain 429 halt: 1 h
    assert not cli._halt_expired({"since": (now + timedelta(days=3650)).isoformat(), "manual": "x"})
    assert cli._halt_expired({"reason": "challenge"})  # no `since`: counts as old


def test_one_red_ping_and_no_429_ping_for_challenged_companies(monkeypatch):
    report = challenge_report("A", "B", stopped=["workday"])
    report.hosts = {c["host"]: {"429": 9} for c in report.companies}
    monkeypatch.setenv("ADMIN_WEBHOOK_URL", hook_url(9))
    halted: dict = {}
    with respx.mock() as m:
        admin = m.post(url__regex=r".*/api/webhooks/0+9/.*").respond(204)
        cli._challenge_followup(report, halted)
        cli._rate_limit_followup(report, [], halted)
    assert admin.call_count == 1 and set(halted) == {"A", "B"}
    embed = json.loads(admin.calls[0].request.content)["embeds"][0]
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert embed["title"] == "🛑 Bot challenge: 2 companies" and embed["color"] == 0xE74C3C
    assert fields["Companies"] == "A (1st scan in a row), B (1st scan in a row)"
    assert fields["Hosts"] == "a.wd5.myworkdayjobs.com, b.wd5.myworkdayjobs.com"
    assert fields["What happens"].startswith("No retries were sent. Postings fetched before the challenge were kept.")
    assert fields["What happens"].endswith("workday was stopped for this scan: 2 of the last 2 tenants were challenged.")
    assert json.loads(cli.CHALLENGE_CAUTION_PATH.read_text()).keys() == {"workday"}


def test_single_challenges_halt_and_count_but_send_no_ping(monkeypatch):
    sent = pings(monkeypatch)
    halted: dict = {}
    cli._challenge_followup(challenge_report("A"), halted)
    assert sent == [] and halted["A"]["strikes"] == 1 and "A" in cli.HALTED_PATH.read_text()
    assert not cli.CHALLENGE_CAUTION_PATH.exists()
    cli._challenge_followup(challenge_report("A", stopped=["workday"]), halted)
    assert len(sent) == 1 and sent[0][0] == "🛑 Bot challenge: 1 company"
    assert sent[0][1]["Companies"] == "A (2nd scan in a row)"


def test_manual_entries_untouched_and_halted_list_shows_reason_and_resume(tmp_path):
    now = datetime.now(timezone.utc)
    halted = {"A": {"since": now.isoformat(), "host": "a", "reason": "challenge", "strikes": 2},
              "B": {"since": (now + timedelta(days=3650)).isoformat(), "host": "b", "manual": "x"},
              "C": {"since": now.isoformat(), "host": "c"}}
    cli.HALTED_PATH.write_text(json.dumps(halted))
    cli._challenge_followup(challenge_report("D"), halted2 := dict(halted))
    assert halted2["B"] == halted["B"] and halted2["C"] == halted["C"]
    out = runner.invoke(cli.app, ["halted", "list"], env={"COLUMNS": "200"}).output
    assert "challenge strike 2" in out and "manual" in out and "rate limit" in out
    assert (now + cli.CHALLENGE_COOLOFF).isoformat()[:16] in out
    # resuming a challenge entry leaves its strikes alone
    cli.CHALLENGE_STRIKES_PATH.write_text(json.dumps({"A": 2}))
    assert runner.invoke(cli.app, ["halted", "resume", "A"]).exit_code == 0
    assert json.loads(cli.CHALLENGE_STRIKES_PATH.read_text()) == {"A": 2}


def test_scan_start_message_is_truthful_per_kind(tmp_path, monkeypatch):
    seen: list[list[str]] = []

    def fake_ingest(cfg, conn, errors, companies, report=None, **k):
        seen.append([c.name for c in companies])
        report.hosts, report.companies = {}, []
        return []

    monkeypatch.setattr(cli.pipeline, "ingest", fake_ingest)
    monkeypatch.setattr(cli, "LAST_RUN_PATH", tmp_path / "last_run.json")
    args = ["scan", "--db", str(tmp_path / "scan.db"), "--force", "--no-jitter", "--no-notify"]
    assert runner.invoke(cli.app, args).exit_code == 0
    a, b, c = seen[0][:3]
    now = datetime.now(timezone.utc)
    cli.HALTED_PATH.write_text(json.dumps({
        a: {"since": now.isoformat(), "host": "h", "reason": "challenge", "strikes": 1},
        b: {"since": (now + timedelta(days=3650)).isoformat(), "host": "h", "manual": "x"},
        c: {"since": now.isoformat(), "host": "h"}}))
    out = runner.invoke(cli.app, args, env={"COLUMNS": "400"}).output.replace("\n", " ")
    assert f"Paused by hand, skipping: {b}" in out and f"Bot-challenge cool-off, skipping: {a}" in out
    assert f"Rate-limit halt: skipping {c}" in out
    assert not {a, b, c} & set(seen[1])


# ---- item 7: caution carried into the next scan ------------------------------


def test_next_scan_polls_half_of_a_stopped_ats_and_clears_the_entry(tmp_path, monkeypatch):
    seen: list[list] = []
    cfg = load_config()
    cfg.politeness.separate_ats = []  # these tests exercise Workday inside a plain scan
    monkeypatch.setattr(cli, "load_config", lambda: cfg)

    def fake_ingest(cfg, conn, errors, companies, report=None, **k):
        seen.append([c for c in companies])
        report.hosts, report.companies = {}, []
        return []

    monkeypatch.setattr(cli.pipeline, "ingest", fake_ingest)
    monkeypatch.setattr(cli, "LAST_RUN_PATH", tmp_path / "last_run.json")
    args = ["scan", "--db", str(tmp_path / "scan.db"), "--force", "--no-jitter", "--no-notify"]
    assert runner.invoke(cli.app, args).exit_code == 0
    wd = [c.name for c in seen[0] if c.ats == "workday"]
    other = [c.name for c in seen[0] if c.ats != "workday"]
    assert len(wd) > 4
    deferred = wd[-2:]  # the previous scan deferred these: they must be kept (they go first)
    (tmp_path / "last_run.json").write_text(json.dumps({"deferred": deferred}))
    cli.CHALLENGE_CAUTION_PATH.write_text(json.dumps({"workday": "x"}))
    r = runner.invoke(cli.app, args, env={"COLUMNS": "400"})
    assert r.exit_code == 0 and "Bot-challenge caution" in r.output
    kept = [c.name for c in seen[1] if c.ats == "workday"]
    assert len(kept) == math.ceil(len(wd) / 2) and set(deferred) <= set(kept)
    assert sorted(c.name for c in seen[1] if c.ats != "workday") == sorted(other)  # order is shuffled
    assert json.loads(cli.CHALLENGE_CAUTION_PATH.read_text()) == {}
    assert runner.invoke(cli.app, args).exit_code == 0
    assert len([c for c in seen[2] if c.ats == "workday"]) == len(wd)  # entry was cleared


# ---- item 8: history attribution ---------------------------------------------


def test_history_counts_myworkdaysite_requests_under_workday():
    rep = challenge_report("A", stopped=["workday"])
    rep.companies[0]["error"] = None
    rep.hosts = {"a.wd5.myworkdayjobs.com": {"requests": 3}, "wd5.myworkdaysite.com": {"requests": 4}}
    entry = health.build_entry(rep, configured={"workday": 1}, halted=0, llm={}, new_postings=0,
                               eligible=0, alerts_sent=0, alerts_failed=0, now=datetime.now(timezone.utc))
    assert entry["ats"]["workday"]["requests"] == 7 and entry["challenge_stopped"] == ["workday"]
    assert "challenge" not in " ".join(i[0] for i in health.alerts([entry], datetime.now(timezone.utc)))


# ---- end to end through `scan` -----------------------------------------------


@respx.mock
def test_scan_with_challenged_workday_companies_end_to_end(tmp_path, monkeypatch):
    cfg = load_config(Path("config.yaml"), resolved_path=Path("/nonexistent.yaml"))
    cfg.companies = _wd(7)
    cfg.politeness.company_delay_min = cfg.politeness.company_delay_max = 0.0
    cfg.politeness.shuffle_within_tier = False
    cfg.politeness.separate_ats = []
    cfg.politeness.startup_jitter_seconds = 0
    cfg.politeness.challenge_window = cfg.politeness.challenge_stop_after = 5  # 6 of 7 tenants challenged
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(cli, "LAST_RUN_PATH", tmp_path / "last_run.json")
    monkeypatch.setenv("ADMIN_WEBHOOK_URL", hook_url(9))
    routes = {}
    for i in range(7):
        url = f"https://t{i}.wd5.myworkdayjobs.com/wday/cxs/t{i}/s/jobs"
        if i < 6:
            routes[i] = respx.post(url).mock(return_value=challenge_response())
        else:
            routes[i] = respx.post(url).mock(return_value=httpx.Response(200, json={"total": 0, "facets": []}))
    admin = respx.post(url__regex=r".*/api/webhooks/0+9/.*").respond(204)
    args = ["scan", "--db", str(tmp_path / "scan.db"), "--force", "--no-jitter", "--no-notify"]
    assert runner.invoke(cli.app, args).exit_code == 0

    contacted = [i for i in range(6) if routes[i].call_count]
    assert contacted == [0, 1, 2, 3, 4] and all(routes[i].call_count == 1 for i in contacted)
    assert routes[6].call_count == 0  # deferred, not contacted
    halted = json.loads(cli.HALTED_PATH.read_text())
    assert set(halted) == {f"w{i}" for i in range(5)} and halted["w0"]["strikes"] == 1
    assert json.loads(cli.CHALLENGE_STRIKES_PATH.read_text()) == {f"w{i}": 1 for i in range(5)}
    assert set(json.loads(cli.CHALLENGE_CAUTION_PATH.read_text())) == {"workday"}
    assert admin.call_count == 1
    embed = json.loads(admin.calls[0].request.content)["embeds"][0]
    assert embed["title"] == "🛑 Bot challenge: 5 companies"
    line = json.loads(cli.SCAN_HISTORY_PATH.read_text().splitlines()[-1])
    assert line["challenge_stopped"] == ["workday"]
    assert line["failures"]["t0.wd5.myworkdayjobs.com"]["cf_mitigated"] == "challenge"
    last = json.loads((tmp_path / "last_run.json").read_text())
    assert last["deferred"] == ["w5", "w6"] and last["challenge_stopped"] == ["workday"]


# ---- postings fetched before a challenge are kept ----------------------------


@respx.mock
def test_workday_fetch_keeps_the_postings_fetched_before_a_challenge(monkeypatch):
    monkeypatch.setattr(workday.time, "sleep", lambda s: s and pytest.fail("cooled off after a challenge"))

    def responder(request):
        if json.loads(request.content)["offset"] == 0:
            return httpx.Response(200, json={"total": 25, "facets": [],
                                             "jobPostings": [posting(i) for i in range(20)]})
        return challenge_response()

    route = respx.post(_WD_URL).mock(side_effect=responder)
    with pytest.raises(base.BotChallenge) as ei:
        WorkdayAdapter(client=httpx.Client()).fetch(acme())
    assert route.call_count == 2
    assert [j.external_id for j in ei.value.partial] == [f"R{i}" for i in range(20)]


@respx.mock
def test_challenge_on_a_later_phrase_search_keeps_the_earlier_searches():
    terms = workday.SEARCH_TERMS

    def responder(request):
        body = json.loads(request.content)
        if body["searchText"] == terms[1]:
            return challenge_response()
        page = [posting(i) for i in range(3)] if body["searchText"] == terms[0] else []
        return httpx.Response(200, json={"total": workday.SMALL_BOARD_MAX + 1, "facets": [],
                                         "jobPostings": page})

    respx.post(_WD_URL).mock(side_effect=responder)
    with pytest.raises(base.BotChallenge) as ei:
        WorkdayAdapter(client=httpx.Client()).fetch(acme())
    assert [j.external_id for j in ei.value.partial] == ["R0", "R1", "R2"]


@respx.mock
def test_challenge_on_the_second_site_keeps_the_first_sites_postings():
    respx.post(_WD_URL).mock(return_value=httpx.Response(
        200, json={"total": 2, "facets": [], "jobPostings": [posting(1), posting(2)]}))
    other = respx.post("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/campus/jobs").mock(
        return_value=challenge_response())
    with pytest.raises(base.BotChallenge) as ei:
        WorkdayAdapter(client=httpx.Client()).fetch(acme(workday_extra_sites=["campus"]))
    assert other.call_count == 1 and [j.external_id for j in ei.value.partial] == ["R1", "R2"]


def test_fetch_company_returns_the_partial_jobs_and_records_the_challenge(monkeypatch):
    kept = [Job(source="workday", company="Acme", external_id="R1", title="Intern", url=BASE + "/job/X_R1")]

    class Challenged:
        def fetch(self, company):
            exc = challenge_exc()
            exc.partial = kept
            raise exc

        def close(self):
            pass

    monkeypatch.setattr(pipeline, "get_adapter", lambda ats: Challenged())
    errors: list = []
    assert pipeline.fetch_company(acme(), errors) == kept
    assert len(errors) == 1 and errors[0].error_class == "challenge"


def _challenged_fetch(jobs):
    def fetch(company, errors):
        err = scheduler.FetchError(f"{company.name}: challenge")
        err.error_class = "challenge"
        errors.append(err)
        return list(jobs)
    return fetch


def _ingest_challenged(conn, jobs, company="Acme"):
    rep = scheduler.ScanReport()
    errors: list = []
    new = pipeline.ingest(cfg_with(pol()), conn, errors, [co(company)], fetch=_challenged_fetch(jobs),
                          now=T0 + timedelta(hours=1), report=rep)
    return new, rep


def test_ingest_keeps_partial_postings_of_a_known_board(conn):
    run(conn, pol(), [co("Acme")], lambda c, e: [fake_job("Acme", 0)])  # the board is known
    new, rep = _ingest_challenged(conn, [fake_job("Acme", 1), fake_job("Acme", 2)])
    assert {j.external_id for j in new} == {"1", "2"}
    entry = rep.companies[0]
    assert entry["error"] == "challenge" and entry["jobs"] == 2


def test_ingest_stores_nothing_of_a_challenged_unknown_board(conn):
    new, rep = _ingest_challenged(conn, [fake_job("Acme", 1), fake_job("Acme", 2)])
    assert new == [] and rep.companies[0]["error"] == "challenge" and rep.companies[0]["jobs"] == 0
    assert conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0] == 0
