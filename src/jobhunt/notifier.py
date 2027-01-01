"""Discord webhook sink: alert embeds, status embeds, redacted HTTP errors."""

from __future__ import annotations

import re
from datetime import timezone
from urllib.parse import urlsplit

import httpx

from .matcher import is_date_only
from .models import Job
from .security import redact

# Embed color by posting country: red = Canada, blue = USA.
COLOR_CA, COLOR_US = 0xE74C3C, 0x3498DB
COLOR_BOTH, COLOR_UNKNOWN = 0x9B59B6, 0x95A5A6  # CA+US multi-location / remote or opaque
MAX_EMBEDS_PER_MESSAGE = 10
# Discord caps a message at 6000 embed chars; 10 embeds -> keep each under ~600.
# Budget: title 180 ("<company> — <position>") + location 100 + posted 60
# + type 100 + job id 40 + names ~26 (~506 worst case).
TITLE_MAX, COMPANY_MAX, LOCATION_MAX, POSTED_MAX, TYPE_MAX = 180, 60, 100, 60, 100
JOB_ID_MAX = 40
TITLE_SEP = " — "
MIN_POSITION = 40  # the position is never clipped below this (COMPANY_MAX keeps it true)
_MD_SPECIAL = re.compile(r"([\\*_~`|>\[\]()#<])")


def _clip(text: str, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _md_escape(text: str) -> str:
    """Backslash-escape Discord markdown so board text can't render links/formatting."""
    return _MD_SPECIAL.sub(r"\\\1", str(text))


def _safe_url(url: str | None) -> str | None:
    """Only absolute https URLs with a host (Discord 400s on the rest); else None."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return None
    u = url.strip()
    if parts.scheme != "https" or not parts.hostname or len(u) > 2000:
        return None
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in u):
        return None
    return u


class DiscordHTTPError(RuntimeError):
    """A Discord webhook call failed with an HTTP status (message is redacted)."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def _posted_display(job: Job) -> str:
    """When the posting was put up, for the embed.

    Prefers an exact timestamp (rendered as Discord dynamic markdown that shows
    the reader's local date/time plus a live "x days ago"); falls back to the
    relative note some sources give (Workday), else "unknown".

    Date-only sources (midnight UTC, see matcher.is_date_only) show the plain
    calendar date: rendering midnight UTC in the reader's zone would invent an
    hour (e.g. "Nov 17, 5:00 PM" in Pacific for a Nov 18 posting).
    """
    if job.posted_at is not None:
        posted = job.posted_at
        if posted.tzinfo is None:  # naive timestamps are treated as UTC
            posted = posted.replace(tzinfo=timezone.utc)
        if is_date_only(posted):
            day = posted.astimezone(timezone.utc)
            return f"{day:%b} {day.day}, {day.year}"
        epoch = int(posted.timestamp())
        via = " via SimplifyJobs" if job.source == "simplify" else ""
        return f"<t:{epoch}:f> (<t:{epoch}:R>){via}"
    if job.posted_note:
        return job.posted_note
    return "unknown"


def country_color(countries: list[str]) -> int:
    """Red for Canada, blue for USA, purple for both, grey when neither is known."""
    found = {c.upper() for c in countries}
    ca, us = "CA" in found, "US" in found
    if ca and us:
        return COLOR_BOTH
    return COLOR_CA if ca else COLOR_US if us else COLOR_UNKNOWN


def alert_embed(
    job: Job, countries: list[str], level: str | None, categories: list[str]
) -> dict:
    """v2 alert embed: no score / LLM reason, just the deterministic tags."""
    # "llm" is an internal marker (llm_tiebreak.LLM_TAG), not shown to subscribers.
    why = " · ".join([x for x in [level, *categories] if x and x != "llm"]) or "-"
    company = _clip(_md_escape(job.company), COMPANY_MAX)
    room = max(TITLE_MAX - len(company) - len(TITLE_SEP), MIN_POSITION)
    embed = {
        "title": f"{company}{TITLE_SEP}{_clip(_md_escape(job.title), room)}",
        "color": country_color(countries),
        "fields": [
            {
                "name": "Location",
                "value": _clip(_md_escape(job.location or "unspecified"), LOCATION_MAX),
                "inline": True,
            },
            {"name": "Posted", "value": _clip(_posted_display(job), POSTED_MAX), "inline": True},
            {"name": "Type", "value": _clip(why, TYPE_MAX), "inline": False},
        ],
    }
    # Same-title openings (one per team/site) look like repeats; the ID shows they differ.
    # Path-like ids (Workday postings without a req id) are noise, so they are left out.
    if job.external_id and "/" not in job.external_id:
        embed["fields"].insert(2, {"name": "Job ID", "value": _clip(_md_escape(job.external_id), JOB_ID_MAX),
                                   "inline": True})
    url = _safe_url(job.url)
    if url:
        embed["url"] = url
    if job.posted_at is not None:
        posted = job.posted_at
        if posted.tzinfo is None:
            posted = posted.replace(tzinfo=timezone.utc)
        if not is_date_only(posted):  # no footer time we don't actually know
            embed["timestamp"] = posted.isoformat()
    return embed


class DiscordNotifier:
    """Posts matches as rich embeds to a Discord webhook, best-sorted and batched.

    `webhook_url` is always passed explicitly (built from a parsed webhook); there is
    deliberately no environment fallback, so alerts can never reach the wrong channel.
    """

    def __init__(self, webhook_url: str | None = None, client: httpx.Client | None = None):
        self.webhook_url = webhook_url
        self._client = client

    def _post(self, embeds: list[dict]) -> None:
        if not self.webhook_url:
            raise RuntimeError("webhook URL is not set")  # no secret to leak
        client = self._client or httpx.Client(timeout=20.0)
        try:
            resp = client.post(self.webhook_url, json={"embeds": embeds, "allowed_mentions": {"parse": []}})
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                # httpx puts the full request URL in the message, and the
                # webhook URL is itself a credential. Re-raise redacted so the
                # secret can never reach stdout / logs / a crash report.
                raise DiscordHTTPError(redact(str(exc)), resp.status_code) from None
        except httpx.RequestError as exc:
            raise RuntimeError(redact(str(exc))) from None
        finally:
            if self._client is None:
                client.close()

    def send_embeds(self, embeds: list[dict]) -> None:
        """Post pre-built embeds, at most MAX_EMBEDS_PER_MESSAGE per HTTP call."""
        for i in range(0, len(embeds), MAX_EMBEDS_PER_MESSAGE):
            self._post(embeds[i : i + MAX_EMBEDS_PER_MESSAGE])

    def send_status(
        self, title: str, fields: list[tuple[str, str]], color: int
    ) -> None:
        """Post one informational status embed (title + name/value fields).

        No-ops if there are no fields. Raises via `_post` (same as `send_embeds`) when
        the webhook URL is unset, so callers get consistent behaviour.
        """
        if not fields:
            return
        embed = {
            "title": title,
            "color": color,
            "fields": [
                # Short values render nicely inline; long ones get their own row.
                {"name": name, "value": value or "-", "inline": len(str(value)) <= 24}
                for name, value in fields
            ],
        }
        self._post([embed])
