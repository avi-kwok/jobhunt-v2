"""Shared fixtures: `conn` runs each test on SQLite and (if configured) Postgres."""

import os

import pytest

from jobhunt import crypto, db

PG_URL = os.environ.get("JOBHUNT_TEST_DATABASE_URL")


@pytest.fixture(scope="session")
def secret_key():
    return crypto.generate_secret_key()


@pytest.fixture(autouse=True)
def _env(monkeypatch, secret_key, tmp_path):
    monkeypatch.setenv("JOBHUNT_SECRET_KEY", secret_key)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("ADMIN_WEBHOOK_URL", raising=False)
    # Never reach the real Claude API: no key (the LLM tie-break stays off unless a test
    # injects a fake client), a dead base URL as a backstop, spend file in tmp.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    from jobhunt import llm_tiebreak

    monkeypatch.setattr(llm_tiebreak, "USAGE_PATH", tmp_path / "llm_usage.json")
    from jobhunt import cli

    monkeypatch.setattr(cli, "_LANE", None)  # a lane scan sets it
    monkeypatch.setattr(cli, "LOGS_DIR", tmp_path)  # lane folders: tmp_path/<ats>
    monkeypatch.setattr(cli, "LAST_RUN_PATH", tmp_path / "last_run.json")
    monkeypatch.setattr(cli, "CRON_LOG_PATH", tmp_path / "worker.log")
    monkeypatch.setattr(cli, "UPDATES_SENT_PATH", tmp_path / "updates_sent.json")
    monkeypatch.setattr(cli, "HALTED_PATH", tmp_path / "halted_companies.json")
    monkeypatch.setattr(cli, "RATE_WARN_PATH", tmp_path / "rate_warnings.json")
    monkeypatch.setattr(cli, "RATE_HISTORY_PATH", tmp_path / "rate_history.jsonl")
    monkeypatch.setattr(cli, "RATE_LAST_429_PATH", tmp_path / "rate_last_429.json")
    monkeypatch.setattr(cli, "EMPTY_BOARDS_PATH", tmp_path / "empty_boards.json")
    monkeypatch.setattr(cli, "SCAN_HISTORY_PATH", tmp_path / "scan_history.jsonl")
    monkeypatch.setattr(cli, "COMPANY_OUTCOMES_PATH", tmp_path / "company_outcomes.jsonl")
    monkeypatch.setattr(cli, "COMPANY_LAST_OK_PATH", tmp_path / "company_last_ok.json")
    monkeypatch.setattr(cli, "REFUSALS_PATH", tmp_path / "refusals.jsonl")
    monkeypatch.setattr(cli, "JOB_DROPS_PATH", tmp_path / "job_drops.json")
    monkeypatch.setattr(cli, "LOCATION_REJECTS_PATH", tmp_path / "location_rejects.json")
    monkeypatch.setattr(cli, "RECALL_REPORTED_PATH", tmp_path / "recall_reported.json")
    monkeypatch.setattr(cli, "HEALTH_WARN_PATH", tmp_path / "health_warnings.json")
    monkeypatch.setattr(cli, "CHALLENGE_STRIKES_PATH", tmp_path / "challenge_strikes.json")
    monkeypatch.setattr(cli, "CHALLENGE_CAUTION_PATH", tmp_path / "challenge_caution.json")
    from jobhunt.adapters import workday

    monkeypatch.setattr(workday, "REQUEST_GAP", (0.0, 0.0))  # tests never wait between requests
    from jobhunt.adapters import base

    base.begin_scan()  # no bot-challenge caution carried over from an earlier test


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgres",
            marks=pytest.mark.skipif(not PG_URL, reason="JOBHUNT_TEST_DATABASE_URL not set"),
        ),
    ]
)
def conn(request, tmp_path):
    if request.param == "postgres":
        c = db.connect(PG_URL)
        db.truncate_all(c)
    else:
        c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def hook_url(n: int = 1, host: str = "discord.com") -> str:
    """A syntactically valid (fake) Discord webhook URL."""
    return f"https://{host}/api/webhooks/{str(n).zfill(18)}/{chr(64 + n) * 64}"


def make_sub(conn, n=1, *, status="active", countries=("CA", "US"), levels=("internship", "coop"),
             activated_at=None):
    """Insert a subscriber for fake webhook #n; returns its id."""
    from jobhunt import webhooks

    url = webhooks.normalize(hook_url(n))
    sid = db.add_subscriber(conn, crypto.webhook_hash(url), crypto.encrypt_url(url),
                            list(countries), list(levels), status=status)
    if activated_at is not None:
        conn.execute("UPDATE subscribers SET activated_at=? WHERE id=?",
                     (db.to_iso(activated_at), sid))
        conn.commit()
    return sid
