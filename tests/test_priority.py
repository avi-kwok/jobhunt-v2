"""Priority-dict inversion."""

from pathlib import Path

import yaml

from jobhunt.config import invert_priorities, load_config


def test_invert_priorities_basic():
    grouped = {1: ["Google", "Stripe"], 2: ["Brex"], 3: ["RBC"]}
    mapping = invert_priorities(grouped)
    assert mapping == {"Google": 1, "Stripe": 1, "Brex": 2, "RBC": 3}


def test_invert_priorities_lowest_tier_wins_on_duplicate():
    grouped = {2: ["Stripe"], 1: ["Stripe"]}
    mapping = invert_priorities(grouped)
    assert mapping["Stripe"] == 1


def test_added_company_entries():
    cfg = load_config()
    by_name = {c.name: c for c in cfg.companies}
    assert by_name["Perseus Group"].workday_extra_sites == ["Perseus-careers1"]
    raw = yaml.safe_load((Path(__file__).parents[1] / "companies.resolved.yaml").read_text())
    entries = raw["companies"] if isinstance(raw, dict) else raw
    assert next(e for e in entries if e["name"] == "Shopify")["priority"] == 1
