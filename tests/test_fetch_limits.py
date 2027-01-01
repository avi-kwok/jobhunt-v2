"""request_with_retry: size and time limits, redirects, retries unchanged."""

from __future__ import annotations

import gzip
import socket

import httpx
import pytest
import respx

from jobhunt.adapters import base

URL = "https://boards.example/jobs"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(base.time, "sleep", lambda s: None)


def get(follow=True, **kw):
    with httpx.Client(follow_redirects=follow) as c:
        return base.request_with_retry(c, "GET", URL, **kw)


@respx.mock
def test_body_is_readable_after_the_call():
    respx.get(URL).respond(200, json={"a": 1})
    r = get()
    assert r.json() == {"a": 1} and r.text and r.content


@respx.mock
def test_decoded_size_is_limited(monkeypatch):
    monkeypatch.setattr(base, "MAX_RESPONSE_BYTES", 1000)
    route = respx.get(URL).respond(200, content=gzip.compress(b"x" * 5000), headers={"content-encoding": "gzip"})
    with pytest.raises(base.RequestRefused, match="too large"):
        get()
    assert route.call_count == 1
    route.respond(200, content=b"x" * 1000)
    assert len(get().content) == 1000


@respx.mock
def test_a_50_mb_body_passes_the_real_limit():
    size = 50 * 1024 * 1024
    respx.get(URL).respond(200, content=gzip.compress(b"x" * size, 1), headers={"content-encoding": "gzip"})
    r = get()
    assert type(r.content) is bytes and len(r.content) == size


class Trickle(httpx.SyncByteStream):
    def __init__(self, clock):
        self.clock = clock

    def __iter__(self):
        for _ in range(10):
            self.clock[0] += 50
            yield b"x"


@respx.mock
def test_total_time_is_limited_and_retried(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: clock[0])
    route = respx.get(URL).mock(side_effect=lambda r: httpx.Response(200, stream=Trickle(clock)))
    with pytest.raises(httpx.ReadTimeout):
        get()
    assert route.call_count == 3


@pytest.mark.parametrize("target", [
    "http://127.0.0.1/x", "http://10.0.0.5/x", "http://192.168.1.1/x", "http://172.16.0.1/x",
    "http://169.254.169.254/latest", "http://[::1]/x", "http://[fe80::1]/x", "http://[::ffff:127.0.0.1]/x",
    "http://0.0.0.0/x", "https://internal.example/x",
])
@respx.mock
def test_redirect_to_a_non_public_address_is_refused(monkeypatch, target):
    monkeypatch.setattr(base.socket, "getaddrinfo",
                        lambda h, *a, **k: [(0, 0, 0, "", ("10.1.1.1" if h == "internal.example" else h, 0))])
    respx.get(URL).respond(302, headers={"location": target})
    hit = respx.get(target).respond(200)
    with pytest.raises(base.RequestRefused, match="redirect"):
        get()
    assert not hit.called


@respx.mock
def test_public_redirect_is_followed(monkeypatch):
    monkeypatch.setattr(base.socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("93.184.216.34", 0))])
    respx.get(URL).respond(301, headers={"location": "https://other.example/jobs"})
    respx.get("https://other.example/jobs").respond(200, text="ok")
    r = get()
    assert r.text == "ok" and r.url.host == "other.example" and len(r.history) == 1


@respx.mock
def test_unresolvable_redirect_target_is_left_to_the_connection(monkeypatch):
    def fail(*a, **k):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(base.socket, "getaddrinfo", fail)
    respx.get(URL).respond(302, headers={"location": "https://gone.example/x"})
    respx.get("https://gone.example/x").respond(200, text="ok")
    assert get().text == "ok"


@respx.mock
def test_redirects_are_not_followed_unless_the_client_follows():
    respx.get(URL).respond(302, headers={"location": "https://other.example/jobs"})
    assert get(follow=False).status_code == 302
    assert get(follow=True, follow_redirects=False).status_code == 302


@respx.mock
def test_endless_redirects_stop(monkeypatch):
    monkeypatch.setattr(base.socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("93.184.216.34", 0))])
    route = respx.get(URL).respond(302, headers={"location": URL})
    with pytest.raises(httpx.TooManyRedirects):
        get()
    assert route.call_count <= 25


@respx.mock
def test_transient_status_is_still_retried_and_json_posted():
    route = respx.post(URL).mock(side_effect=[httpx.Response(503), httpx.Response(200, json=[1])])
    with httpx.Client() as c:
        assert base.request_with_retry(c, "POST", URL, json={"q": 1}).json() == [1]
    assert route.call_count == 2 and route.calls[1].request.content == b'{"q": 1}'
