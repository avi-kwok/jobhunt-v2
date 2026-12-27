"""Eightfold adapter against mocked responses (no network)."""

import json
import os
import threading
import warnings
from http.cookiejar import MozillaCookieJar
from pathlib import Path

import httpx
import pytest
import respx

from jobhunt.adapters import base, eightfold
from jobhunt.adapters.eightfold import MAX_PAGES, QUERIES, EightfoldAdapter
from jobhunt.models import CompanyConfig

FIX = Path(__file__).parent / "fixtures" / "eightfold"
HOST = "ex.eightfold.ai"
PCSX = f"https://{HOST}/api/pcsx/search"
LEGACY = f"https://{HOST}/api/apply/v2/jobs"
CO = CompanyConfig(name="Ex", ats="eightfold", host=HOST, slug="ex.com")


def fx(name):
    return json.loads((FIX / name).read_text())


def pcsx_body(ids, count):
    return {"data": {"positions": [{"id": i, "name": f"Intern {i}"} for i in ids], "count": count}}


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("jobhunt.adapters.base.time.sleep", lambda s: None)
    monkeypatch.setattr(eightfold.time, "sleep", lambda s: None)


@respx.mock
def test_pcsx_parses_fields():
    respx.get(PCSX).mock(return_value=httpx.Response(200, json=fx("pcsx_page.json")))
    jobs = EightfoldAdapter().fetch(CO)
    assert [j.external_id for j in jobs] == ["1", "2"]  # same ids across 3 queries -> deduped
    j = jobs[0]
    assert j.source == "eightfold" and j.company == "Ex"
    assert j.url == f"https://{HOST}/careers/job/1"
    assert j.location == "Plano,Texas,United States" and j.department == "Eng"
    assert j.posted_at.year == 2026
    assert len(respx.calls) == len(QUERIES)
    assert all(c.request.url.params["sort_by"] == "timestamp" for c in respx.calls)


@respx.mock
def test_search_union_across_queries():
    def handler(request):
        q = request.url.params["query"]
        ids = {"intern": [1, 2], "co-op": [2, 3], "student": [4]}[q]
        return httpx.Response(200, json=pcsx_body(ids, len(ids)))

    respx.get(PCSX).mock(side_effect=handler)
    jobs = EightfoldAdapter().fetch(CO)
    assert sorted(j.external_id for j in jobs) == ["1", "2", "3", "4"]


@respx.mock
def test_pagination_advances_start():
    def handler(request):
        if request.url.params["query"] != "intern":
            return httpx.Response(200, json=pcsx_body([], 0))
        start = int(request.url.params["start"])
        ids = list(range(start, min(start + 10, 25)))
        return httpx.Response(200, json=pcsx_body(ids, 25))

    respx.get(PCSX).mock(side_effect=handler)
    jobs = EightfoldAdapter().fetch(CO)
    assert len(jobs) == 25


@respx.mock
def test_page_cap():
    def handler(request):
        start = int(request.url.params["start"])
        return httpx.Response(200, json=pcsx_body(range(start, start + 10), 100000))

    respx.get(PCSX).mock(side_effect=handler)
    eightfold_calls = len(QUERIES) * MAX_PAGES
    EightfoldAdapter().fetch(CO)
    assert len(respx.calls) == eightfold_calls


@respx.mock
def test_falls_back_to_legacy_and_remembers():
    respx.get(PCSX).mock(return_value=httpx.Response(403, json={"message": "no"}))
    legacy = respx.get(LEGACY).mock(return_value=httpx.Response(200, json=fx("legacy_page.json")))
    ad = EightfoldAdapter()
    jobs = ad.fetch(CO)
    assert [j.external_id for j in jobs] == ["7"]
    assert jobs[0].url == "https://x.example.com/careers/job/7"
    assert jobs[0].location == "Los Gatos,California,United States"
    assert legacy.call_count == len(QUERIES)
    pcsx_calls = len([c for c in respx.calls if c.request.url.path.endswith("/search")])
    ad.fetch(CO)  # mode pinned: no more pcsx probing
    assert len([c for c in respx.calls if c.request.url.path.endswith("/search")]) == pcsx_calls


@respx.mock
def test_html_response_falls_back():
    respx.get(PCSX).mock(return_value=httpx.Response(200, text="<html>nope</html>"))
    respx.get(LEGACY).mock(return_value=httpx.Response(200, json=fx("legacy_page.json")))
    assert len(EightfoldAdapter().fetch(CO)) == 1


@respx.mock
def test_pcsx_429_does_not_probe_legacy_or_pin():
    respx.get(PCSX).mock(return_value=httpx.Response(429))
    legacy = respx.get(LEGACY).mock(return_value=httpx.Response(200, json=fx("legacy_page.json")))
    ad = EightfoldAdapter()
    with pytest.raises(httpx.HTTPStatusError):
        ad.fetch(CO)
    assert legacy.call_count == 0
    assert HOST not in ad._mode


@respx.mock
def test_empty_board():
    respx.get(PCSX).mock(return_value=httpx.Response(200, json=pcsx_body([], 0)))
    assert EightfoldAdapter().fetch(CO) == []


@respx.mock
def test_http_error_propagates():
    respx.get(PCSX).mock(return_value=httpx.Response(403))
    respx.get(LEGACY).mock(return_value=httpx.Response(403))
    with pytest.raises(httpx.HTTPStatusError):
        EightfoldAdapter().fetch(CO)


def test_needs_host_and_domain():
    with pytest.raises(ValueError):
        EightfoldAdapter().fetch(CompanyConfig(name="X", ats="eightfold"))


@respx.mock
def test_pinned_mode_skips_pcsx_probe():
    legacy = respx.get(LEGACY).mock(return_value=httpx.Response(200, json=fx("legacy_page.json")))
    pcsx = respx.get(PCSX).mock(return_value=httpx.Response(403))
    co = CompanyConfig(name="Ex", ats="eightfold", host=HOST, slug="ex.com", eightfold_mode="legacy")
    EightfoldAdapter().fetch(co)
    assert pcsx.call_count == 0 and legacy.call_count == len(QUERIES)


@respx.mock
def test_pause_between_requests_not_before_first(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(eightfold.time, "sleep", sleeps.append)

    def handler(request):
        start = int(request.url.params["start"])
        ids = list(range(start, min(start + 10, 25))) if request.url.params["query"] == "intern" else []
        return httpx.Response(200, json=pcsx_body(ids, 25 if ids else 0))

    respx.get(PCSX).mock(side_effect=handler)
    EightfoldAdapter().fetch(CO)
    assert len(respx.calls) == 3 + len(QUERIES) - 1  # 3 intern pages, 1 each for the other queries
    assert len(sleeps) == len(respx.calls) - 1
    assert all(eightfold.REQUEST_GAP[0] <= s <= eightfold.REQUEST_GAP[1] for s in sleeps)


# ---- cookies kept between scheduled scans -----------------------------------

YEAR = "Max-Age=31536000; Path=/"
STORE = f"eightfold_cookies_{HOST}.txt"
HEADER = "# Netscape HTTP Cookie File\n"


def set_cookies(vscid="host-1"):
    return [
        ("set-cookie", f"_vs=vs-1; Domain=.eightfold.ai; {YEAR}"),
        ("set-cookie", f"_vscidv2=v2-1; Domain=.eightfold.ai; {YEAR}"),
        ("set-cookie", f"_vscid={vscid}; {YEAR}"),
    ]


def ok(*, headers=None, ids=(1,), count=1):
    return httpx.Response(200, headers=headers, json=pcsx_body(ids, count))


def scheduled(state_dir):
    ad = EightfoldAdapter()
    ad.state_dir = state_dir
    return ad


def stored(path):
    jar = MozillaCookieJar()
    jar.load(path)
    return {c.name: c.value for c in jar}


@respx.mock
def test_cookies_are_sent_on_the_first_request_of_the_next_scan(tmp_path):
    respx.get(PCSX).mock(return_value=ok(headers=set_cookies()))
    scheduled(tmp_path).fetch(CO)
    assert (tmp_path / STORE).exists()
    respx.calls.clear()
    scheduled(tmp_path).fetch(CO)
    sent = respx.calls[0].request.headers["cookie"]
    assert all(c in sent for c in ("_vs=vs-1", "_vscidv2=v2-1", "_vscid=host-1"))


@respx.mock
def test_refreshed_cookie_replaces_the_stored_one(tmp_path):
    respx.get(PCSX).mock(side_effect=[ok(headers=set_cookies()), ok(headers=set_cookies("host-2")), ok()])
    scheduled(tmp_path).fetch(CO)
    assert stored(tmp_path / STORE)["_vscid"] == "host-2"


@respx.mock
def test_no_state_dir_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    respx.get(PCSX).mock(return_value=ok(headers=set_cookies()))
    EightfoldAdapter().fetch(CO)
    assert list(tmp_path.iterdir()) == []


@respx.mock
def test_saved_cookies_change_neither_requests_nor_pacing(tmp_path, monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(eightfold.time, "sleep", sleeps.append)
    respx.get(PCSX).mock(return_value=ok(headers=set_cookies()))
    runs = []
    for _ in range(2):
        sleeps.clear()
        respx.calls.clear()
        scheduled(tmp_path).fetch(CO)
        runs.append(([str(c.request.url) for c in respx.calls], len(sleeps)))
    assert runs[0] == runs[1]


@pytest.mark.parametrize("content", [
    None,
    b"garbage\n",
    b"\xff\xfe\x00 not utf-8\n",
    HEADER.encode() + b"not a cookie line\n",
    "state_dir is a file",
])
@respx.mock
def test_bad_store_never_fails_the_company(tmp_path, content):
    respx.get(PCSX).mock(return_value=ok(headers=set_cookies()))
    state_dir = tmp_path
    if isinstance(content, str):
        state_dir = tmp_path / "plain"
        state_dir.write_text(content)
    elif content is not None:
        (tmp_path / STORE).write_bytes(content)
    jobs = scheduled(state_dir).fetch(CO)
    assert jobs == EightfoldAdapter().fetch(CO)


@respx.mock
def test_corrupt_store_is_not_echoed(tmp_path, capsys, caplog):
    (tmp_path / STORE).write_text(HEADER + ".eightfold.ai\tTRUE\t/\tFALSE\t_vs\tMARKER-SECRET\n")
    respx.get(PCSX).mock(return_value=ok())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        scheduled(tmp_path).fetch(CO)
    out = capsys.readouterr()
    seen = out.out + out.err + caplog.text + "".join(str(w.message) for w in caught)
    assert "MARKER-SECRET" not in seen


@respx.mock
def test_expired_cookie_is_not_sent(tmp_path):
    (tmp_path / STORE).write_text(HEADER + ".eightfold.ai\tTRUE\t/\tFALSE\t1000\t_vs\told\n")
    respx.get(PCSX).mock(return_value=ok())
    scheduled(tmp_path).fetch(CO)
    assert "cookie" not in respx.calls[0].request.headers


@pytest.mark.parametrize("status", [500, 429])
@respx.mock
def test_failed_fetch_removes_the_cookie_file(tmp_path, status):
    def handler(request):
        if request.url.params["start"] == "0":
            return ok(headers=set_cookies(), count=20)
        return httpx.Response(status)

    (tmp_path / STORE).write_text(HEADER)
    respx.get(PCSX).mock(side_effect=handler)
    with pytest.raises(httpx.HTTPStatusError):
        scheduled(tmp_path).fetch(CO)
    assert not (tmp_path / STORE).exists()


@respx.mock
def test_failed_removal_keeps_the_original_error(tmp_path):
    (tmp_path / STORE).mkdir()
    respx.get(PCSX).mock(return_value=httpx.Response(500))
    respx.get(LEGACY).mock(return_value=httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        scheduled(tmp_path).fetch(CO)


@respx.mock
def test_retried_429_is_a_success_and_saves(tmp_path):
    respx.get(PCSX).mock(side_effect=[httpx.Response(429), ok(headers=set_cookies()), ok(), ok()])
    assert len(scheduled(tmp_path).fetch(CO)) == 1
    assert stored(tmp_path / STORE)["_vscid"] == "host-1"


@pytest.mark.parametrize("save_fails", [False, True])
@respx.mock
def test_store_is_owner_only_and_leaves_no_temp_file(tmp_path, monkeypatch, save_fails):
    def refuse(*a):
        raise OSError("disk full")

    if save_fails:
        monkeypatch.setattr(eightfold.os, "replace", refuse)
    respx.get(PCSX).mock(return_value=ok(headers=set_cookies()))
    previous = os.umask(0o022)
    try:
        assert len(scheduled(tmp_path).fetch(CO)) == 1
    finally:
        os.umask(previous)
    assert [p.name for p in tmp_path.iterdir()] == ([] if save_fails else [STORE])
    if not save_fails:
        assert (tmp_path / STORE).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("hosts", [
    ["a.eightfold.ai", "b.eightfold.ai", "c.eightfold.ai"],
    [HOST, HOST],
])
@respx.mock
def test_concurrent_saves(tmp_path, monkeypatch, hosts):
    meet = threading.Barrier(len(hosts))
    replace = os.replace

    def together(src, dst):
        meet.wait(timeout=5)
        replace(src, dst)

    monkeypatch.setattr(eightfold.os, "replace", together)
    respx.get(url__regex=r"/api/pcsx/search").mock(return_value=ok(headers=set_cookies()))
    errors: list[BaseException] = []

    def run(host):
        try:
            scheduled(tmp_path).fetch(CompanyConfig(name=host, ats="eightfold", host=host, slug="ex.com"))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(h,)) for h in hosts]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    names = sorted(f"eightfold_cookies_{h}.txt" for h in set(hosts))
    assert sorted(p.name for p in tmp_path.iterdir()) == names
    assert all(stored(tmp_path / n)["_vscid"] == "host-1" for n in names)


@respx.mock
def test_refusal_log_has_no_cookie_values(tmp_path):
    base.begin_scan()
    respx.get(PCSX).mock(side_effect=[ok(headers=set_cookies("MARKER-SECRET"), count=20)]
                         + [httpx.Response(429, headers=set_cookies("MARKER-SECRET"))] * 3)
    with pytest.raises(httpx.HTTPStatusError):
        scheduled(tmp_path).fetch(CO)
    rows = base.STATS.refusals()
    assert rows and "MARKER-SECRET" not in json.dumps(rows)


@pytest.mark.parametrize("failure", [httpx.ConnectError("down"), httpx.Response(200, text="<html>")])
@respx.mock
def test_non_status_failure_removes_the_cookie_file(tmp_path, failure):
    (tmp_path / STORE).write_text(HEADER)
    respx.get(url__regex=r"/api/").mock(side_effect=[failure] * 8)
    with pytest.raises((httpx.HTTPError, ValueError)):
        scheduled(tmp_path).fetch(CO)
    assert not (tmp_path / STORE).exists()


@respx.mock
def test_failure_leaves_other_hosts_cookies(tmp_path):
    other = tmp_path / "eightfold_cookies_other.eightfold.ai.txt"
    other.write_text(HEADER)
    respx.get(url__regex=r"/api/").mock(return_value=httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        scheduled(tmp_path).fetch(CO)
    assert other.exists()


@respx.mock
def test_each_save_uses_its_own_temp_file_beside_the_store(tmp_path, monkeypatch):
    sources = []
    replace = os.replace
    monkeypatch.setattr(eightfold.os, "replace", lambda s, d: (sources.append(Path(s)), replace(s, d)))
    respx.get(PCSX).mock(return_value=ok(headers=set_cookies()))
    scheduled(tmp_path).fetch(CO)
    scheduled(tmp_path).fetch(CO)
    assert len(set(sources)) == 2
    assert {s.parent for s in sources} == {tmp_path}
