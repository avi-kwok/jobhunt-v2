"""CLI: db init, keygen, subscriber admin, scan without LLM (offline)."""

import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from conftest import hook_url
from typer.testing import CliRunner

from jobhunt import cli, db, health

runner = CliRunner()
TOKEN = "A" * 64


def _add(path, env_val=None, **opts):
    env = {"MY_HOOK": env_val or hook_url(1)}
    args = ["subscriber", "add", "--webhook-env", "MY_HOOK", "--db", path]
    for k, v in opts.items():
        args += [f"--{k}", v]
    return runner.invoke(cli.app, args, env=env)


def test_db_init_and_keygen(tmp_path):
    r = runner.invoke(cli.app, ["db", "init", "--db", str(tmp_path / "x.db")])
    assert r.exit_code == 0 and "version=6" in r.output
    r = runner.invoke(cli.app, ["keygen"])
    assert r.exit_code == 0
    from jobhunt import crypto

    crypto.require_key(r.output.strip())


def test_subscriber_add_list_remove_never_prints_url(tmp_path):
    path = str(tmp_path / "v2.db")
    outputs = []
    r = _add(path, countries="US", levels="coop")
    outputs.append(r.output)
    assert r.exit_code == 0, r.output
    r2 = _add(path)  # same webhook again
    outputs.append(r2.output)
    assert r2.exit_code == 1 and "already subscribed" in r2.output
    lst = runner.invoke(cli.app, ["subscriber", "list", "--db", path])
    outputs.append(lst.output)
    assert lst.exit_code == 0 and "active" in lst.output and "...0001" in lst.output.replace(" ", "")
    conn = db.connect(path)
    sub = db.list_subscribers(conn)[0]
    conn.close()
    assert sub.status == "active" and sub.activated_at
    assert sub.countries == ["US"] and sub.levels == ["coop"]
    assert hook_url(1) not in sub.webhook_enc
    rm = runner.invoke(cli.app, ["subscriber", "remove", str(sub.id), "--db", path])
    outputs.append(rm.output)
    assert rm.exit_code == 0
    assert runner.invoke(cli.app, ["subscriber", "remove", "999", "--db", path]).exit_code == 1
    blob = "\n".join(outputs)
    assert "discord.com/api/webhooks" not in blob and "AAAAAAAA" not in blob


def test_subscriber_add_rejects_bad_input(tmp_path):
    path = str(tmp_path / "v2.db")
    r = _add(path, env_val="https://evil.com/api/webhooks/1/2")
    assert r.exit_code == 2 and "evil.com" not in r.output
    assert _add(path, countries="FR").exit_code == 2
    assert _add(path, levels="fulltime").exit_code == 2
    r = runner.invoke(cli.app, ["subscriber", "add", "--webhook-env", "NOPE", "--db", path])
    assert r.exit_code == 2


def test_subscriber_add_without_key_fails_clearly(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBHUNT_SECRET_KEY")
    r = _add(str(tmp_path / "v2.db"))
    assert r.exit_code == 2 and "JOBHUNT_SECRET_KEY" in r.output
    assert "discord.com/api" not in r.output


def test_scan_has_no_llm_surface():
    import inspect

    src = inspect.getsource(cli.scan)
    for banned in ("llm_match", "BudgetGuard", "use_llm_filter", "ANTHROPIC", "get_api_key"):
        assert banned not in src
    from jobhunt import matcher

    assert not hasattr(matcher, "llm_match")


def test_db_option_defaults_defer_to_database_url():
    import typer.main

    cmd = typer.main.get_command(cli.app)
    for name in ("scan", "heartbeat", "list-matches"):
        opt = next(p for p in cmd.commands[name].params if p.name == "db_path")
        assert opt.default is None


def test_scan_survives_bad_subscriber_row_and_leaks_no_url(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from conftest import make_sub

    from jobhunt.classify import Classification
    from jobhunt.models import Job

    path = str(tmp_path / "scan.db")
    now = datetime.now(timezone.utc)
    conn = db.connect(path)
    bad = make_sub(conn, 1, activated_at=now - timedelta(days=1))
    good = make_sub(conn, 2, activated_at=now - timedelta(days=1))
    conn.execute("UPDATE subscribers SET webhook_enc='garbage' WHERE id=?", (bad,))
    conn.commit()
    job = Job(source="x", company="Acme", external_id="1", title="SWE Intern",
              url="https://x/1", location="Toronto, ON")
    db.insert_new_postings(conn, [job], seen_at=db.to_iso(now))
    db.upsert_tags(conn, job.uid, Classification(eligible=True, level="internship",
                                                 countries=["CA"]))
    conn.close()

    monkeypatch.setattr(cli.pipeline, "ingest", lambda *a, **k: [])
    sent = []

    class FakeNotifier:
        def __init__(self, url):
            sent.append(url)

        def send_embeds(self, embeds):
            pass

    real_deliver = cli.pipeline.deliver
    monkeypatch.setattr(
        cli.pipeline, "deliver",
        lambda *a, **k: real_deliver(*a, **{**k, "notifier_factory": FakeNotifier}),
    )
    r = runner.invoke(cli.app, ["scan", "--db", path, "--force", "--no-jitter"])
    assert r.exit_code == 0, r.output
    assert "discord.com/api/webhooks" not in r.output
    conn = db.connect(path)
    assert db.get_subscriber(conn, bad).status == "disabled"
    assert db.get_subscriber(conn, good).status == "active"
    assert db.delivery_status(conn, good, job.uid) == "sent"
    conn.close()
    assert len(sent) == 1


def _scan_setup(tmp_path, monkeypatch, n=2):
    from datetime import datetime, timedelta, timezone

    from conftest import make_sub

    from jobhunt.classify import Classification
    from jobhunt.models import Job

    path = str(tmp_path / "scan.db")
    now = datetime.now(timezone.utc)
    conn = db.connect(path)
    ids = [make_sub(conn, i + 1, activated_at=now - timedelta(days=1)) for i in range(n)]
    job = Job(source="x", company="Acme", external_id="1", title="SWE Intern",
              url="https://x/1", location="Toronto, ON")
    db.insert_new_postings(conn, [job], seen_at=db.to_iso(now))
    db.upsert_tags(conn, job.uid, Classification(eligible=True, level="internship",
                                                 countries=["CA"]))
    conn.close()
    monkeypatch.setattr(cli.pipeline, "ingest", lambda *a, **k: [])
    real_deliver = cli.pipeline.deliver

    class FakeNotifier:
        def __init__(self, url):
            pass

        def send_embeds(self, embeds):
            pass

    monkeypatch.setattr(
        cli.pipeline, "deliver",
        lambda *a, **k: real_deliver(*a, **{**k, "notifier_factory": FakeNotifier}),
    )
    return path, ids


def test_scan_wrong_worker_key_disables_nobody(tmp_path, monkeypatch):
    import base64

    path, ids = _scan_setup(tmp_path, monkeypatch)
    monkeypatch.setenv("JOBHUNT_SECRET_KEY", base64.urlsafe_b64encode(b"\x07" * 32).decode())
    r = runner.invoke(cli.app, ["scan", "--db", path, "--force", "--no-jitter"])
    assert r.exit_code != 0
    assert r.exit_code == 3 and "No subscriber disabled" in r.output
    conn = db.connect(path)
    assert [db.get_subscriber(conn, i).status for i in ids] == ["active", "active"]
    conn.close()


def test_scan_error_text_with_markup_does_not_crash(tmp_path, monkeypatch):
    path, _ = _scan_setup(tmp_path, monkeypatch, n=1)
    monkeypatch.setattr(cli.pipeline, "ingest",
                        lambda cfg, conn, errors, resolved, **kw: errors.append("board boom [/x] [red]") or [])
    r = runner.invoke(cli.app, ["scan", "--db", path, "--force", "--no-jitter"])
    assert r.exit_code == 0, r.output
    assert "[/x]" in r.output


def test_feedback_list_prints_user_text_literally(tmp_path):
    path = str(tmp_path / "fb.db")
    c = db.connect(path)
    db.add_feedback(c, "[red]loud[/red]", "", "bell\x1b[2J")
    c.close()
    r = runner.invoke(cli.app, ["feedback", "list", "--db", path])
    assert r.exit_code == 0
    assert "[red]loud[/red]" in r.output and "\x1b" not in r.output


def test_broadcast_sends_green_embed_and_disables_deleted_webhooks(tmp_path):
    import json

    import respx

    path = str(tmp_path / "v2.db")
    for n in (1, 2, 3):
        assert _add(path, env_val=hook_url(n)).exit_code == 0
    msg = tmp_path / "msg.md"
    msg.write_text("Hello **all**\n\nline two\n")
    with respx.mock() as m:
        ok = m.post(url__regex=r".*/api/webhooks/0+1/.*").respond(204)
        m.post(url__regex=r".*/api/webhooks/0+2/.*").respond(404)
        m.post(url__regex=r".*/api/webhooks/0+3/.*").respond(204)
        r = runner.invoke(cli.app, ["broadcast", str(msg), "--yes", "--db", path])
    assert r.exit_code == 1 and "sent to 2" in r.output and "B" * 20 not in r.output.replace("\n", "")
    body = json.loads(ok.calls[0].request.content)
    assert body["embeds"] == [{"description": "Hello **all**\n\nline two\n\n" + cli.FEEDBACK_LINE, "color": 0x2ECC71,
                               "footer": {"text": cli.BROADCAST_FOOTER}}]
    assert body["allowed_mentions"] == {"parse": []}
    conn = db.connect(path)
    assert {s.id: s.status for s in db.list_subscribers(conn)}[2] == "disabled"
    conn.close()


def test_broadcast_needs_yes_unless_targeted(tmp_path):
    import json

    import respx

    path = str(tmp_path / "v2.db")
    for n in (1, 2):
        assert _add(path, env_val=hook_url(n)).exit_code == 0
    msg = tmp_path / "msg.md"
    msg.write_text("hi")
    with respx.mock() as m:
        route = m.post(url__regex=r".*/api/webhooks/.*").respond(204)
        assert runner.invoke(cli.app, ["broadcast", str(msg), "--db", path]).exit_code == 2
        assert route.call_count == 0
        r = runner.invoke(cli.app, ["broadcast", str(msg), "--to", "1", "--to", "9",
                                    "--title", "A note", "--db", path])
    assert r.exit_code == 0 and route.call_count == 1 and "[9]" in r.output
    assert json.loads(route.calls[0].request.content)["embeds"][0]["title"] == "A note"
    assert runner.invoke(cli.app, ["broadcast", str(msg), "--to", "1", "--title", "t" * 257,
                                   "--db", path]).exit_code == 2
    msg.write_text("x" * 4097)
    assert runner.invoke(cli.app, ["broadcast", str(msg), "--to", "1", "--db", path]).exit_code == 2
    msg.write_text("x" * (4096 - len(cli.FEEDBACK_LINE) - 2))  # fits only without the line
    with respx.mock() as m:
        m.post(url__regex=r".*/api/webhooks/.*").respond(204)
        assert runner.invoke(cli.app, ["broadcast", str(msg), "--to", "1", "--db", path]).exit_code == 0
    msg.write_text("x" * (4096 - len(cli.FEEDBACK_LINE) - 1))
    assert runner.invoke(cli.app, ["broadcast", str(msg), "--to", "1", "--db", path]).exit_code == 2


def test_announcement_body_appends_feedback_line_once():
    assert cli._announcement_body("hi") == "hi\n\n" + cli.FEEDBACK_LINE
    own = "tell us at https://jobhunt.avikwok.dev/feedback"
    assert cli._announcement_body(own) == own


def test_broadcast_skips_subscribers_opted_out_of_updates(tmp_path):
    import respx

    path = str(tmp_path / "v2.db")
    for n in (1, 2):
        assert _add(path, env_val=hook_url(n)).exit_code == 0
    conn = db.connect(path)
    db.set_updates_opt_out(conn, 2, True)
    conn.close()
    msg = tmp_path / "msg.md"
    msg.write_text("hi")
    with respx.mock(assert_all_called=False) as m:
        one = m.post(url__regex=r".*/api/webhooks/0+1/.*").respond(204)
        two = m.post(url__regex=r".*/api/webhooks/0+2/.*").respond(204)
        r = runner.invoke(cli.app, ["broadcast", str(msg), "--yes", "--db", path])
    assert r.exit_code == 0 and one.call_count == 1 and two.call_count == 0
    assert "Opted out of updates, skipped: [2]" in r.output and "sent to 1" in r.output


def test_rate_limit_warns_before_and_halts_only_the_limited_company(tmp_path, monkeypatch):
    import json

    import respx

    host = "api.smartrecruiters.com"
    seen: list[list[str]] = []
    plan = iter([
        ({host: {"429": 3}}, None),  # scan 1: 3 429s, retries got through -> warning only
        ({host: {"429": 5}}, None),  # scan 2: same, within 24 h -> no second warning
        ({host: {"429": 9}}, "HTTP 429"),  # scan 3: first company's fetch fails -> halted
        ({}, None),  # scan 4: that company skipped, the rest of the host still polled
    ])

    def fake_ingest(cfg, conn, errors, companies, report=None, **k):
        on_host = [c for c in companies if cli.scheduler.host_key(c) == host]
        seen.append([c.name for c in on_host])
        report.hosts, err = next(plan)
        report.companies = [{"name": c.name, "host": host, "error": err if i == 0 else None}
                            for i, c in enumerate(on_host)]
        return []

    monkeypatch.setattr(cli.pipeline, "ingest", fake_ingest)
    monkeypatch.setenv("ADMIN_WEBHOOK_URL", hook_url(9))
    args = ["scan", "--db", str(tmp_path / "scan.db"), "--force", "--no-jitter", "--no-notify"]
    with respx.mock() as m:
        admin = m.post(url__regex=r".*/api/webhooks/0+9/.*").respond(204)
        for _ in range(4):
            assert runner.invoke(cli.app, args).exit_code == 0
    assert len(seen[0]) > 1, "config has several SmartRecruiters API companies"
    limited = seen[0][0]
    assert admin.call_count == 2  # one early warning, then one red halt ping
    embed = json.loads(admin.calls[0].request.content)["embeds"][0]
    assert host in embed["title"] and "Close to a rate limit" in embed["title"]
    halt_embed = json.loads(admin.calls[1].request.content)["embeds"][0]
    assert halt_embed["title"] == "🛑 Halted 1 company (HTTP 429)" and halt_embed["color"] == 0xE74C3C
    assert set(json.loads(cli.HALTED_PATH.read_text())) == {limited}
    assert limited not in seen[3] and set(seen[3]) == set(seen[0]) - {limited}

    assert limited in runner.invoke(cli.app, ["halted", "list"]).output
    assert runner.invoke(cli.app, ["halted", "resume", limited]).exit_code == 0
    assert json.loads(cli.HALTED_PATH.read_text()) == {}
    assert runner.invoke(cli.app, ["halted", "resume", limited]).exit_code == 1


def test_halt_ping_once_per_scan_and_suppresses_yellow_warnings(tmp_path, monkeypatch):
    import json

    import respx

    report = cli.scheduler.ScanReport()
    report.hosts = {"h1": {"429": 9}, "h2": {"429": 9}}
    report.companies = [{"name": n, "host": h, "error": "HTTP 429"} for n, h in (("A", "h1"), ("B", "h2"))]
    monkeypatch.setenv("ADMIN_WEBHOOK_URL", hook_url(9))
    halted: dict = {}
    with respx.mock() as m:
        admin = m.post(url__regex=r".*/api/webhooks/0+9/.*").respond(204)
        cli._rate_limit_followup(report, [], halted)
    assert admin.call_count == 1 and set(halted) == {"A", "B"}
    embed = json.loads(admin.calls[0].request.content)["embeds"][0]
    assert embed["title"] == "🛑 Halted 2 companies (HTTP 429)"
    assert {f["name"]: f["value"] for f in embed["fields"]}["Hosts"] == "h1, h2"


def test_halts_auto_resume_after_six_hours_and_resume_all(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timedelta, timezone

    seen: list[list[str]] = []

    def fake_ingest(cfg, conn, errors, companies, report=None, **k):
        seen.append([c.name for c in companies])
        report.hosts, report.companies = {}, []
        return []

    monkeypatch.setattr(cli.pipeline, "ingest", fake_ingest)
    args = ["scan", "--db", str(tmp_path / "scan.db"), "--force", "--no-jitter", "--no-notify"]
    assert runner.invoke(cli.app, args).exit_code == 0
    old, fresh, bad = seen[0][0], seen[0][1], seen[0][2]
    now = datetime.now(timezone.utc)
    cli.HALTED_PATH.write_text(json.dumps({
        old: {"since": (now - timedelta(hours=2)).isoformat(), "host": "h"},
        fresh: {"since": (now - timedelta(minutes=30)).isoformat(), "host": "h"},
        bad: {"host": "h"},
    }))
    assert runner.invoke(cli.app, args).exit_code == 0
    assert cli.HALT_AUTO_RESUME == timedelta(hours=1) and cli.HALT_TEXT == "1 h"
    assert old in seen[1] and bad in seen[1] and fresh not in seen[1]
    assert set(json.loads(cli.HALTED_PATH.read_text())) == {fresh}

    assert runner.invoke(cli.app, ["halted", "resume", "--all"]).exit_code == 0
    assert json.loads(cli.HALTED_PATH.read_text()) == {}


def test_rate_warning_skips_one_off_429s_but_flags_repeats(tmp_path, monkeypatch):
    import respx

    host = "api.smartrecruiters.com"
    plan = iter([{host: {"429": 1}}, {}, {host: {"429": 2}}, {host: {"429": 1}}])

    def fake_ingest(cfg, conn, errors, companies, report=None, **k):
        report.hosts, report.companies = next(plan), []
        return []

    monkeypatch.setattr(cli.pipeline, "ingest", fake_ingest)
    monkeypatch.setenv("ADMIN_WEBHOOK_URL", hook_url(9))
    args = ["scan", "--db", str(tmp_path / "scan.db"), "--force", "--no-jitter", "--no-notify"]
    with respx.mock() as m:
        admin = m.post(url__regex=r".*/api/webhooks/0+9/.*").respond(204)
        counts = []
        for _ in range(4):  # 1 x 429; clean; 2 x 429; 1 x 429 again (second scan in a row)
            assert runner.invoke(cli.app, args).exit_code == 0
            counts.append(admin.call_count)
    assert counts == [0, 0, 0, 1]
    assert "previous scan: 2 x 429" in admin.calls[0].request.content.decode()


def test_updates_send_posts_each_new_note_once_from_a_git_ref(tmp_path, monkeypatch):
    import json
    import subprocess
    from types import SimpleNamespace
    from datetime import datetime, timedelta, timezone

    import respx

    db_path = str(tmp_path / "v2.db")
    for n in (1, 2):
        assert _add(db_path, env_val=hook_url(n)).exit_code == 0
    conn = db.connect(db_path)
    db.set_updates_opt_out(conn, 2, True)
    conn.close()
    repo = tmp_path / "repo"
    (repo / "updates").mkdir(parents=True)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    old = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d")
    (repo / "updates" / f"{today}-new.md").write_text("- Faster alerts\n")
    (repo / "updates" / f"{old}-old.md").write_text("- Ancient news\n")
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True,  # noqa: E731
                                    capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("add", ".")
    tree = git("write-tree")  # a tree-ish works like origin/main for ls-tree / show
    (repo / "updates" / f"{today}-uncommitted.md").write_text("- not pushed\n")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli, "UPDATES_SENT_PATH", tmp_path / "updates_sent.json")
    monkeypatch.setattr(cli, "load_config", lambda: SimpleNamespace(schedule=None))  # no config.yaml here
    monkeypatch.setattr(cli, "_in_quiet_hours", lambda *a, **k: False)
    args = ["updates", "send", "--ref", tree, "--db", db_path]
    with respx.mock(assert_all_called=False) as m:
        one = m.post(url__regex=r".*/api/webhooks/0+1/.*").respond(204)
        two = m.post(url__regex=r".*/api/webhooks/0+2/.*").respond(204)
        r = runner.invoke(cli.app, args)
        assert r.exit_code == 0 and one.call_count == 1 and two.call_count == 0
        embed = json.loads(one.calls[0].request.content)["embeds"][0]
        assert embed["title"] == cli.UPDATES_TITLE and embed["description"] == "- Faster alerts\n\n" + cli.FEEDBACK_LINE
        assert runner.invoke(cli.app, args).exit_code == 0 and one.call_count == 1  # no resend
    assert set(json.loads(cli.UPDATES_SENT_PATH.read_text())) == {f"{today}-new.md"}


def test_rate_history_appends_trims_and_ranks(monkeypatch):
    import json
    from datetime import datetime, timedelta, timezone

    def scan(hosts, failed=None):
        r = cli.scheduler.ScanReport()
        r.hosts = {h: {"429": n} for h, n in hosts.items()}
        r.companies = [{"name": n, "host": h, "error": "HTTP 429"} for n, h in (failed or {}).items()]
        monkeypatch.delenv("ADMIN_WEBHOOK_URL", raising=False)
        cli._rate_limit_followup(r, [], {})

    scan({})
    scan({"a.example": 2, "b.example": 5}, {"X": "b.example"})
    scan({"a.example": 1})
    rows = [json.loads(x) for x in cli.RATE_HISTORY_PATH.read_text().splitlines()]
    assert rows[0]["hosts"] == {} and rows[0]["halted"] == []
    assert rows[1]["hosts"] == {"a.example": 2, "b.example": 5} and rows[1]["halted"] == ["X"]

    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    cli.RATE_HISTORY_PATH.write_text(json.dumps({"ts": old, "hosts": {"old.example": 99}, "halted": []}) + "\n"
                                     + cli.RATE_HISTORY_PATH.read_text())
    out = runner.invoke(cli.app, ["halted", "history"], env={"COLUMNS": "200"}).output
    assert "old.example" not in out
    assert out.index("b.example") < out.index("a.example")  # 5 > 3 total
    assert runner.invoke(cli.app, ["halted", "history", "--days", "60"]).output.count("old.example") == 1

    monkeypatch.setattr(cli, "RATE_HISTORY_MAX_LINES", 3)
    scan({}); scan({})
    assert len(cli.RATE_HISTORY_PATH.read_text().splitlines()) == 3


def _empty_scan(conn, *, jobs=0, error=None, name="ServiceNow"):
    report = cli.scheduler.ScanReport()
    report.companies = [{"name": name, "host": "x.example.com", "seconds": 1.0, "jobs": jobs, "error": error}]
    cli._empty_board_followup(report, conn)


def _seed_recent(conn, n, company="ServiceNow"):
    from jobhunt.models import Job

    for i in range(n):
        j = Job(source="x", company=company, external_id=str(i), title="Intern", url=f"https://e/{i}")
        db.insert_posting(conn, j)


def test_empty_board_pings_once_on_third_empty_scan(tmp_path, monkeypatch):
    import json

    import respx

    monkeypatch.setenv("ADMIN_WEBHOOK_URL", hook_url(9))
    conn = db.connect(str(tmp_path / "e.db"))
    _seed_recent(conn, 5)
    with respx.mock() as m:
        admin = m.post(url__regex=r".*/api/webhooks/0+9/.*").respond(204)
        counts = []
        for _ in range(4):
            _empty_scan(conn)
            counts.append(admin.call_count)
        assert counts == [0, 0, 1, 1]
        embed = json.loads(admin.calls[0].request.content)["embeds"][0]
        assert embed["title"] == "⚠️ Board went empty: 1 company"
        assert "ServiceNow (x.example.com): 5 postings" in embed["fields"][0]["value"]
        assert json.loads(cli.EMPTY_BOARDS_PATH.read_text())["ServiceNow"]["warned"] is True
        _empty_scan(conn, jobs=12)  # recovery clears the state
        assert json.loads(cli.EMPTY_BOARDS_PATH.read_text()) == {}


def test_empty_board_needs_recent_postings(tmp_path, monkeypatch):
    import respx

    monkeypatch.setenv("ADMIN_WEBHOOK_URL", hook_url(9))
    conn = db.connect(str(tmp_path / "e.db"))
    _seed_recent(conn, 4)
    with respx.mock(assert_all_called=False) as m:
        admin = m.post(url__regex=r".*/api/webhooks/0+9/.*").respond(204)
        for _ in range(5):
            _empty_scan(conn)
    assert admin.call_count == 0 and not cli.EMPTY_BOARDS_PATH.exists()


def test_empty_board_error_scan_neither_resets_nor_advances(tmp_path, monkeypatch):
    import json

    import respx

    monkeypatch.setenv("ADMIN_WEBHOOK_URL", hook_url(9))
    conn = db.connect(str(tmp_path / "e.db"))
    _seed_recent(conn, 5)
    with respx.mock() as m:
        admin = m.post(url__regex=r".*/api/webhooks/0+9/.*").respond(204)
        _empty_scan(conn)
        _empty_scan(conn)
        _empty_scan(conn, error="HTTP 500")
        assert admin.call_count == 0
        assert json.loads(cli.EMPTY_BOARDS_PATH.read_text())["ServiceNow"]["scans"] == 2
        cli._empty_board_followup(cli.scheduler.ScanReport(), conn)  # company absent: entry kept
        assert json.loads(cli.EMPTY_BOARDS_PATH.read_text())["ServiceNow"]["scans"] == 2
        _empty_scan(conn)
        assert admin.call_count == 1


def test_empty_board_failed_ping_retries_next_scan(tmp_path, monkeypatch):
    import json

    import respx

    monkeypatch.setenv("ADMIN_WEBHOOK_URL", hook_url(9))
    conn = db.connect(str(tmp_path / "e.db"))
    _seed_recent(conn, 5)
    with respx.mock() as m:
        admin = m.post(url__regex=r".*/api/webhooks/0+9/.*").respond(500)
        for _ in range(3):
            _empty_scan(conn)
        assert json.loads(cli.EMPTY_BOARDS_PATH.read_text())["ServiceNow"]["warned"] is False
        admin.respond(204)
        _empty_scan(conn)
        assert json.loads(cli.EMPTY_BOARDS_PATH.read_text())["ServiceNow"]["warned"] is True


# ---- scan history + health alerts -----------------------------------------


def _report():
    r = cli.scheduler.ScanReport()
    r.total_seconds = 12.345
    r.scanned, r.errored = 3, 1
    r.companies = [
        {"name": "A", "host": "a.myworkdayjobs.com", "seconds": 1.0, "jobs": 4, "error": None, "ats": "workday"},
        {"name": "B", "host": "a.myworkdayjobs.com", "seconds": 1.0, "jobs": 0, "error": "HTTP 500", "ats": "workday"},
        {"name": "C", "host": "api.lever.co", "seconds": 1.0, "jobs": 2, "error": None, "ats": "lever"},
    ]
    r.hosts = {
        "a.myworkdayjobs.com": {"requests": 9, "429": 2, "403": 0, "5xx": 1, "retries": 3},
        "api.lever.co": {"requests": 4, "429": 0, "403": 0, "5xx": 0, "retries": 0},
    }
    return r


def _followup(report, *, tiebreak=None, configured=None, pre=None):
    cfg = SimpleNamespace(companies=[SimpleNamespace(ats=a) for a, n in (configured or {"workday": 5, "lever": 2}).items()
                                     for _ in range(n)] + [SimpleNamespace(ats="simplify")])
    cli._scan_history_followup(report, cfg, tiebreak, 7, 3, {"sent": 2, "failed": 1}, pre)


def _lines():
    return [json.loads(x) for x in cli.SCAN_HISTORY_PATH.read_text().splitlines()]


def test_history_line_shape_and_per_ats_aggregation(monkeypatch):
    monkeypatch.delenv("ADMIN_WEBHOOK_URL", raising=False)
    cli._write_json(cli.HALTED_PATH, {"X": {}, "Y": {}})
    rep = _report()
    rep.failures = {"a.myworkdayjobs.com": {"status": 500, "cf_mitigated": None}}
    _followup(rep)
    (line,) = _lines()
    assert line["total_seconds"] == 12.35 and line["companies_scanned"] == 3
    assert (line["companies_errored"], line["new_postings"], line["eligible"]) == (1, 7, 3)
    assert (line["alerts_sent"], line["alerts_failed"], line["halted"]) == (2, 1, 2)
    assert line["llm"] == {"calls": 0, "decided": 0, "fell_back": 0, "capped": 0, "last_error": None}
    assert line["ats"]["workday"] == {"configured": 5, "scanned": 2, "errored": 1, "jobs": 4, "requests": 9,
                                      "429": 2, "403": 0, "5xx": 1, "retries": 3}
    assert line["ats"]["lever"]["configured"] == 2 and line["ats"]["lever"]["requests"] == 4
    assert "simplify" not in line["ats"]
    assert line["top_hosts"][0] == {"host": "a.myworkdayjobs.com", "requests": 9, "companies": 2, "jobs": 4}
    assert line["failures"] == rep.failures
    _followup(_report())
    assert "failures" not in _lines()[1]


def test_history_llm_counters_and_top_hosts_line(monkeypatch):
    monkeypatch.delenv("ADMIN_WEBHOOK_URL", raising=False)
    tb = SimpleNamespace(calls=5, decided=0, fallbacks=5, capped=2, last_error="BadRequestError 400")
    out = []
    monkeypatch.setattr(cli.console, "print", lambda *a, **k: out.append(str(a[0])))
    _followup(_report(), tiebreak=tb)
    assert _lines()[0]["llm"] == {"calls": 5, "decided": 0, "fell_back": 5, "capped": 2,
                                  "last_error": "BadRequestError 400"}
    assert "[dim]top hosts: a.myworkdayjobs.com 9 req / 4 jobs, api.lever.co 4 req / 2 jobs[/]" in out


def test_history_retention_rewrites_only_when_oldest_expired():
    from jobhunt import health

    now = datetime.now(timezone.utc)
    path = cli.SCAN_HISTORY_PATH

    def line(days):
        return json.dumps({"ts": (now - timedelta(days=days)).isoformat(), "d": days}) + "\n"

    path.write_text(line(10) + line(1))
    health.append_history(path, {"ts": now.isoformat(), "d": 0}, now)
    assert [e["d"] for e in _lines()] == [10, 1, 0]
    path.write_text(line(100) + line(95) + line(80) + line(1))
    health.append_history(path, {"ts": now.isoformat(), "d": 0}, now)
    assert [e["d"] for e in _lines()] == [80, 1, 0]


def test_history_write_failure_does_not_raise(monkeypatch):
    monkeypatch.delenv("ADMIN_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(cli.health, "append_history", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    _followup(_report())  # prints a warning, no exception


def test_company_outcomes_line_has_every_state_family():
    rep = _report()
    rep.companies += [
        {"name": "D", "host": "h", "seconds": 1.0, "jobs": 0, "error": "challenge", "ats": "workday"},
        {"name": "E", "host": "h", "seconds": 1.0, "jobs": 0, "error": "HTTP 429", "ats": "workday"},
        {"name": "F", "host": "h", "seconds": 1.0, "jobs": 0, "error": None, "ats": "workday"},
    ]
    rep.skipped = {"G": "deadline", "H": "wave", "I": "breaker"}
    _followup(rep, pre={"J": "halt_manual", "K": "skip_caution"})
    (line,) = [json.loads(x) for x in cli.COMPANY_OUTCOMES_PATH.read_text().splitlines()]
    assert line["ts"] == _lines()[0]["ts"] and line["lane"] is None and line["origin"] == "unknown"
    assert line["c"] == {"J": ["halt_manual", 0], "K": ["skip_caution", 0], "G": ["skip_deadline", 0],
                         "H": ["skip_wave", 0], "I": ["skip_breaker", 0], "A": ["ok", 4],
                         "B": ["err:HTTP 500", 0], "C": ["ok", 2], "D": ["challenge", 0],
                         "E": ["429", 0], "F": ["ok", 0]}
    assert set(cli._read_json(cli.COMPANY_LAST_OK_PATH)) == {"A", "C", "F"}
    assert _lines()[0]["origin"] == "unknown"


def test_company_last_ok_keeps_older_entries_and_updates_ok_only():
    cli._write_json(cli.COMPANY_LAST_OK_PATH, {"A": "old", "B": "old", "Z": "old"})
    _followup(_report())
    got = cli._read_json(cli.COMPANY_LAST_OK_PATH)
    assert got["B"] == "old" and got["Z"] == "old" and got["A"] != "old" and got["C"] != "old"


def test_company_outcomes_write_failure_does_not_raise(monkeypatch):
    monkeypatch.delenv("ADMIN_WEBHOOK_URL", raising=False)
    real = cli.health.append_history

    def boom(path, *a):
        if path == cli.COMPANY_OUTCOMES_PATH:
            raise OSError("disk full")
        return real(path, *a)

    monkeypatch.setattr(cli.health, "append_history", boom)
    _followup(_report())
    assert len(_lines()) == 1


def test_history_retention_argument_overrides_default():
    from jobhunt import health

    now = datetime.now(timezone.utc)
    path = cli.COMPANY_OUTCOMES_PATH
    path.write_text("".join(json.dumps({"ts": (now - timedelta(days=d)).isoformat(), "d": d}) + "\n"
                            for d in (20, 15, 10, 1)))
    health.append_history(path, {"ts": now.isoformat(), "d": 0}, now, timedelta(days=14))
    assert [json.loads(x)["d"] for x in path.read_text().splitlines()] == [10, 1, 0]


def _hist_line(now, mins_ago, *, llm=None, ats=None, failures=None):
    e = {"ts": (now - timedelta(minutes=mins_ago)).isoformat(), "companies_scanned": 1,
         "llm": llm or {"calls": 0, "decided": 0, "fell_back": 0, "capped": 0, "last_error": None},
         "ats": ats or {}}
    if failures:
        e["failures"] = failures
    return e


def _write_hist(lines):
    cli.SCAN_HISTORY_PATH.write_text("".join(json.dumps(e) + "\n" for e in lines))


def _pings(monkeypatch, ok=True):
    sent = []
    monkeypatch.setattr(cli, "_admin_status", lambda title, fields, color: sent.append((title, fields)) or ok)
    return sent


def _health():
    cli._health_followup()


def test_health_llm_alert_needs_six_scans_all_undecided(monkeypatch):
    now = datetime.now(timezone.utc)
    bad = {"calls": 3, "decided": 0, "fell_back": 3, "capped": 0, "last_error": "BadRequestError 400"}
    good = {**bad, "decided": 1}
    sent = _pings(monkeypatch)
    _write_hist([_hist_line(now, 60 - i, llm=bad) for i in range(5)])
    _health()
    assert sent == []
    _write_hist([_hist_line(now, 70, llm=good)] + [_hist_line(now, 60 - i, llm=bad) for i in range(5)])
    _health()
    assert sent == []  # only 5 failing scans among the latest 6
    _write_hist([_hist_line(now, 70, llm=good)] + [_hist_line(now, 60 - i, llm=bad) for i in range(6)]
                + [_hist_line(now, 1)])  # a scan without LLM calls is skipped
    _health()
    assert len(sent) == 1 and "LLM review failing" in sent[0][0] and "BadRequestError 400" in sent[0][1][0][1]


def _ats_row(configured=3, scanned=0, requests=0):
    return {"configured": configured, "scanned": scanned, "errored": 0, "jobs": 0, "requests": requests}


def test_health_dark_ats_alert(monkeypatch):
    now = datetime.now(timezone.utc)
    sent = _pings(monkeypatch)
    dark = lambda n: [_hist_line(now, 30 * i, ats={"workday": _ats_row(), "lever": _ats_row(2, 2)})  # noqa: E731
                      for i in range(n)]
    _write_hist(dark(health.DARK_MIN_SCANS - 1))
    _health()
    assert sent == []  # fewer than DARK_MIN_SCANS lines in the window
    _write_hist(dark(30))
    _health()
    assert len(sent) == 1 and "workday: none of 3 companies scanned for 24 h" in sent[0][1][0][1]
    lines = dark(30)
    lines[7]["ats"]["workday"]["scanned"] = 1  # it scanned once in the window
    sent.clear()
    cli.HEALTH_WARN_PATH.unlink()
    _write_hist(lines)
    _health()
    assert sent == []


def test_health_volume_alert(monkeypatch):
    now = datetime.now(timezone.utc)
    sent = _pings(monkeypatch)
    prior = [_hist_line(now, 30 * (i + 1), ats={"workday": _ats_row(3, 3, 100)}) for i in range(48)]
    _write_hist(prior + [_hist_line(now, 0, ats={"workday": _ats_row(3, 3, 150)})])
    _health()
    assert sent == []  # 150 is not above 1.5 x 100
    _write_hist(prior + [_hist_line(now, 0, ats={"workday": _ats_row(3, 3, 151)})])
    _health()
    assert len(sent) == 1 and "151 requests" in sent[0][1][0][1] and "median 100" in sent[0][1][0][1]
    sent.clear()
    cli.HEALTH_WARN_PATH.unlink()
    _write_hist(prior[:47] + [_hist_line(now, 0, ats={"workday": _ats_row(3, 3, 900)})])
    _health()
    assert sent == []  # too little history
    _write_hist([_hist_line(now, 30 * (i + 1), ats={"workday": _ats_row(3, 3, 99)}) for i in range(48)]
                + [_hist_line(now, 0, ats={"workday": _ats_row(3, 3, 900)})])
    _health()
    assert sent == []  # median below 100


def test_health_alert_cooldown_and_failed_post_retry(monkeypatch):
    now = datetime.now(timezone.utc)
    bad = {"calls": 3, "decided": 0, "fell_back": 3, "capped": 0, "last_error": "E"}
    _write_hist([_hist_line(now, 60 - i, llm=bad) for i in range(6)])
    sent = _pings(monkeypatch, ok=False)
    _health()
    assert len(sent) == 1 and not cli.HEALTH_WARN_PATH.exists()  # post failed: no cooldown
    sent = _pings(monkeypatch, ok=True)
    _health()
    assert len(sent) == 1 and "llm" in json.loads(cli.HEALTH_WARN_PATH.read_text())
    _health()
    assert len(sent) == 1  # within 24 h
    cli.HEALTH_WARN_PATH.write_text(json.dumps({"llm": (now - timedelta(hours=25)).isoformat()}))
    _health()
    assert len(sent) == 2


def test_health_followup_survives_missing_and_corrupt_files(monkeypatch):
    sent = _pings(monkeypatch)
    _health()
    cli.SCAN_HISTORY_PATH.write_text("not json\n[1]\n{\"ts\": 5}\n")
    cli.HEALTH_WARN_PATH.write_text("garbage")
    _health()
    assert sent == []


def test_scan_prints_start_line_writes_history_and_top_hosts(tmp_path, monkeypatch):
    path, _ = _scan_setup(tmp_path, monkeypatch, n=1)

    def ingest(cfg, conn, errors, resolved, *, report, **kw):
        report.scanned = 1
        report.companies = [{"name": "A", "host": "h.example", "seconds": 1.0, "jobs": 2, "error": None,
                             "ats": "greenhouse"}]
        report.hosts = {"h.example": {"requests": 5, "429": 0, "403": 0, "5xx": 0, "retries": 0}}
        return []

    monkeypatch.setattr(cli.pipeline, "ingest", ingest)
    r = runner.invoke(cli.app, ["scan", "--db", path, "--force", "--no-jitter"], env={"COLUMNS": "300"})
    assert r.exit_code == 0, r.output
    first = r.output.index("scan start ")
    assert first < r.output.index("Scanning ")
    assert re.search(r"scan start \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00\n", r.output)
    assert "top hosts: h.example 5 req / 2 jobs" in r.output
    (line,) = _lines()
    assert line["companies_scanned"] == 1 and line["top_hosts"][0]["host"] == "h.example"
    seed = runner.invoke(cli.app, ["scan", "--db", path, "--seed", "--no-jitter"], env={"COLUMNS": "300"})
    assert "scan start" not in seed.output and len(_lines()) == 1


# ---- deliveries skip -------------------------------------------------------


class _Sink:
    def __init__(self, log):
        self.log = log

    def send_embeds(self, embeds):
        self.log.extend(e["title"] for e in embeds)


def _skip_setup(conn, subs=3):
    """Subscribers 1..subs (active) and Acme postings 1 (eligible), 2 (rejected), 3 (eligible);
    Other posting 4 (eligible)."""
    from conftest import make_sub
    from jobhunt.classify import Classification
    from jobhunt.models import Job

    old = datetime.now(timezone.utc) - timedelta(days=1)
    ids = [make_sub(conn, n, activated_at=old) for n in range(1, subs + 1)]
    for i, (company, ok) in enumerate(
        [("Acme", True), ("Acme", False), ("Acme", True), ("Other", True)], start=1
    ):
        db.insert_posting(conn, Job(source="x", company=company, external_id=str(i),
                                    title=f"Intern {i}", url=f"https://e/{i}", location="Toronto, ON"))
        db.upsert_tags(conn, Job(source="x", company=company, external_id=str(i),
                                 title="t", url="u").uid,
                       Classification(eligible=ok, level="internship", countries=["CA"]))
    return ids


def _next_run(conn):
    """One real delivery run; returns {subscriber id: titles sent}."""
    sent: dict[int, list[str]] = {}
    plan = cli.pipeline.match_subscribers(None, conn)
    for sub in db.list_active_subscribers(conn):
        sent[sub.id] = []
        cli.pipeline.deliver(conn, sub, plan[sub.id],
                             notifier_factory=lambda url, s=sent[sub.id]: _Sink(s), log=lambda m: None)
    return sent


def _skip(path, *args):
    return runner.invoke(cli.app, ["deliveries", "skip", *args, "--db", path])


def test_deliveries_skip_blocks_others_and_keeps_only_subscriber(tmp_path):
    path = str(tmp_path / "s.db")
    conn = db.connect(path)
    a, b, c = _skip_setup(conn)
    r = _skip(path, "Acme", "--only", str(a), "--apply")
    assert r.exit_code == 0 and "6 row(s) written" in r.output and "2 eligible now" in r.output
    sent = _next_run(conn)
    # a gets Acme x2 + Other; the skipped ones only the other company's posting
    assert len(sent[a]) == 3 and sent[b] == sent[c] == ["Other — Intern 4"]
    assert conn.execute("SELECT COUNT(*) FROM deliveries WHERE subscriber_id=? AND status='sent' "
                        "AND sent_at IS NULL", (b,)).fetchone()[0] == 3
    assert db.stats_24h(conn)["sent_24h"] == 5  # real alerts only: the skipped rows add nothing
    conn.close()


def test_deliveries_skip_blocks_posting_flipped_eligible_later(tmp_path):
    from jobhunt.classify import Classification

    path = str(tmp_path / "f.db")
    conn = db.connect(path)
    a, b, _c = _skip_setup(conn)
    _skip(path, "Acme", "--only", str(a), "--apply")
    uid = conn.execute("SELECT uid FROM postings WHERE title='Intern 2'").fetchone()[0]
    db.upsert_tags(conn, uid, Classification(eligible=True, level="internship", countries=["CA"]))
    sent = _next_run(conn)
    assert sent[b] == ["Other — Intern 4"] and any("Intern 2" in t for t in sent[a])
    conn.close()


def test_deliveries_skip_pending_and_failed_rows_are_not_retried(tmp_path):
    path = str(tmp_path / "p.db")
    conn = db.connect(path)
    a, b, c = _skip_setup(conn)
    old = db.to_iso(datetime.now(timezone.utc) - timedelta(hours=3))
    uids = [r[0] for r in conn.execute("SELECT uid FROM postings WHERE title IN ('Intern 1','Intern 3')")]
    conn.execute("INSERT INTO deliveries (subscriber_id, uid, status, attempts, updated_at) "
                 "VALUES (?,?,'pending',1,?)", (b, uids[0], old))
    conn.execute("INSERT INTO deliveries (subscriber_id, uid, status, attempts, updated_at) "
                 "VALUES (?,?,'failed',2,?)", (c, uids[1], old))
    conn.commit()
    r = _skip(path, "Acme", "--only", str(a), "--apply")
    assert "2 pending/failed -> sent" in r.output
    sent = _next_run(conn)
    assert sent[b] == sent[c] == ["Other — Intern 4"]
    conn.close()


def test_deliveries_skip_dry_run_idempotent_and_never_touches_sent_or_only(tmp_path):
    path = str(tmp_path / "d.db")
    conn = db.connect(path)
    a, b, _c = _skip_setup(conn)
    uid = conn.execute("SELECT uid FROM postings WHERE title='Intern 1'").fetchone()[0]
    db.reserve_delivery(conn, b, uid)
    db.mark_sent(conn, b, [uid])
    sent_at = conn.execute("SELECT sent_at FROM deliveries WHERE subscriber_id=?", (b,)).fetchone()[0]
    r = _skip(path, "Acme", "--only", str(a))
    assert r.exit_code == 0 and "would be written" in r.output and "5 row(s)" in r.output
    assert conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 1
    assert "5 row(s) written" in _skip(path, "Acme", "--only", str(a), "--apply").output
    assert "0 row(s) written" in _skip(path, "Acme", "--only", str(a), "--apply").output
    assert conn.execute("SELECT sent_at FROM deliveries WHERE subscriber_id=? AND uid=?",
                        (b, uid)).fetchone()[0] == sent_at
    assert conn.execute("SELECT COUNT(*) FROM deliveries WHERE subscriber_id=?", (a,)).fetchone()[0] == 0
    # another company's postings are untouched
    assert conn.execute("SELECT COUNT(*) FROM deliveries d JOIN postings p ON p.uid=d.uid "
                        "WHERE p.company='Other'").fetchone()[0] == 0
    conn.close()


def test_deliveries_skip_refuses_unknown_company_and_subscriber(tmp_path):
    path = str(tmp_path / "r.db")
    conn = db.connect(path)
    a, _b, _c = _skip_setup(conn)
    conn.close()
    r = _skip(path, "Nope", "--only", str(a), "--apply")
    assert r.exit_code == 1 and "No stored postings" in r.output
    r = _skip(path, "Acme", "--only", "999", "--apply")
    assert r.exit_code == 1 and "No subscriber 999" in r.output
    assert _skip(path, "Acme", "--apply").exit_code == 2  # --only is required
