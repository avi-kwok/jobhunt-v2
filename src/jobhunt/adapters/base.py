"""Adapter ABC, shared httpx client, HTML->text helpers, and a registry."""

from __future__ import annotations

import io
import ipaddress
import os
import random
import re
import socket
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from abc import ABC, abstractmethod
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Type, TypedDict
from urllib.parse import urlsplit

import httpx

from ..models import CompanyConfig, Job

# Polite crawling convention: identify the tool and give sites a contact.
# Set JOBHUNT_CONTACT in .env to your own address — without it we send no
# contact at all, so a fork never scrapes career sites identifying as someone
# else. Keep your address out of the committed source.
_CONTACT = os.environ.get("JOBHUNT_CONTACT", "").strip()
USER_AGENT = (
    f"jobhunt/0.1 (personal internship scanner; contact {_CONTACT})"
    if _CONTACT
    else "jobhunt/0.1 (personal internship scanner)"
)
DEFAULT_TIMEOUT = 20.0
DESCRIPTION_MAX_CHARS = 2000


def make_client(timeout: float = DEFAULT_TIMEOUT) -> httpx.Client:
    """A shared-style httpx client with a descriptive UA and sane timeout."""
    return httpx.Client(
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        timeout=timeout,
        follow_redirects=True,
    )


RETRY_AFTER_CAP = 60.0  # never sleep longer than this on a server's Retry-After
MAX_RESPONSE_BYTES = 150 * 1024 * 1024
MAX_REQUEST_SECONDS = 120.0


class RequestRefused(httpx.RequestError):
    pass


def _check_public(url: httpx.URL) -> None:
    try:
        found = socket.getaddrinfo(url.host, None)
    except OSError:
        return
    for *_, address in found:
        ip = ipaddress.ip_address(address[0].split("%")[0])
        if not (getattr(ip, "ipv4_mapped", None) or ip).is_global:
            raise RequestRefused(f"redirect to a non-public address refused ({url.host})")


def _send(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    follow = kwargs.pop("follow_redirects", client.follow_redirects)
    request = client.build_request(method, url, **kwargs)
    deadline = time.monotonic() + MAX_REQUEST_SECONDS
    history: list[httpx.Response] = []
    while True:
        resp = client.send(request, stream=True, follow_redirects=False)
        try:
            if follow and resp.next_request is not None:
                if len(history) >= client.max_redirects:
                    raise httpx.TooManyRedirects("too many redirects", request=request)
                request = resp.next_request
                _check_public(request.url)
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout("request took too long", request=request)
                history.append(resp)
                continue
            body = io.BytesIO()  # getvalue() hands the buffer over without copying it
            for chunk in resp.iter_bytes():
                body.write(chunk)
                if body.tell() > MAX_RESPONSE_BYTES:
                    raise RequestRefused("response too large", request=request)
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout("request took too long", request=request)
            resp._content = body.getvalue()
            resp.history = history
            return resp
        finally:
            resp.close()


class BotChallenge(httpx.HTTPStatusError):
    """The server answered with a Cloudflare bot challenge (header `cf-mitigated: challenge`).

    Not a rate limit and not transient: request_with_retry raises it at once, never retries.
    `partial` holds the postings already fetched from the company when the challenge arrived.
    """

    partial: tuple = ()


REFUSAL_HEADERS = ("server", "via", "retry-after", "cf-mitigated")


_SECRET_PARAM = re.compile(r"(?i)([?&](?:[\w-]*(?:token|secret|signature|password)|api[_-]?key|access[_-]key|key|sig|auth)=)[^&]*")


def _is_challenge(resp: httpx.Response) -> bool:
    return resp.headers.get("cf-mitigated", "").strip().lower() == "challenge"


class RefusalRow(TypedDict, total=False):
    n: int
    t: float
    gap: float | None
    ms: int
    attempt: int
    new_conn: bool
    path: str
    status: int | str
    headers: dict[str, str]  # refused attempts only
    final_host: str


class HostStats:
    """Thread-safe per-host request counters for ONE scan (reset by begin_scan()).

    Adapters call request_with_retry from worker threads, so every update takes the lock.
    `consecutive` counts back-to-back 429/403 answers; any other answer resets it (the
    scheduler's circuit breaker reads it).
    """

    FIELDS = ("requests", "429", "403", "5xx", "retries", "retry_after_honored",
              "skipped_by_breaker")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hosts: dict[str, dict[str, int]] = {}
        self._consec: dict[str, int] = {}
        self._first_fail: dict[str, dict] = {}
        self._caution: set[str] = set()
        self._t0 = time.monotonic()
        self._attempts: dict[str, list[tuple[float, float, RefusalRow]]] = {}

    def _h(self, host: str) -> dict[str, int]:
        return self._hosts.setdefault(host, dict.fromkeys(self.FIELDS, 0))

    def add(self, host: str, field: str, n: int = 1) -> None:
        with self._lock:
            self._h(host)[field] += n

    def record_response(self, host: str, status: int, headers=None) -> None:
        with self._lock:
            h = self._h(host)
            h["requests"] += 1
            if (status in (429, 403) or status >= 500) and host not in self._first_fail:
                # evidence to tell a Cloudflare challenge from a plain rate limit; never body or URL
                get = headers.get if headers is not None else (lambda k: None)
                self._first_fail[host] = {
                    "status": status, "cf_mitigated": get("cf-mitigated"),
                    "retry_after": get("retry-after"), "server": get("server"),
                    "content_type": get("content-type"),
                }
            if status in (429, 403):
                h[str(status)] += 1
                self._consec[host] = self._consec.get(host, 0) + 1
            else:
                self._consec[host] = 0
                if status >= 500:
                    h["5xx"] += 1

    def caution(self, ats: str) -> None:
        """Mark an ATS as being challenged this scan (adapters slow down, extras are skipped)."""
        with self._lock:
            self._caution.add(ats)

    def in_caution(self, ats: str) -> bool:
        with self._lock:
            return ats in self._caution

    def record_transport_error(self, host: str) -> None:
        with self._lock:
            self._h(host)["requests"] += 1

    def record_attempt(self, host: str, start: float, attempt: int, new_conn: bool, path: str,
                       outcome: httpx.Response | httpx.TransportError) -> None:
        end = time.monotonic()
        row: RefusalRow = {
            "t": round(start - self._t0, 2), "ms": round((end - start) * 1000), "attempt": attempt,
            "new_conn": new_conn, "path": _SECRET_PARAM.sub(r"\1***", path),
        }
        if isinstance(outcome, httpx.Response):
            row["status"] = outcome.status_code
            if outcome.history and outcome.url.host != host:
                row["final_host"] = outcome.url.host
            if outcome.status_code in (429, 403) or _is_challenge(outcome):
                row["headers"] = {k: v for k, v in outcome.headers.items()
                                  if k in REFUSAL_HEADERS or "ratelimit" in k}
        else:
            row["status"] = type(outcome).__name__
        with self._lock:
            self._attempts.setdefault(host, []).append((start, end, row))

    def refusals(self) -> dict[str, list[RefusalRow]]:
        """Every attempt, in send order, for each host that refused at least one this scan."""
        out: dict[str, list[RefusalRow]] = {}
        with self._lock:
            for host, attempts in sorted(self._attempts.items()):
                if all("headers" not in row for *_, row in attempts):
                    continue
                busy_until: float | None = None
                for n, (start, end, row) in enumerate(sorted(attempts, key=lambda a: a[0]), 1):
                    # measured from the latest end so far: negative means requests overlapped
                    gap = None if busy_until is None else round(start - busy_until, 2)
                    out.setdefault(host, []).append({**row, "n": n, "gap": gap})
                    busy_until = end if busy_until is None else max(busy_until, end)
        return out

    def count(self, host: str, field: str) -> int:
        with self._lock:
            return self._hosts.get(host, {}).get(field, 0)

    def consecutive(self, host: str) -> int:
        with self._lock:
            return self._consec.get(host, 0)

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {h: dict(v) for h, v in sorted(self._hosts.items())}

    def failures(self) -> dict[str, dict]:
        """Per host, the first failed response (429, 403 or 5xx) of this scan."""
        with self._lock:
            return {h: dict(v) for h, v in sorted(self._first_fail.items())}


STATS = HostStats()


def begin_scan() -> HostStats:
    """Start a fresh per-scan stats object (module-global so Workday's inner threads share it)."""
    global STATS
    STATS = HostStats()
    return STATS


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Retry-After as seconds: delta-seconds or an HTTP-date. None if absent/unparseable.
    Result is clamped to [0, RETRY_AFTER_CAP]."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return min(float(value), RETRY_AFTER_CAP)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delta = (when - (now or datetime.now(timezone.utc))).total_seconds()
    return min(max(delta, 0.0), RETRY_AFTER_CAP)


def request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    retries: int = 3,
    backoff: float = 1.0,
    **kwargs,
) -> httpx.Response:
    """Issue a request, retrying transient failures with exponential backoff.

    A Cloudflare bot challenge (`cf-mitigated: challenge`, any status) raises BotChallenge on
    the first answer: retrying only adds requests against the block.

    On HTTP 429/503 the server's `Retry-After` header (seconds or HTTP-date, capped at
    RETRY_AFTER_CAP) is honored instead of the exponential schedule; a little random jitter
    is added to every wait so retries don't hammer in lockstep. Every attempt is counted in
    STATS under the URL's host.
    """
    host = urlsplit(url).hostname or ""
    path = client.build_request(method, url, params=kwargs.get("params")).url.raw_path.decode("ascii")
    extensions = dict(kwargs.pop("extensions", None) or {})
    caller_trace = extensions.get("trace")
    last_exc: Exception | None = None
    for attempt in range(retries):
        events: set[str] = set()

        def trace(name: str, info: dict) -> None:
            events.add(name)
            if caller_trace is not None:
                caller_trace(name, info)

        extensions["trace"] = trace
        start = time.monotonic()
        try:
            resp = _send(client, method, url, extensions=extensions, **kwargs)
        except httpx.TransportError as exc:
            STATS.record_attempt(host, start, attempt, "connection.connect_tcp.started" in events, path, exc)
            STATS.record_transport_error(host)
            last_exc = exc
            if attempt == retries - 1:
                break
            STATS.add(host, "retries")
            time.sleep(backoff * (2**attempt) + random.uniform(0, 0.5))
            continue

        STATS.record_attempt(host, start, attempt, "connection.connect_tcp.started" in events, path, resp)
        STATS.record_response(host, resp.status_code, resp.headers)
        if _is_challenge(resp):
            raise BotChallenge(
                f"bot challenge {resp.status_code}", request=resp.request, response=resp
            )
        # retry on transient server / rate-limit statuses
        if resp.status_code in (429, 500, 502, 503, 504):
            last_exc = httpx.HTTPStatusError(
                f"transient {resp.status_code}", request=resp.request, response=resp
            )
            if attempt == retries - 1:
                break
            wait = backoff * (2**attempt)
            if resp.status_code in (429, 503):
                honored = parse_retry_after(resp.headers.get("Retry-After"))
                if honored is not None:
                    wait = honored
                    STATS.add(host, "retry_after_honored")
            STATS.add(host, "retries")
            time.sleep(wait + random.uniform(0, 0.5))
            continue

        return resp

    assert last_exc is not None
    raise last_exc


class _TextExtractor(HTMLParser):
    """Collapse HTML into readable plaintext, keeping paragraph breaks."""

    _BLOCK = {"p", "br", "li", "div", "tr", "h1", "h2", "h3", "h4", "ul", "ol"}

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in self._BLOCK:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._BLOCK:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def html_to_text(html: str | None, max_chars: int = DESCRIPTION_MAX_CHARS) -> str | None:
    """Strip HTML to plaintext, collapse whitespace, and truncate."""
    if not html:
        return None
    parser = _TextExtractor()
    parser.feed(html)
    text = unescape(parser.text())
    # collapse runs of blank lines / spaces
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*", "\n\n", text)
    text = text.strip()
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "…"
    return text or None


class Adapter(ABC):
    """Base class for every ATS adapter."""

    # subclasses set this to their registry key (e.g. "greenhouse")
    ats: str = ""

    state_dir: Path | None = None  # set for scheduled scans; where an adapter may keep state between them

    def __init__(self, client: httpx.Client | None = None):
        self._client = client
        self._owns_client = client is None

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = make_client()
            self._owns_client = True
        return self._client

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()

    @abstractmethod
    def fetch(self, company: CompanyConfig) -> list[Job]:
        """Return every current posting for the given company."""
        raise NotImplementedError


# ---- registry -------------------------------------------------------------

_REGISTRY: dict[str, Type[Adapter]] = {}


def register(cls: Type[Adapter]) -> Type[Adapter]:
    """Class decorator that adds an adapter to the registry under its `ats` key."""
    if not cls.ats:
        raise ValueError(f"{cls.__name__} must set a non-empty `ats` key")
    _REGISTRY[cls.ats] = cls
    return cls


def get_adapter(ats: str, client: httpx.Client | None = None) -> Adapter:
    """Instantiate the adapter registered for `ats`."""
    try:
        cls = _REGISTRY[ats]
    except KeyError as exc:
        raise KeyError(f"no adapter registered for ATS '{ats}'") from exc
    return cls(client=client)


def registered_ats() -> list[str]:
    return sorted(_REGISTRY)
