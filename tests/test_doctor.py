"""jobhunt doctor: env, database, schema version, key round-trip; never prints secrets."""

from conftest import PG_URL, hook_url
from typer.testing import CliRunner

from jobhunt import cli, crypto, db

runner = CliRunner()


def _env(monkeypatch, db_url, **over):
    vals = {
        "DATABASE_URL": db_url,
        "JOBHUNT_SECRET_KEY": crypto.generate_secret_key(),
        "ADMIN_WEBHOOK_URL": hook_url(9),
    }
    vals.update(over)
    for k, v in vals.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    return vals


def _good_db(tmp_path):
    path = str(tmp_path / "d.db")
    db.connect(path).close()
    return path


def test_all_pass(monkeypatch, tmp_path):
    vals = _env(monkeypatch, _good_db(tmp_path))
    r = runner.invoke(cli.app, ["doctor"])
    assert r.exit_code == 0, r.output
    assert "FAIL" not in r.output
    for secret in vals.values():
        assert secret not in r.output
    assert "SUPERSECRET" not in r.output


def test_missing_env_vars_fail(monkeypatch, tmp_path):
    _env(monkeypatch, None, JOBHUNT_SECRET_KEY=None, ADMIN_WEBHOOK_URL=None)
    r = runner.invoke(cli.app, ["doctor"])
    assert r.exit_code == 1
    assert r.output.count("missing") >= 3


def test_unreachable_db_fails_without_leaking_url(monkeypatch, tmp_path):
    url = "postgresql://user:hunter2pw@127.0.0.1:1/nodb?connect_timeout=2"
    _env(monkeypatch, url)
    r = runner.invoke(cli.app, ["doctor"])
    assert r.exit_code == 1
    assert "hunter2pw" not in r.output and "127.0.0.1" not in r.output


def test_uninitialised_schema_fails(monkeypatch, tmp_path):
    import sqlite3

    path = str(tmp_path / "empty.db")
    sqlite3.connect(path).close()
    _env(monkeypatch, path)
    r = runner.invoke(cli.app, ["doctor"])
    assert r.exit_code == 1 and "db init" in r.output


def test_old_schema_version_fails(monkeypatch, tmp_path):
    path = _good_db(tmp_path)
    c = db.connect(path, ensure_schema=False)
    c.execute("UPDATE schema_version SET version = 1")
    c.commit()
    c.close()
    _env(monkeypatch, path)
    r = runner.invoke(cli.app, ["doctor"])
    assert r.exit_code == 1 and "need 6" in r.output


def test_bad_secret_key_fails(monkeypatch, tmp_path):
    _env(monkeypatch, _good_db(tmp_path), JOBHUNT_SECRET_KEY="not-a-key!!")
    r = runner.invoke(cli.app, ["doctor"])
    assert r.exit_code == 1
    assert "not-a-key" not in r.output


def test_bad_admin_webhook_fails(monkeypatch, tmp_path):
    _env(monkeypatch, _good_db(tmp_path), ADMIN_WEBHOOK_URL="https://example.com/x")
    r = runner.invoke(cli.app, ["doctor"])
    assert r.exit_code == 1 and "example.com" not in r.output


def test_postgres_backend(monkeypatch):
    import pytest

    if not PG_URL:
        pytest.skip("JOBHUNT_TEST_DATABASE_URL not set")
    db.connect(PG_URL).close()
    _env(monkeypatch, PG_URL)
    r = runner.invoke(cli.app, ["doctor"])
    assert r.exit_code == 0, r.output


def test_missing_company_endpoints_fail(monkeypatch, tmp_path):
    _env(monkeypatch, _good_db(tmp_path))
    monkeypatch.chdir(tmp_path)  # no config.yaml / companies.resolved.yaml here
    r = runner.invoke(cli.app, ["doctor"])
    assert r.exit_code == 1 and "company endpoints" in r.output


# ---- live LLM call ---------------------------------------------------------

class _Client:
    """Stands in for anthropic.Anthropic; replays one result or raises it."""

    def __init__(self, result):
        self.result, self.calls, self.messages = result, [], self

    def create(self, **kw):
        self.calls.append(kw)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _live(monkeypatch, tmp_path, result, *args, enabled=True):
    from types import SimpleNamespace

    from jobhunt import llm_tiebreak
    from jobhunt.models import LLMTiebreakConfig

    _env(monkeypatch, _good_db(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-FAKEKEYFORTESTSONLY0000000000")
    client = _Client(result)
    monkeypatch.setattr(cli.llm_tiebreak, "from_config", lambda lt, **k: llm_tiebreak.TieBreaker(
        lt, client, usage_path=llm_tiebreak.USAGE_PATH))
    monkeypatch.setattr(cli, "load_config", lambda: SimpleNamespace(
        companies=[SimpleNamespace(ats="x")] * 60,
        criteria=SimpleNamespace(llm_tiebreak=LLMTiebreakConfig(enabled=enabled))))
    r = runner.invoke(cli.app, ["doctor", *args], env={"COLUMNS": "200"})
    return r, client


def _ok_resp():
    from types import SimpleNamespace

    return SimpleNamespace(stop_reason="end_turn", content=[], usage=SimpleNamespace(input_tokens=400,
                                                                                     output_tokens=40))


def test_live_llm_call_passes_and_records_usage(monkeypatch, tmp_path):
    from jobhunt import llm_tiebreak

    r, client = _live(monkeypatch, tmp_path, _ok_resp())
    assert "live call ok" in r.output and "FAIL" not in r.output
    (kw,) = client.calls
    assert kw["model"] == "claude-haiku-5-5" and kw["max_tokens"] == llm_tiebreak.MAX_TOKENS
    assert kw["system"] == llm_tiebreak.SYSTEM_PROMPT
    assert kw["output_config"]["format"]["schema"] == llm_tiebreak.SCHEMA
    assert "Software Engineering Intern" in kw["messages"][0]["content"] and "Example" in kw["messages"][0]["content"]
    assert llm_tiebreak.read_usage()["input_tokens"] == 400


def test_live_llm_call_failure_shows_class_and_status_only(monkeypatch, tmp_path):
    class APIStatusError(Exception):
        status_code = 400

    r, _ = _live(monkeypatch, tmp_path, APIStatusError("secret request detail"))
    assert r.exit_code == 1 and "FAIL" in r.output and "APIStatusError 400" in r.output
    assert "secret request detail" not in r.output


def test_no_live_flag_skips_the_call(monkeypatch, tmp_path):
    r, client = _live(monkeypatch, tmp_path, _ok_resp(), "--no-live")
    assert client.calls == [] and "enabled (key set)" in r.output and "live call ok" not in r.output


def test_live_call_skipped_when_disabled_or_no_key(monkeypatch, tmp_path):
    r, client = _live(monkeypatch, tmp_path, _ok_resp(), enabled=False)
    assert client.calls == [] and "disabled (criteria.llm_tiebreak.enabled: false)" in r.output
    from types import SimpleNamespace

    from jobhunt.models import LLMTiebreakConfig

    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setattr(cli, "load_config", lambda: SimpleNamespace(
        companies=[SimpleNamespace(ats="x")] * 60, criteria=SimpleNamespace(llm_tiebreak=LLMTiebreakConfig())))
    r = runner.invoke(cli.app, ["doctor"], env={"COLUMNS": "200"})
    assert client.calls == [] and "disabled (ANTHROPIC_API_KEY not set)" in r.output and r.exit_code == 0
