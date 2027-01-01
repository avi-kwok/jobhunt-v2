"""LLM tie-break for ambiguous-only titles. Fake client only: zero network, zero real API calls."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx
from conftest import hook_url, make_sub
from typer.testing import CliRunner

from jobhunt import cli, dashboard, db, llm_tiebreak, pipeline
from jobhunt.adapters.base import Adapter, register
from jobhunt.classify import RULES_VERSION, classify
from jobhunt.config import load_config
from jobhunt.models import CompanyConfig, Job, LLMTiebreakConfig, PolitenessConfig

FAKE_KEY = "sk-ant-api03-FAKEKEYFORTESTSONLY0000000000"
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
runner = CliRunner()


# ---- fakes ----------------------------------------------------------------


def resp(is_swe=True, reason="cloud platform software", *, stop="end_turn", text=None,
         in_tok=400, out_tok=40):
    body = text if text is not None else json.dumps(
        {"is_swe_or_adjacent": is_swe, "reason": reason})
    return SimpleNamespace(
        stop_reason=stop,
        content=[SimpleNamespace(type="text", text=body)],
        usage=SimpleNamespace(input_tokens=in_tok, output_tokens=out_tok),
    )


class FakeClient:
    """Stands in for anthropic.Anthropic: records create() kwargs, replays scripted results."""

    def __init__(self, *results):
        self.results = list(results) or [resp()]
        self.calls: list[dict] = []
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        r = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(r, Exception):
            raise r
        return r


def make_tb(client, **over) -> llm_tiebreak.TieBreaker:
    return llm_tiebreak.TieBreaker(LLMTiebreakConfig(**over), client)


@pytest.fixture
def cfg():
    c = load_config(Path("config.yaml"), resolved_path=Path("/nonexistent.yaml"))
    c.companies = [CompanyConfig(name="Acme", ats="fake_llm")]
    c.politeness = PolitenessConfig(enabled=False)
    return c


def job(title, company="Acme", location="Toronto, ON", i=1, **kw):
    return Job(source="fake_llm", company=company, external_id=str(i), title=title,
               url=f"https://jobs.example/{i}", location=location, **kw)


# ---- verdict applied both ways --------------------------------------------


def test_ambiguous_only_llm_yes_overrides_rules_no(cfg):
    j = job("Systems Engineer Intern", company="Lockheed Martin", description="x" * 5000)
    rules = classify(j, cfg.criteria, cfg.location_tiers)
    assert not rules.eligible and rules.reject_reason == "no swe-category term in title"

    client = FakeClient(resp(True, "flight software team"))
    c = classify(j, cfg.criteria, cfg.location_tiers, make_tb(client))
    assert c.eligible and c.reject_reason is None
    assert c.categories == ["swe", "llm"] and c.rules_version == RULES_VERSION

    (kw,) = client.calls
    assert kw["model"] == "claude-haiku-5-5" and kw["max_tokens"] == 1024
    assert kw["output_config"]["effort"] == "low"
    fmt = kw["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["required"] == ["is_software_role", "undergrad_eligible", "level", "terms", "reason"]
    assert not {"temperature", "top_p", "top_k"} & set(kw)
    assert [m["role"] for m in kw["messages"]] == ["user"]  # no assistant prefill
    prompt = kw["messages"][0]["content"]
    assert "Lockheed Martin" in prompt and "Systems Engineer Intern" in prompt
    assert "Toronto, ON" in prompt
    assert prompt.count("x") <= llm_tiebreak.SNIPPET_CHARS + 5


def test_ambiguous_only_llm_no_overrides_rules_yes(cfg):
    j = job("Platform Engineer Intern")
    assert classify(j, cfg.criteria, cfg.location_tiers).eligible  # rules say yes

    c = classify(j, cfg.criteria, cfg.location_tiers,
                 make_tb(FakeClient(resp(False, "  vehicle\nplatform hardware  "))))
    assert not c.eligible
    assert c.reject_reason == "llm: vehicle platform hardware"
    assert c.categories == ["llm"] and c.level == "internship" and c.countries == ["CA"]


@pytest.mark.parametrize("title,kw", [
    ("Mechanical Engineer Intern", {}),                            # no role term at all
    ("Platform Engineer", {}),                                     # no intern term
    ("Senior Platform Engineer Intern", {}),                       # exclude term
    ("Platform Engineer Intern", {"location": "Berlin, Germany"}),  # location
    ("Platform Engineer Intern", {"description": "Requires 5+ years of experience."}),
])
def test_never_called_unless_ambiguous_only_and_other_gates_pass(cfg, title, kw):
    j = job(title, **kw)
    client = FakeClient()
    c = classify(j, cfg.criteria, cfg.location_tiers, make_tb(client))
    assert client.calls == []
    assert c == classify(j, cfg.criteria, cfg.location_tiers)


# ---- off switches ---------------------------------------------------------


def test_no_key_or_disabled_means_no_tiebreaker(monkeypatch, cfg):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert llm_tiebreak.from_config(LLMTiebreakConfig(), client=FakeClient()) is None
    assert cli._make_tiebreak(cfg) is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    assert llm_tiebreak.from_config(LLMTiebreakConfig(enabled=False), client=FakeClient()) is None
    assert isinstance(llm_tiebreak.from_config(LLMTiebreakConfig(), client=FakeClient()),
                      llm_tiebreak.TieBreaker)


def test_real_client_built_with_short_timeout_and_one_retry(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    tb = llm_tiebreak.from_config(LLMTiebreakConfig())
    assert tb is not None
    assert tb.client.timeout == llm_tiebreak.TIMEOUT_SECONDS == 20.0
    assert tb.client.max_retries == 1  # constructed only; never called


# ---- caps -----------------------------------------------------------------


def test_per_scan_cap_stops_calls(cfg):
    client = FakeClient(resp(False, "hardware"))
    tb = make_tb(client, max_calls_per_scan=2)
    out = [classify(job("Platform Engineer Intern", i=i), cfg.criteria, cfg.location_tiers, tb)
           for i in range(3)]
    assert len(client.calls) == 2 and tb.calls == 2 and tb.capped == 1
    assert [c.eligible for c in out] == [False, False, True]  # third = rules verdict
    assert out[2].categories == ["swe"]


def test_daily_cap_stops_calls(cfg):
    # each call: 400 in + 40 out = $0.00006; cap $0.0001 -> 2 calls, then the rules decide
    client = FakeClient(resp(False, "hardware"))
    tb = make_tb(client, daily_usd_cap=0.0001)
    for i in range(4):
        classify(job("Platform Engineer Intern", i=i), cfg.criteria, cfg.location_tiers, tb)
    assert len(client.calls) == 2 and tb.capped == 2


def test_daily_cap_already_spent_today_means_no_call(cfg):
    llm_tiebreak.USAGE_PATH.write_text(json.dumps(
        {"day": datetime.now(timezone.utc).date().isoformat(), "calls": 9,
         "input_tokens": 1, "output_tokens": 1, "usd": 0.25}))
    client = FakeClient()
    c = classify(job("Platform Engineer Intern"), cfg.criteria, cfg.location_tiers, make_tb(client))
    assert client.calls == [] and c.categories == ["swe"]


# ---- failures -> rules verdict --------------------------------------------


@pytest.mark.parametrize("result", [
    RuntimeError(f"boom {FAKE_KEY}"),
    TimeoutError("read timed out"),
    resp(stop="refusal"),
    resp(stop="max_tokens", text='{"is_swe_or_adjacent": fa'),
    resp(text="not json"),
    resp(text=json.dumps({"reason": "missing the bool"})),
    resp(text=json.dumps({"is_swe_or_adjacent": "yes", "reason": "string not bool"})),
    SimpleNamespace(stop_reason="end_turn", content=[], usage=None),
])
def test_errors_refusal_malformed_fall_back_to_rules(cfg, result):
    for title, company in (("Platform Engineer Intern", "Acme"),
                           ("Systems Engineer Intern", "Lockheed Martin")):
        j = job(title, company=company)
        tb = make_tb(FakeClient(result))
        c = classify(j, cfg.criteria, cfg.location_tiers, tb)
        assert c == classify(j, cfg.criteria, cfg.location_tiers)
        assert "llm" not in c.categories
        assert tb.calls == 1 and tb.fallbacks == 1 and tb.decided == 0
        assert FAKE_KEY not in (tb.last_error or "") and FAKE_KEY not in tb.summary()


def test_last_error_has_class_and_status_but_not_message(cfg):
    class BadRequestError(Exception):
        status_code = 400

    tb = make_tb(FakeClient(BadRequestError(f"echo {FAKE_KEY} posting text")))
    classify(job("Platform Engineer Intern"), cfg.criteria, cfg.location_tiers, tb)
    assert tb.last_error == "BadRequestError 400"
    assert "; last error: BadRequestError 400" in tb.summary()
    assert "last error" not in make_tb(FakeClient()).summary()


def test_schema_has_no_list_type_with_enum():
    def walk(node):
        if isinstance(node, dict):
            assert not (isinstance(node.get("type"), list) and "enum" in node), node
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(llm_tiebreak.SCHEMA)


@pytest.mark.parametrize("level", [None, "internship", "coop"])
def test_parse_verdict_accepts_each_level(level):
    assert llm_tiebreak.parse_verdict(review_resp(level=level)).is_swe is True


def test_anthropic_sdk_errors_are_caught(cfg):
    import anthropic
    import httpx2

    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    for exc in (anthropic.APITimeoutError(request=req), anthropic.APIConnectionError(request=req)):
        tb = make_tb(FakeClient(exc))
        c = classify(job("Platform Engineer Intern"), cfg.criteria, cfg.location_tiers, tb)
        assert c.eligible and c.categories == ["swe"] and tb.fallbacks == 1


# ---- spend accounting -----------------------------------------------------


def test_spend_accounting_from_usage():
    tb = make_tb(FakeClient(resp(in_tok=1000, out_tok=100)))
    tb(job("Platform Engineer Intern", i=1))
    tb(job("Platform Engineer Intern", i=2))
    u = llm_tiebreak.read_usage()
    assert (u["calls"], u["input_tokens"], u["output_tokens"]) == (2, 2000, 200)
    # 2 x (1000 x $0.10 + 100 x $0.50) / 1M
    assert u["usd"] == pytest.approx(0.0003)
    assert llm_tiebreak.cost_usd(1_000_000, 1_000_000) == pytest.approx(0.60)


def test_usage_resets_on_a_new_utc_day_and_tolerates_corruption():
    p = llm_tiebreak.USAGE_PATH
    p.write_text(json.dumps({"day": "2000-01-01", "calls": 5, "usd": 9.0}))
    assert llm_tiebreak.read_usage()["usd"] == 0.0
    p.write_text("{corrupt")
    assert llm_tiebreak.read_usage()["calls"] == 0
    make_tb(FakeClient(resp(in_tok=10, out_tok=10)))(job("Platform Engineer Intern"))
    assert llm_tiebreak.read_usage()["calls"] == 1


def test_failed_call_counts_toward_calls_without_tokens():
    make_tb(FakeClient(RuntimeError("down")))(job("Platform Engineer Intern"))
    u = llm_tiebreak.read_usage()
    assert u["calls"] == 1 and u["usd"] == 0.0


# ---- once per posting, shared by every subscriber -------------------------


@register
class FakeLLMAdapter(Adapter):
    ats = "fake_llm"
    JOBS: list[Job] = []

    def fetch(self, company):
        return list(FakeLLMAdapter.JOBS)


@respx.mock
def test_classified_once_for_three_subscribers(cfg, conn):
    urls = [hook_url(n) for n in (1, 2, 3)]
    routes = [respx.post(u).mock(return_value=httpx.Response(204)) for u in urls]
    for n in (1, 2, 3):
        make_sub(conn, n, activated_at=T0 - timedelta(days=1))
    FakeLLMAdapter.JOBS = [
        job("Systems Engineer Intern", company="Acme", i=1, posted_at=T0),
        job("Software Engineer Intern", company="Acme", i=2, posted_at=T0),
        # stale ambiguous posting: tagged stale at ingest, never reaches the LLM
        job("Integration Engineer Intern", company="Acme", i=3, posted_at=T0 - timedelta(days=15)),
    ]
    client = FakeClient(resp(True, "devops platform"))
    tb = make_tb(client)
    try:
        errors: list[str] = []
        new = pipeline.ingest(cfg, conn, errors, cfg.companies, now=T0)
        pipeline.classify_new(cfg, conn, new, tb)
        pipeline.classify_untagged(cfg, conn, now=T0, tiebreak=tb)
        subs = db.list_active_subscribers(conn)
        plan = pipeline.match_subscribers(cfg, conn, subs)
        res = [pipeline.deliver(conn, s, plan[s.id], log=lambda m: None) for s in subs]
        # second cycle: nothing new, nothing re-classified
        new2 = pipeline.ingest(cfg, conn, errors, cfg.companies, now=T0 + timedelta(minutes=30))
        pipeline.classify_new(cfg, conn, new2, tb)
    finally:
        FakeLLMAdapter.JOBS = []

    assert errors == []
    # one call per eligible-by-rules posting (ambiguous + strong), none for the stale one,
    # and none per subscriber or on the second cycle
    assert len(client.calls) == 2
    assert "Systems Engineer Intern" in client.calls[0]["messages"][0]["content"]
    assert [r.sent for r in res] == [2, 2, 2]
    for route in routes:
        embeds = json.loads(route.calls[0].request.content)["embeds"]
        assert len(embeds) == 2
        assert "llm" not in json.dumps(embeds)  # internal marker never shown to subscribers
    row = conn.execute(
        "SELECT categories, rules_version FROM posting_tags WHERE uid=?",
        ("fake_llm:Acme:1",)).fetchone()
    assert json.loads(row["categories"]) == ["swe", "llm"] and row["rules_version"] == RULES_VERSION
    stale = conn.execute("SELECT reject_reason FROM posting_tags WHERE uid=?",
                         ("fake_llm:Acme:3",)).fetchone()
    assert stale["reject_reason"] == pipeline.STALE_REASON


# ---- visibility: heartbeat, doctor, dashboard -----------------------------


def _heartbeat(monkeypatch, tmp_path) -> str:
    dbp = str(tmp_path / "hb.db")
    db.connect(dbp).close()
    monkeypatch.setattr(cli, "CRON_LOG_PATH", tmp_path / "none.log")
    monkeypatch.setattr(cli, "LAST_RUN_PATH", tmp_path / "none.json")
    monkeypatch.setattr(cli, "load_config", lambda: SimpleNamespace(companies=[]))
    r = runner.invoke(cli.app, ["heartbeat", "--no-notify", "--db", dbp], env={"COLUMNS": "220"})
    assert r.exit_code == 0, r.output
    return r.output


def test_heartbeat_shows_llm_calls_and_spend(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    make_tb(FakeClient(resp(in_tok=4000, out_tok=1600)))(job("Platform Engineer Intern"))
    out = _heartbeat(monkeypatch, tmp_path)
    assert "LLM tie-break (today)" in out
    assert "1 calls · $0.0012 of $0.25" in out
    assert FAKE_KEY not in out


def test_heartbeat_says_disabled_without_key(monkeypatch, tmp_path):
    out = _heartbeat(monkeypatch, tmp_path)
    assert "disabled (ANTHROPIC_API_KEY not set) · 0 calls" in out


def _doctor_row(monkeypatch, tmp_path) -> str:
    from jobhunt import crypto

    path = str(tmp_path / "d.db")
    db.connect(path).close()
    monkeypatch.setenv("DATABASE_URL", path)
    monkeypatch.setenv("JOBHUNT_SECRET_KEY", crypto.generate_secret_key())
    monkeypatch.setenv("ADMIN_WEBHOOK_URL", hook_url(9))
    (row,) = [c for c in cli.run_doctor() if c[0] == "LLM tie-break"]
    assert row[1] is True  # informational: always PASS
    return row[2]


def test_doctor_llm_row(monkeypatch, tmp_path):
    assert _doctor_row(monkeypatch, tmp_path) == "disabled (ANTHROPIC_API_KEY not set)"
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    assert _doctor_row(monkeypatch, tmp_path) == "enabled (key set)"
    r = runner.invoke(cli.app, ["doctor"], env={"COLUMNS": "220"})
    assert "LLM tie-break" in r.output and FAKE_KEY not in r.output


def test_dashboard_llm_section(conn):
    llm = {"status": "enabled (key set)", "calls": 7, "input_tokens": 2800,
           "output_tokens": 280, "usd": 0.00042, "cap": 0.25}
    html = dashboard.render_page(conn, "1 min ago", "2 min ago", None, llm)
    assert "LLM tie-break (today, UTC)" in html and "<td>7</td>" in html
    assert "<td>0.0004</td>" in html and "<td>0.25</td>" in html
    assert "LLM tie-break" not in dashboard.render_page(conn, "1 min ago", "2 min ago")


# ---- review of every rule-eligible posting ------------------------------------


def review_resp(software=True, undergrad=True, reason="ok", terms=(), level="internship"):
    return resp(text=json.dumps({"is_software_role": software, "undergrad_eligible": undergrad,
                                 "level": level, "terms": list(terms), "reason": reason}))


def test_review_software_undergrad_stays_eligible_with_llm_terms(cfg):
    j = job("Software Engineer Intern", description="Build things.")
    client = FakeClient(review_resp(terms=["Summer 2027"]))
    c = classify(j, cfg.criteria, cfg.location_tiers, make_tb(client))
    assert c.eligible and c.categories == ["swe"] and c.terms == ["Summer 2027"]
    assert len(client.calls) == 1


def test_review_hardware_rejected(cfg):
    j = job("Software Engineer Intern")
    c = classify(j, cfg.criteria, cfg.location_tiers,
                 make_tb(FakeClient(review_resp(software=False, reason="ASIC verification"))))
    assert not c.eligible and c.reject_reason == "llm: ASIC verification"
    assert "llm" in c.categories


def test_review_masters_only_rejected(cfg):
    j = job("Software Engineer Intern")
    c = classify(j, cfg.criteria, cfg.location_tiers,
                 make_tb(FakeClient(review_resp(undergrad=False, reason="Master's students only"))))
    assert not c.eligible and c.reject_reason.startswith("llm: ") and "Master" in c.reject_reason


def test_review_api_error_rules_decide(cfg):
    j = job("Software Engineer Intern")
    tb = make_tb(FakeClient(RuntimeError("boom")))
    c = classify(j, cfg.criteria, cfg.location_tiers, tb)
    assert c.eligible and c.categories == ["swe"] and tb.fallbacks == 1


def test_review_cap_reached_rules_decide(cfg):
    client = FakeClient(review_resp(software=False))
    tb = make_tb(client, max_calls_per_scan=1)
    a = classify(job("Software Engineer Intern", i=1), cfg.criteria, cfg.location_tiers, tb)
    b = classify(job("Software Engineer Intern", i=2), cfg.criteria, cfg.location_tiers, tb)
    assert not a.eligible and b.eligible and tb.capped == 1 and len(client.calls) == 1
    assert "1 rejected" in tb.summary()


def test_review_prompt_truncates_description(cfg):
    j = job("Software Engineer Intern", description="word " * 2000)
    client = FakeClient(review_resp())
    classify(j, cfg.criteria, cfg.location_tiers, make_tb(client))
    prompt = client.calls[0]["messages"][0]["content"]
    assert "Acme" in prompt and "Toronto, ON" in prompt
    assert len(prompt) < llm_tiebreak.SNIPPET_CHARS + 400


# ---- generic tech-program titles -----------------------------------------------

GENERIC_TITLES = [
    "Co-op Student - IT",
    "IT Co-op Student (Winter 2027)",
    "Technology Internship Program - Summer 2027",
    "2027 Intern Program, Technology Innovation",
    "Digital Technology Co-op Student",
    "Summer Student - Technology",
    "Technical Analyst Intern",
]


@pytest.mark.parametrize("title", GENERIC_TITLES)
def test_generic_title_rejected_without_llm(cfg, title):
    c = classify(job(title), cfg.criteria, cfg.location_tiers)
    assert not c.eligible and c.reject_reason == "no swe-category term in title"


@pytest.mark.parametrize("title", GENERIC_TITLES)
def test_generic_title_accepted_only_on_llm_yes(cfg, title):
    client = FakeClient(review_resp(terms=["Summer 2027"]))
    tb = make_tb(client)
    c = classify(job(title), cfg.criteria, cfg.location_tiers, tb)
    assert c.eligible and c.categories == ["swe", "llm"] and c.reject_reason is None
    assert len(client.calls) == 1 and tb.generic_calls == 1
    assert "no explicit software term" in client.calls[0]["system"]
    assert "Summer 2027" in c.terms


def test_generic_title_llm_no_rejects(cfg):
    c = classify(job("Technical Analyst Intern"), cfg.criteria, cfg.location_tiers,
                 make_tb(FakeClient(review_resp(software=False, reason="business analysis"))))
    assert not c.eligible and c.reject_reason == "llm: business analysis"
    assert c.categories == ["llm"]


def test_generic_title_not_open_to_undergrads_rejects(cfg):
    c = classify(job("IT Co-op Student"), cfg.criteria, cfg.location_tiers,
                 make_tb(FakeClient(review_resp(undergrad=False, reason="MBA only"))))
    assert not c.eligible and c.reject_reason.startswith("llm: not open to undergrads")


@pytest.mark.parametrize("result", [RuntimeError("boom"), resp(stop="refusal"), resp(text="not json")])
def test_generic_title_rejected_when_llm_errors(cfg, result):
    tb = make_tb(FakeClient(result))
    c = classify(job("IT Co-op Student"), cfg.criteria, cfg.location_tiers, tb)
    assert not c.eligible and c.reject_reason == "no swe-category term in title"
    assert tb.calls == 1 and tb.fallbacks == 1


def test_generic_title_rejected_when_capped(cfg):
    client = FakeClient(review_resp())
    tb = make_tb(client, max_calls_per_scan=1)
    a = classify(job("IT Co-op Student", i=1), cfg.criteria, cfg.location_tiers, tb)
    b = classify(job("IT Co-op Student", i=2), cfg.criteria, cfg.location_tiers, tb)
    assert a.eligible and not b.eligible and tb.capped == 1 and len(client.calls) == 1


def test_generic_title_rejected_when_daily_cap_spent(cfg, tmp_path):
    path = tmp_path / "usage.json"
    llm_tiebreak._add_usage(path, 10_000_000, 10_000_000)
    client = FakeClient(review_resp())
    tb = llm_tiebreak.TieBreaker(LLMTiebreakConfig(), client, usage_path=path)
    c = classify(job("IT Co-op Student"), cfg.criteria, cfg.location_tiers, tb)
    assert not c.eligible and client.calls == []


@pytest.mark.parametrize("title", [
    "Data Analyst Co-op - Technology", "Digital Marketing Intern", "Technology Sales Intern",
    "Data Science Intern, Technology", "Business Analyst Co-op (Technology)",
    "Financial Analyst Intern - Technology", "QA Co-op Student - IT", "Quality Assurance Intern, Technology",
    "Test Analyst Intern - Technology", "Product Manager Intern - Technology",
    "HR Co-op Student - Technology", "Human Resources Intern - Technology",
])
def test_generic_prereject_makes_no_call(cfg, title):
    client = FakeClient()
    c = classify(job(title), cfg.criteria, cfg.location_tiers, make_tb(client))
    assert not c.eligible and client.calls == []


@pytest.mark.parametrize("title,kw", [
    ("Technology Intern", {"location": "Berlin, Germany"}),
    ("Technology Intern", {"description": "Requires 5+ years of experience."}),
    ("Senior Technology Intern", {}),
    ("Technology Analyst", {}),                      # no intern term
    ("Student Ambassador", {}),                      # no tech word
    ("It Intern", {}),                               # lowercase "it" is not IT
])
def test_generic_other_gates_block_the_call(cfg, title, kw):
    client = FakeClient()
    c = classify(job(title, **kw), cfg.criteria, cfg.location_tiers, make_tb(client))
    assert not c.eligible and client.calls == []


def test_generic_term_next_to_a_role_term_is_not_a_generic_call(cfg):
    client = FakeClient(review_resp())
    tb = make_tb(client)
    classify(job("Technology Software Engineer Intern"), cfg.criteria, cfg.location_tiers, tb)
    assert tb.generic_calls == 0 and tb.calls == 1
    assert "no explicit software term" not in client.calls[0]["system"]




def test_generic_calls_have_own_subcap():
    tb = make_tb(FakeClient(), max_calls_per_scan=10, max_generic_calls_per_scan=2)
    j = job("IT Co-op Student")
    assert [tb(j, generic=True) is not None for _ in range(3)] == [True, True, False]
    assert tb(job("Software Engineer Intern")) is not None  # strong titles still reviewed
    assert tb.generic_calls == 2 and tb.capped == 1


def test_generic_call_uses_described_text():
    client = FakeClient()
    tb = llm_tiebreak.TieBreaker(LLMTiebreakConfig(), client, describe=lambda j: "Build Java services")
    tb(job("IT Co-op Student"), generic=True)
    tb(job("Software Engineer Intern"))  # non-generic: describe not used
    assert "Build Java services" in client.calls[0]["messages"][0]["content"]
    assert "Build Java services" not in client.calls[1]["messages"][0]["content"]


def test_prereject_support_writer_recruiter_make_no_call(cfg):
    client = FakeClient()
    for t in ("Technical Writer Intern", "IT Support Co-op", "Technology Recruiter Intern",
              "Technology Risk Intern", "IT Audit Co-op", "Help Desk Technology Co-op"):
        c = classify(job(t), cfg.criteria, cfg.location_tiers, make_tb(client))
        assert not c.eligible, t
    assert client.calls == []


# ---- rejudge ----------------------------------------------------------------


def _rejudge_db(cfg, tmp_path):
    """Rows: 1 eligible SWE (LLM will reject), 2 rules-rejected ambiguous (LLM will accept),
    3 LLM-tagged, 4 too old, 5 no level, 6 eligible but the call fails."""
    path = str(tmp_path / "rj.db")
    conn = db.connect(path)
    specs = [
        (job("Software Engineer Intern", i=1), "2026-11-20T00:00:00+00:00", None),
        (job("Systems Engineer Intern", company="Lockheed Martin", i=2), "2026-11-21T00:00:00+00:00", None),
        (job("Software Engineer Intern", i=3), "2026-11-22T00:00:00+00:00", ["swe", "llm"]),
        (job("Software Engineer Intern", i=4), "2026-10-01T00:00:00+00:00", None),
        (job("Software Engineer", i=5), "2026-11-23T00:00:00+00:00", None),
        (job("Software Developer Intern", i=6), "2026-11-24T00:00:00+00:00", None),
    ]
    for j, seen, cats in specs:
        db.insert_posting(conn, j, seen)
        c = classify(j, cfg.criteria, cfg.location_tiers)
        if cats:
            c.categories = cats
        db.upsert_tags(conn, j.uid, c)
    conn.close()
    return path


def _rejudge(monkeypatch, cfg, client, args, **over):
    tb = make_tb(client, **over)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "_make_tiebreak", lambda c: tb)
    return runner.invoke(cli.app, ["rejudge", *args]), tb


def _dump(path):
    conn = db.connect(path)
    try:
        return [tuple(r) for r in conn.execute("SELECT * FROM posting_tags ORDER BY uid").fetchall()]
    finally:
        conn.close()


def test_rejudge_selects_only_intended_rows(cfg, tmp_path):
    path = _rejudge_db(cfg, tmp_path)
    conn = db.connect(path)
    rows = db.rejudge_rows(conn, "2026-11-01")
    conn.close()
    assert [r["uid"].split(":")[2] for r in rows] == ["1", "2", "6"]


def test_rejudge_out_writes_no_db_and_lists_flips(monkeypatch, cfg, tmp_path):
    path, out = _rejudge_db(cfg, tmp_path), tmp_path / "out.json"
    before = _dump(path)
    client = FakeClient(review_resp(software=False, reason="hardware"), review_resp(), RuntimeError("x"))
    r, tb = _rejudge(monkeypatch, cfg, client,
                     ["--since", "2026-11-01", "--out", str(out), "--db", path])
    assert r.exit_code == 0, r.output
    assert _dump(path) == before
    entries = json.loads(out.read_text())
    by_id = {e["uid"].split(":")[2]: e for e in entries}
    assert sorted(by_id) == ["1", "2"]  # the failed call (6) produces no entry
    a, b = by_id["1"], by_id["2"]
    assert a["old"]["eligible"] and not a["new"]["eligible"]
    assert a["new"]["reject_reason"] == "llm: hardware" and a["new"]["categories"] == ["llm"]
    assert not b["old"]["eligible"] and b["new"]["eligible"] and b["new"]["categories"] == ["swe", "llm"]
    assert b["old"]["reject_reason"] == "no swe-category term in title"
    assert {"uid", "company", "title", "location_raw", "url", "first_seen_at", "last_seen_at"} <= set(a)
    assert "1 rejected -> eligible, 1 eligible -> rejected" in r.output and "1 fell back" in r.output
    assert "last error: RuntimeError" in r.output


def test_rejudge_reports_capped_rows(monkeypatch, cfg, tmp_path):
    path, out = _rejudge_db(cfg, tmp_path), tmp_path / "out.json"
    r, tb = _rejudge(monkeypatch, cfg, FakeClient(review_resp(software=False)),
                     ["--since", "2026-11-01", "--out", str(out), "--max-calls", "1", "--db", path],
                     max_calls_per_scan=5)
    assert r.exit_code == 0 and tb.calls == 1 and tb.capped == 2
    assert "2 row(s) left unjudged" in r.output


def test_rejudge_apply_writes_tags_and_is_idempotent(monkeypatch, cfg, tmp_path):
    path, out = _rejudge_db(cfg, tmp_path), tmp_path / "out.json"
    _rejudge(monkeypatch, cfg, FakeClient(review_resp(software=False), review_resp(), RuntimeError("x")),
             ["--since", "2026-11-01", "--out", str(out), "--db", path])
    entries = json.loads(out.read_text())
    entries.append({**entries[0], "uid": "gone:Acme:999"})  # no longer in the DB
    out.write_text(json.dumps(entries))
    r = runner.invoke(cli.app, ["rejudge", "--apply", str(out), "--db", path])
    assert r.exit_code == 0 and "Wrote 2 tag(s); 1 now eligible." in r.output
    after = _dump(path)
    r2 = runner.invoke(cli.app, ["rejudge", "--apply", str(out), "--db", path])
    assert r2.exit_code == 0 and "Wrote 2 tag(s)" in r2.output
    conn = db.connect(path)
    rows = {r["uid"].split(":")[2]: db.tags_from_row(r) for r in conn.execute("SELECT * FROM posting_tags").fetchall()}
    conn.close()
    assert not rows["1"].eligible and rows["2"].eligible and len(after) == 6


def test_rejudge_argument_validation(monkeypatch, cfg, tmp_path):
    path, f = str(tmp_path / "x.db"), str(tmp_path / "f.json")
    for args in ([], ["--since", "2026-11-01"], ["--out", f], ["--apply", f, "--out", f],
                 ["--apply", f, "--since", "2026-11-01"], ["--since", "bad", "--out", f]):
        r, _ = _rejudge(monkeypatch, cfg, FakeClient(), [*args, "--db", path])
        assert r.exit_code == 2, args


def test_rejudge_exits_nonzero_without_tiebreak(monkeypatch, cfg, tmp_path):
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "_make_tiebreak", lambda c: None)
    r = runner.invoke(cli.app, ["rejudge", "--since", "2026-11-01", "--out", str(tmp_path / "o.json"),
                                "--db", str(tmp_path / "x.db")])
    assert r.exit_code == 1 and "ANTHROPIC_API_KEY" in r.output


def test_rejudge_never_fetches_board_descriptions(monkeypatch, cfg, tmp_path):
    def boom(job):
        raise AssertionError("board request during rejudge")

    monkeypatch.setattr(llm_tiebreak, "_workday_description", boom)
    path = str(tmp_path / "wd.db")
    conn = db.connect(path)
    j = Job(source="workday", company="Acme", external_id="1", title="IT Co-op Student",
            url="https://jobs.example/1", location="Toronto, ON")
    db.insert_posting(conn, j, "2026-11-20T00:00:00+00:00")
    db.upsert_tags(conn, j.uid, classify(j, cfg.criteria, cfg.location_tiers))
    conn.close()
    r, tb = _rejudge(monkeypatch, cfg, FakeClient(review_resp()),
                     ["--since", "2026-11-01", "--out", str(tmp_path / "o.json"), "--db", path])
    assert r.exit_code == 0, r.output
    assert tb.calls == 1 and tb.decided == 1
