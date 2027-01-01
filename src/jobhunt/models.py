"""Pydantic data models shared across the scanner and tailor."""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel


class Job(BaseModel):
    """A single posting normalized across every ATS adapter."""

    source: str  # "greenhouse" | "lever" | "ashby" | "workday" | ...
    company: str
    external_id: str
    title: str
    location: str | None = None
    department: str | None = None
    employment_type: str | None = None
    url: str
    description: str | None = None  # plaintext, truncated ~2000 chars
    posted_at: datetime | None = None
    # Human-readable relative posting note for sources that expose no exact
    # timestamp (e.g. Workday's "Posted Today" / "Posted 3 Days Ago").
    posted_note: str | None = None
    terms: list[str] | None = None  # source-provided work terms, e.g. ["Summer 2027"]

    @property
    def uid(self) -> str:
        """Stable identity used for dedupe in the dedupe."""
        return f"{self.source}:{self.company}:{self.external_id}"


class CompanyConfig(BaseModel):
    """A watchlist entry, enriched by the loader and `discover`."""

    name: str
    priority: int = 4  # populated at load from company_priorities
    ats: str | None = None  # populated by discover
    slug: str | None = None  # greenhouse/lever/ashby board token
    greenhouse_extra_slugs: list[str] | None = None  # further boards of the same company (campus, Canada)
    tenant: str | None = None  # workday
    wd: str | None = None  # workday host, e.g. "wd5"
    site: str | None = None  # workday site (or another ATS's site/board id)
    host: str | None = None  # ATS API host for tenant-hosted ATSes (also the politeness unit)
    # workday: None/True = auto-detect an internship facet and fetch with one
    # facet-filtered search; False = force the searchText phrase-search path
    # (escape hatch for boards whose intern facet misses eligible postings).
    workday_facets: bool | None = None
    # workday: per-board overrides for huge boards whose fuzzy searchText matches
    # nearly everything. `workday_search_terms` replaces SEARCH_TERMS on the phrase
    # path; `workday_applied_facets` (e.g. {locationCountry: [US id, CA id]}) is
    # ANDed into every search so only CA/US postings are paged.
    workday_search_terms: list[str] | None = None
    workday_applied_facets: dict[str, list[str]] | None = None
    # workday: further public career sites on the same tenant/wd, fetched and unioned
    # with `site` (e.g. RBC's rbcglobal1 beside RBCEARLYTALENT1).
    workday_extra_sites: list[str] | None = None
    # eightfold: pin the search endpoint ("pcsx" | "legacy") instead of probing pcsx first;
    # for tenants whose pcsx endpoint is known to answer 403.
    eightfold_mode: str | None = None
    # avature: comma-separated "<facet>=<value>" server-side list filters (Synopsys
    # "2784=7189,2784=7192", Hire Type = Intern and Subsidiary Intern), paged in place of the term searches.
    avature_filter: str | None = None
    # Subsidiary whose postings already arrive under this parent company's board.
    # Counted as covered (not unresolved) and never fetched on its own.
    covered_by: str | None = None
    # Date first tracked; the public /companies page lists recent ones as new.
    added: date | None = None
    # simplify (pseudo-company only): canonical names of in-scope companies with no ATS
    # and no covered_by; computed by the config loader, never hand-edited.
    simplify_companies: list[str] | None = None


class LLMTiebreakConfig(BaseModel):
    """`criteria.llm_tiebreak`: one Claude review call per rule-eligible (or ambiguous) posting.

    Inert without ANTHROPIC_API_KEY. When a cap is reached the rules verdict is used.
    """

    enabled: bool = True
    model: str = "claude-haiku-5-5"
    max_calls_per_scan: int = 100
    # of those, at most this many for generic-tech-only titles ("IT Co-op"), so they can
    # never starve the review of titles with a real software term
    max_generic_calls_per_scan: int = 30
    daily_usd_cap: float = 0.25


class Criteria(BaseModel):
    """Title/location filtering rules from config.yaml."""

    internship_terms: list[str]  # title must contain >=1
    role_terms: list[str]  # title must contain >=1
    exclude_terms: list[str] = []  # title must contain none
    # Phrases removed from the title before exclude_terms is checked, so e.g.
    # "product manager" doesn't trip the "manager" exclude ("Product Manager
    # Intern" passes; "Senior Product Manager" still fails on "senior").
    exclude_exempt_terms: list[str] = []
    # Companies (exact watchlist names, case-insensitive) where an ambiguous role
    # term (classify.AMBIGUOUS_ROLE_TERMS) needs a software anchor in the title.
    hardware_heavy_companies: list[str] = []
    location_match_required: bool = True
    # Only notify on postings whose own timestamp is within this many minutes.
    # None/0 disables the timestamp filter (rely on the dedupe alone).
    # Undated postings are always included — the dedupe guarantees "new since last
    # scan". Greenhouse dates are edit times.
    freshness_minutes: float | None = None
    # LLM tie-breaker for ambiguous-only role titles (see llm_tiebreak.py).
    llm_tiebreak: LLMTiebreakConfig = LLMTiebreakConfig()


class AppConfig(BaseModel):
    """Fully-resolved application configuration."""

    criteria: Criteria
    location_tiers: dict[str, list[str]]  # ordered; index = priority
    company_priorities: dict[int, list[str]]
    companies: list[CompanyConfig]
    # built by the loader: name -> tier (default 4)
    company_priority: dict[str, int] = {}
    # spend/rate safeguards; overridable via a `budget:` block in config.yaml
    budget: "BudgetConfig | None" = None
    # request pacing / politeness; overridable via a `politeness:` block
    politeness: "PolitenessConfig | None" = None
    # nightly quiet window; overridable via a `schedule:` block
    schedule: "ScheduleConfig | None" = None


class ScheduleConfig(BaseModel):
    """A nightly quiet window during which scheduled scans self-skip.

    Times are in `quiet_tz` (an IANA name, so DST is handled), letting you think
    in one timezone regardless of the machine's local time. Wraps past midnight.
    """

    enabled: bool = True
    quiet_start: str = "21:00"  # HH:MM in quiet_tz
    quiet_end: str = "02:00"
    quiet_tz: str = "America/New_York"
    max_run_seconds: int = 1200  # hard watchdog: force-exit a scan that runs longer (catches sleep-stalled network hangs that block the next scheduled run)


class PolitenessConfig(BaseModel):
    """Request pacing so scans spread load and look less machine-like.

    These reduce load spikes on shared hosts (and any throttling risk). They do
    not disguise the tool — the User-Agent stays honest and descriptive.
    """

    enabled: bool = True
    # random sleep between each company fetch (seconds)
    company_delay_min: float = 0.8
    company_delay_max: float = 3.0
    # random sleep at the start of each scheduled scan (seconds); de-syncs runs
    startup_jitter_seconds: float = 60.0
    # shuffle companies within each priority tier each run (tiers still ordered)
    shuffle_within_tier: bool = True
    # concurrent fetch: total worker threads, and the cap on requests in flight per API host
    # (the company_delay_* pause above is applied PER HOST between requests to that host)
    max_workers: int = 6
    per_host_concurrency: int = 2
    # stop starting new companies after this many seconds; the rest are deferred to the next scan
    scan_deadline_seconds: float = 1500.0
    # the same, for a scan started with --ats (its own cron timeout is longer)
    ats_scan_deadline_seconds: float = 2400.0
    # consecutive 429/403 answers from one host that trip its breaker (rest of its companies deferred)
    breaker_threshold: int = 3
    # when this many of the last `challenge_window` finished companies of one ATS ended in a
    # Cloudflare bot challenge, the rest of that ATS is deferred and the next scan polls only half of it
    challenge_window: int = 10
    challenge_stop_after: int = 8
    # ATSes fetched by their own `jobhunt scan --ats NAME` process, not by a plain scan
    separate_ats: list[str] = []


# Imported here (not at top) to avoid a cycle: budget.py has no model deps.
from .budget import BudgetConfig  # noqa: E402

AppConfig.model_rebuild()
