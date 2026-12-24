import json
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from jobhunt.adapters.base import BotChallenge
from jobhunt.adapters.shopify import URL, ShopifyAdapter
from jobhunt.classify import classify
from jobhunt.config import load_config
from jobhunt.match import matches
from jobhunt.models import CompanyConfig

PAGE = (Path(__file__).parent / "fixtures" / "shopify" / "careers.html").read_text()
COMPANY = CompanyConfig(name="Shopify", ats="shopify", host="www.shopify.com")


def page(edit=lambda roles: roles, total=None):
    """The fixture with its role list (and printed total) changed."""
    blob = re.search(r'id="rmx-data">(.*?)</script>', PAGE, re.S)[1]
    data = json.loads(blob)
    props = next(iter(data["h"].values()))["props"]
    props["roles"] = edit(props["roles"])
    n = len(props["roles"]) if total is None else total
    return PAGE.replace(blob, json.dumps(data)).replace(">3 roles<", f">{n} roles<")


def fetch(body, status=200):
    respx.get(URL).mock(return_value=httpx.Response(status, text=body))
    return ShopifyAdapter().fetch(COMPANY)


@respx.mock
def test_parses_every_role():
    jobs = fetch(PAGE)
    assert len(jobs) == 3
    dev = next(j for j in jobs if j.title == "Dev Degree 2027")
    assert dev.external_id == "1c145a88-cc82-4728-b725-98184e494be3"
    assert dev.url == f"https://www.shopify.com/careers/dev-degree-2027_{dev.external_id}"
    assert dev.location == "Remote - Americas"
    assert dev.department == "Engineering"
    assert dev.description is None and dev.posted_at is None
    assert jobs[0].description
    assert " | " in jobs[2].location
    assert respx.calls.call_count == 1


@respx.mock
def test_duplicates_are_merged():
    assert len(fetch(page(lambda r: r + r[:1]))) == 3


@respx.mock
def test_missing_optional_fields():
    def strip(roles):
        del roles[0]["description"], roles[0]["discipline"]
        roles[0]["locations"] = []
        return roles

    job = fetch(page(strip))[0]
    assert (job.description, job.department, job.location) == (None, None, None)


@respx.mock
def test_empty_board():
    assert fetch(page(lambda r: [])) == []


@respx.mock
@pytest.mark.parametrize(
    "body",
    [
        "<html>maintenance</html>",
        page(total=124),  # list shorter than the printed total
        PAGE.replace('role="status"', ""),
        PAGE.replace('"roles":', '"openings":'),
        PAGE.replace('"href":"/careers/', '"href":"/elsewhere/'),
        PAGE.replace('"title":', '"name":'),
        PAGE.replace('{"h":', "{"),
    ],
)
def test_changed_layout_raises(body):
    with pytest.raises(ValueError):
        fetch(body)


@respx.mock
def test_http_error_propagates():
    with pytest.raises(httpx.HTTPStatusError):
        fetch("", 404)


@respx.mock
def test_bot_challenge_propagates_after_one_request():
    respx.get(URL).mock(return_value=httpx.Response(403, headers={"cf-mitigated": "challenge"}))
    with pytest.raises(BotChallenge):
        ShopifyAdapter().fetch(COMPANY)
    assert respx.calls.call_count == 1


@respx.mock
def test_locations_not_a_list_raises():
    def edit(roles):
        roles[0]["locations"] = "Remote - Canada"
        return roles

    with pytest.raises(ValueError):
        fetch(page(edit))


@respx.mock
@pytest.mark.parametrize("prefix,location,countries", [
    ("CAN ", "Canada", ["CA"]), ("US ", "United States", ["US"]),
])
def test_title_country_restricts_an_americas_posting(prefix, location, countries):
    def edit(roles):
        roles[0]["title"] = f"{prefix}Software Engineering Internships Summer 2027"
        roles[0]["locations"] = ["Remote - Americas"]
        return roles

    job = fetch(page(edit))[0]
    assert job.location == location
    cfg = load_config()
    tags = classify(job, cfg.criteria, cfg.location_tiers)
    assert tags.eligible and tags.countries == countries
    other = {"CA": "US", "US": "CA"}[countries[0]]
    assert matches(SimpleNamespace(countries=countries, levels=["internship"]), tags)
    assert not matches(SimpleNamespace(countries=[other], levels=["internship"]), tags)


@respx.mock
@pytest.mark.parametrize("title,locations", [
    ("US and CAN Software Intern", ["Remote - Americas"]),
    ("US & CAN Software Intern", ["Remote - Americas"]),
    ("US Software Intern", ["Remote - Canada", "Remote - United States"]),
    ("Software Intern, CAN bus", ["Remote - Americas"]),
])
def test_other_titles_keep_the_listed_location(title, locations):
    def edit(roles):
        roles[0].update(title=title, locations=locations)
        return roles

    assert fetch(page(edit))[0].location == " | ".join(locations)


@respx.mock
@pytest.mark.parametrize("field", ["id", "title"])
def test_empty_id_or_title_raises(field):
    def edit(roles):
        roles[0][field] = ""
        return roles

    with pytest.raises(ValueError, match="malformed"):
        fetch(page(edit))


@respx.mock
def test_two_roles_sharing_an_id_raise():
    def edit(roles):
        roles[1]["id"] = roles[0]["id"]
        return roles

    with pytest.raises(ValueError, match="share"):
        fetch(page(edit))
