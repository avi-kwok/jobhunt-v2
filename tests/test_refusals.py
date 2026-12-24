"""Per-attempt request log for hosts that refused a request (logs/refusals.jsonl)."""

import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from typer.testing import CliRunner

from jobhunt import cli, health
from jobhunt.adapters import base

URL = "https://x.example/api"


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(base, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    monkeypatch.setattr(base.random, "uniform", lambda a, b: 0.0)
    base.begin_scan()
    return now


def _answers(clock, *responses):
    queue = list(responses)

    def respond(request):
        clock[0] += 0.25
        return queue.pop(0)

    return respond


@respx.mock
def test_refused_then_ok_keeps_both_rows_in_order(clock):
    refused = httpx.Response(429, headers={
        "Retry-After": "2", "Server": "edge", "X-RateLimit-Remaining": "0",
        "Set-Cookie": "session=secret", "Content-Type": "text/html"})
    respx.get(url__startswith=URL).mock(side_effect=_answers(clock, refused, httpx.Response(200)))
    clock[0] += 1.0
    base.request_with_retry(httpx.Client(), "GET", URL + "?a=1", params={"q": "co op"})
    first, second = base.STATS.refusals()["x.example"]
    assert first == {"n": 1, "t": 1.0, "gap": None, "ms": 250, "attempt": 0, "new_conn": False,
                     "path": "/api?a=1&q=co%20op", "status": 429,
                     "headers": {"retry-after": "2", "server": "edge", "x-ratelimit-remaining": "0"}}
    assert second == {"n": 2, "t": 3.25, "gap": 2.0, "ms": 250, "attempt": 1, "new_conn": False,
                      "path": "/api?a=1&q=co%20op", "status": 200}


@respx.mock
def test_host_without_a_refusal_is_left_out(clock):
    respx.get(URL).mock(return_value=httpx.Response(200))
    respx.get("https://y.example/api").mock(return_value=httpx.Response(403))
    base.request_with_retry(httpx.Client(), "GET", URL)
    base.request_with_retry(httpx.Client(), "GET", "https://y.example/api")
    assert list(base.STATS.refusals()) == ["y.example"]


@respx.mock
def test_transport_error_is_recorded_by_class_name(clock):
    respx.get(URL).mock(side_effect=[httpx.ConnectTimeout("slow"), httpx.Response(403)])
    base.request_with_retry(httpx.Client(), "GET", URL)
    first, second = base.STATS.refusals()["x.example"]
    assert (first["status"], first["attempt"], "headers" in first) == ("ConnectTimeout", 0, False)
    assert (second["status"], second["attempt"], second["headers"]) == (403, 1, {})


@respx.mock
def test_challenge_is_recorded_once(clock):
    respx.get(URL).mock(return_value=httpx.Response(503, headers={"cf-mitigated": "challenge"}))
    with pytest.raises(base.BotChallenge):
        base.request_with_retry(httpx.Client(), "GET", URL)
    (row,) = base.STATS.refusals()["x.example"]
    assert row["status"] == 503 and row["headers"] == {"cf-mitigated": "challenge"}


class _Refuse(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive, so the second request reuses the connection

    def do_GET(self):
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def test_new_conn_is_true_only_when_a_connection_was_opened():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Refuse)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    seen: list[str] = []
    base.begin_scan()
    try:
        with httpx.Client(trust_env=False) as client:
            for _ in range(2):
                base.request_with_retry(client, "GET", url,
                                        extensions={"trace": lambda name, info: seen.append(name)})
    finally:
        server.shutdown()
        server.server_close()
    assert [r["new_conn"] for r in base.STATS.refusals()["127.0.0.1"]] == [True, False]
    assert seen.count("connection.connect_tcp.started") == 1  # the caller's own trace still runs


def _followup():
    cli._refusals(datetime.now(timezone.utc))


def test_cli_writes_a_line_only_when_a_host_refused(monkeypatch):
    base.begin_scan()
    base.STATS.record_attempt("ok.example", 0.0, 0, False, "/", httpx.Response(200))
    _followup()
    assert not cli.REFUSALS_PATH.exists()
    base.STATS.record_attempt("no.example", 0.0, 0, False, "/", httpx.Response(429))
    monkeypatch.setattr(cli, "_LANE", "workday")
    _followup()
    (line,) = [json.loads(x) for x in cli.REFUSALS_PATH.read_text().splitlines()]
    assert set(line) == {"ts", "origin", "lane", "hosts"} and line["lane"] == "workday"
    assert list(line["hosts"]) == ["no.example"]


def test_cli_survives_an_unwritable_path(monkeypatch, tmp_path, capsys):
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(cli, "REFUSALS_PATH", tmp_path / "file" / "refusals.jsonl")
    base.begin_scan()
    base.STATS.record_attempt("no.example", 0.0, 0, False, "/", httpx.Response(429))
    _followup()
    assert "Could not save" in capsys.readouterr().out


def test_log_lives_in_the_lane_folder(tmp_path):
    lane = tmp_path / "workday"
    out = subprocess.run(
        [sys.executable, "-c", "from jobhunt import cli; print(cli.REFUSALS_PATH)"],
        env={**os.environ, "JOBHUNT_LOGS_DIR": str(lane), "PYTHONPATH": str(Path(cli.__file__).parents[1])},
        capture_output=True, text=True, check=True)
    assert Path(out.stdout.strip()) == lane / "refusals.jsonl"


def test_bad_bytes_in_the_log_do_not_stop_new_lines():
    cli.REFUSALS_PATH.write_bytes(b"\xff\xfe\n")
    base.begin_scan()
    base.STATS.record_attempt("no.example", 0.0, 0, False, "/", httpx.Response(429))
    _followup()
    assert [e["hosts"].keys() for e in health.read_history(cli.REFUSALS_PATH)] == [{"no.example": 0}.keys()]


@pytest.mark.parametrize("age,lines", [(4, 2), (6, 1)])
def test_lines_are_kept_for_5_days(age, lines):
    old = datetime.now(timezone.utc) - timedelta(days=age)
    cli.REFUSALS_PATH.write_text(json.dumps({"ts": old.isoformat(), "hosts": {}}) + "\n")
    base.begin_scan()
    base.STATS.record_attempt("no.example", 0.0, 0, False, "/", httpx.Response(429))
    _followup()
    assert len(health.read_history(cli.REFUSALS_PATH)) == lines


def test_a_scan_that_dies_after_the_refusal_still_logs_it(monkeypatch, tmp_path):
    def ingest(*args, **kwargs):
        base.STATS.record_attempt("no.example", 0.0, 0, False, "/", httpx.Response(403))
        raise RuntimeError("boom")

    monkeypatch.setattr(cli.pipeline, "ingest", ingest)
    monkeypatch.setattr(cli.security, "preflight", lambda: [])
    monkeypatch.setattr(cli, "start_watchdog", lambda s: SimpleNamespace(cancel=lambda: None))
    result = CliRunner().invoke(cli.app, ["scan", "--no-notify", "--no-jitter", "--force",
                                          "--db", str(tmp_path / "t.db")])
    assert isinstance(result.exception, RuntimeError)
    (line,) = health.read_history(cli.REFUSALS_PATH)
    assert list(line["hosts"]) == ["no.example"]


def test_rows_are_in_send_order_and_gap_is_time_since_the_host_was_busy(clock):
    stats = base.STATS
    # recorded out of order: a long request ends after two later, shorter ones
    for start, end in ((101.0, 102.0), (103.0, 104.0), (100.0, 110.0)):
        clock[0] = end
        stats.record_attempt("x", start, 0, False, "/", httpx.Response(429))
    assert [(r["t"], r["gap"]) for r in stats.refusals()["x"]] == [(0.0, None), (1.0, -9.0), (3.0, -7.0)]


class _Trace(httpx.Client):
    """Opens a connection on the first attempt only; fails when told to."""

    def __init__(self, *outcomes):
        super().__init__()
        self.outcomes = list(outcomes)

    def request(self, method, url, extensions=None, **kwargs):
        opened, outcome = self.outcomes.pop(0)
        if opened:
            extensions["trace"]("connection.connect_tcp.started", {})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_new_conn_is_per_attempt_and_kept_on_transport_errors(clock):
    base.request_with_retry(
        _Trace((True, httpx.ConnectError("no")), (False, httpx.Response(403))), "GET", URL)
    assert [r["new_conn"] for r in base.STATS.refusals()["x.example"]] == [True, False]


@respx.mock
def test_a_404_alone_is_not_a_refusal(clock):
    respx.get(URL).mock(return_value=httpx.Response(404))
    base.request_with_retry(httpx.Client(), "GET", URL)
    assert base.STATS.refusals() == {}


@respx.mock
def test_hosts_are_sorted(clock):
    for host in ("b.example", "a.example"):
        respx.get(f"https://{host}/").mock(return_value=httpx.Response(403))
        base.request_with_retry(httpx.Client(), "GET", f"https://{host}/")
    assert list(base.STATS.refusals()) == ["a.example", "b.example"]


@respx.mock
def test_redirected_refusal_names_the_final_host(clock):
    respx.get(URL).mock(return_value=httpx.Response(302, headers={"location": "https://other.example/no"}))
    respx.get("https://other.example/no").mock(return_value=httpx.Response(403))
    base.request_with_retry(httpx.Client(follow_redirects=True), "GET", URL)
    (row,) = base.STATS.refusals()["x.example"]
    assert row["final_host"] == "other.example"


@respx.mock
def test_secret_query_values_are_not_logged(clock):
    respx.get(url__startswith=URL).mock(return_value=httpx.Response(403))
    base.request_with_retry(httpx.Client(), "GET", URL, params={
        "token": "S1", "access_token": "S2", "api_key": "S3", "sig": "S4", "api-key": "S5",
        "access_key": "S6", "access-key": "S7", "password": "S8", "keyword": "intern"})
    (row,) = base.STATS.refusals()["x.example"]
    assert row["path"] == ("/api?token=***&access_token=***&api_key=***&sig=***&api-key=***"
                           "&access_key=***&access-key=***&password=***&keyword=intern")
