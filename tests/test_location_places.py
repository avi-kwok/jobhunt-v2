"""City-only and vague location text, and places named in the title."""

from __future__ import annotations

from pathlib import Path

import pytest

from jobhunt.classify import classify
from jobhunt.config import load_config
from jobhunt.models import Job

CFG = load_config(Path("config.yaml"), resolved_path=Path("/nonexistent.yaml"))


def cls(location, title="Software Engineer Intern"):
    j = Job(source="x", company="X", external_id="1", title=title, url="u", location=location)
    return classify(j, CFG.criteria, CFG.location_tiers)


@pytest.mark.parametrize("location,countries", [
    ("SF", ["US"]), ("SF Office", ["US"]), ("SF Bay Area", ["US"]), ("Burnaby", ["CA"]), ("Markham", ["CA"]),
    ("Kanata", ["CA"]), ("Plano", ["US"]), ("Herndon", ["US"]), ("Lehi", ["US"]), ("Huntsville", ["US"]),
    ("Morrisville", ["US"]), ("Livonia", ["US"]), ("Costa Mesa", ["US"]), ("State College", ["US"]),
    ("Hybrid - Plano", ["US"]), ("Burnaby (Hybrid)", ["CA"]), ("Plano, Herndon", ["US"]), ("Markham / Lehi", ["CA", "US"]),
])
def test_bare_city(location, countries):
    c = cls(location)
    assert c.eligible and c.countries == countries and not c.location_opaque


@pytest.mark.parametrize("location", [
    "In-Office", "In Office", "Hybrid", "On-site", "Onsite", "Multiple Cities", "Headquarters", "HQ",
])
def test_text_naming_no_place_is_opaque(location):
    c = cls(location)
    assert c.eligible and c.location_opaque


@pytest.mark.parametrize("location", ["In-Office", "Hybrid", None, "3 Locations"])
@pytest.mark.parametrize("title,countries", [
    ("Software Engineer Intern (2027) - Austin, TX", ["US"]),
    ("Software Engineer Intern - Toronto, ON", ["CA"]),
    ("Software Engineer Intern (London, ON)", ["CA"]),
    ("Software Engineer Intern | Plano", ["US"]),
    ("Software Engineer Intern - London, Ontario", ["CA"]),
    ("Software Engineer Intern - Dublin, Ohio", ["US"]),
    ("Software Engineer Intern - Canada", ["CA"]),
])
def test_place_in_title(location, title, countries):
    c = cls(location, title)
    assert c.eligible and c.countries == countries and not c.location_opaque


@pytest.mark.parametrize("location", ["In-Office", "Hybrid", None])
@pytest.mark.parametrize("title", [
    "Software Engineer Intern (2027) - London, UK", "Software Engineer Intern - Berlin",
    "Software Engineer Intern (London)", "Software Engineer Intern - Bengaluru, India",
    "Software Engineer Intern - EMEA", "Software Engineer Intern - Dublin",
])
def test_foreign_place_in_title(location, title):
    c = cls(location, title)
    assert c.reject_reason == "outside CA/US" and not c.location_opaque


@pytest.mark.parametrize("title", [
    "Software Engineer Intern - Summer 2027", "Software Engineer Intern (BS, MS)",
    "Software Engineer Intern - Data, ML", "Software Engineer Intern, Japan Market",
])
def test_title_without_a_place_stays_opaque(title):
    c = cls("Hybrid", title)
    assert c.eligible and c.location_opaque and c.countries == []


def test_title_is_ignored_when_the_location_names_a_place():
    assert not cls("Berlin, Germany", "Software Engineer Intern - Austin, TX").eligible


@pytest.mark.parametrize("location", [
    "Cambridge", "Burlington", "Princeton", "Mason", "Middleton", "Dublin", "London",
    "Berlin", "Munich", "Paris", "Tokyo", "Bangalore", "Bengaluru", "Hyderabad", "Pune", "Gurgaon", "Noida",
    "Chennai", "Mumbai", "Shanghai", "Beijing", "Shenzhen", "Taipei", "Seoul", "Singapore", "Sydney",
    "Melbourne", "Auckland", "Tel Aviv", "Haifa", "Herzliya", "Warsaw", "Krakow", "Wroclaw", "Prague", "Brno",
    "Budapest", "Bucharest", "Cluj", "Sofia", "Belgrade", "Zagreb", "Kyiv", "Tallinn", "Riga", "Vilnius",
    "Stockholm", "Oslo", "Copenhagen", "Helsinki", "Amsterdam", "Rotterdam", "Brussels", "Zurich", "Geneva",
    "Vienna", "Madrid", "Barcelona", "Lisbon", "Porto", "Milan", "Rome", "Athens", "Istanbul", "Dubai",
    "Riyadh", "Cairo", "Lagos", "Nairobi", "Cape Town", "Sao Paulo", "Buenos Aires", "Santiago", "Bogota",
    "Lima", "Mexico City", "Guadalajara", "Monterrey", "Manila", "Jakarta", "Bangkok", "Hanoi",
    "Plano, France", "Markham, Germany", "Burnaby, United Kingdom", "Plano (France)", "Plano, Atlantis",
    "Cambridge Office", "London HQ", "Hybrid - Dublin", "Huntsville, Bermuda",
    "London, United Kingdom", "Berlin, DE", "Toulouse, FR", "Remote - India", "Remote - EMEA",
])
def test_foreign_or_ambiguous_is_still_rejected(location):
    assert cls(location).reject_reason == "outside CA/US"


@pytest.mark.parametrize("location", ["Berlin, Germany | Hybrid", "Hybrid, London, UK", "In-Office - Bengaluru, India"])
def test_vague_word_beside_a_foreign_place_is_rejected(location):
    assert not cls(location).eligible


# ---- Amazon: "<country code>, [region,] City" --------------------------------


def amazon(location, source="amazon"):
    j = Job(source=source, company="Amazon", external_id="1", title="Software Engineer Intern", url="u",
            location=location)
    return classify(j, CFG.criteria, CFG.location_tiers)


@pytest.mark.parametrize("location", [
    "IL, Haifa", "IL, Tel Aviv", "IL, Virtual", "IN, KA, Bengaluru", "IN, TN, Chennai", "IN, Virtual",
    "DE, BE, Berlin", "CO, Bogota", "AR, Buenos Aires", "BR, SC, Florianopolis", "MA, Casablanca",
    "PA, Panama City", "SC, Victoria", "LA, Vientiane", "MT, Valletta", "GA, Libreville", "ID, Jakarta",
    "SK, Bratislava", "IT, CA, Cagliari",
])
def test_amazon_leading_code_is_a_country(location):
    c = amazon(location)
    assert not c.eligible and c.countries == [] and c.reject_reason == "outside CA/US"


@pytest.mark.parametrize("location,countries", [
    ("US, WA, Seattle", ["US"]), ("US, IL, Chicago", ["US"]), ("US, IN, Indianapolis", ["US"]),
    ("US, Virtual", ["US"]), ("CA, ON, Toronto", ["CA"]), ("CA, BC, Vancouver", ["CA"]),
    ("Seattle, Washington, USA", ["US"]),
])
def test_amazon_us_and_canada_stay(location, countries):
    c = amazon(location)
    assert c.eligible and c.countries == countries


@pytest.mark.parametrize("location", ["Chicago, IL", "IL, Chicago", "CO, Denver"])
def test_other_sources_keep_state_codes(location):
    c = amazon(location, source="greenhouse")
    assert c.eligible and c.countries == ["US"]
