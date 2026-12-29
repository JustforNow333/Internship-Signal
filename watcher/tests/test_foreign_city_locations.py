"""Bare foreign city names are places outside the United States.

Boards write "London" or "Jakarta" with no country, and every such row used to
pass a United States preference. Only a location in which every part is a listed
foreign city, or a qualifier that cannot be a US place, is turned away. Anything
unrecognised stays visible.
"""

from __future__ import annotations

import pytest

from watcher.eligibility import LOCATION_US, OUTSIDE_US, assess_us_location

FOREIGN = [
    "London",
    "LDN",
    "Jakarta",
    "Dubai",
    "Sydney",
    "Madrid",
    "Sao Paulo",
    "Queretaro",
    "Taguig",
    "Dublin",
    "Bangalore - Bagmane Tridib",
    "IN-Bangalore (3811)",
    "MY-Batu Kawan [3620] (3622)",
    "CN-Shanghai-02 (3403)",
    "Ho Chi Minh City",
    "CORK 01",
    "Petah-Tikva",
    "Toronto, ON",
    "Toronto, ON, CAN",
    "CA-ON - Toronto - TOR",
    "London; Amsterdam",
    "Paris, Zurich, Warsaw, London",
    "Beijing OR Shanghai",
    "Zurich, CH, 8005",
    "Katowice, Śląskie, PL, 40-202",
    "Mumbai, MH, IN, 400028",
    "Walldorf, Baden-Württemberg, DE, 69190",
    "London, GBR",
    "Penang,MYS",
    "杭州",
    "慕尼黑",
]

NOT_PROVABLY_FOREIGN = [
    "San Jose",
    "Seattle",
    # Sunnyvale, written in Chinese: script alone says nothing about the country.
    "森尼韦尔",
    "London, OH",
    "London, KY",
    "Paris, TX",
    "Milan, MI",
    "Dublin, CA",
    "Toronto, OH",
    "New London",
    "New London, CT",
    "New Berlin, WI",
    "Cambridge",
    "Melbourne",
    "Vancouver",
    # One US option is enough, however it is written.
    "Austin, TX, London",
    "New York, NY, London, Stockholm",
    "London, Cincinnati",
    "London; Cupertino",
    "Bangalore, IN",
    "Wilmington, DE, US, 19801",
    "Boston, MA, 02110",
    "100 Main St, Boston, MA, 02110",
    "Austin, AUS",
    "Boston, MA, LA, NYC",
    "London, 160 Old Street",
    "2 Locations",
    "Remote",
    "Hybrid",
    "",
    # US towns of the same name, written without a comma.
    "Toronto OH",
    "OH - Toronto",
    "Toronto - Ohio",
    "Rotterdam NY",
    "Rotterdam - New York",
    # "Remote" beside a foreign city may be an offer to work from the US.
    "London; Remote",
    "Remote, London",
    "Toronto / Remote",
    "Dublin OR Remote",
]


@pytest.mark.parametrize("location", FOREIGN)
def test_bare_foreign_places_are_outside_the_us(location):
    assert assess_us_location({"location": location}).status == OUTSIDE_US


@pytest.mark.parametrize("location", NOT_PROVABLY_FOREIGN)
def test_anything_that_could_be_in_the_us_stays(location):
    assert assess_us_location({"location": location}).status != OUTSIDE_US


def test_an_explicit_us_statement_still_wins_over_a_foreign_city():
    job = {"location": "London", "description": "This role is based in our United States office."}

    assert assess_us_location(job).status == LOCATION_US


def test_a_structured_city_is_read_with_its_region():
    # "Paris" alone is in France; with its region beside it, it may be in Texas.
    job = {"extra": {"location": {"city": "Paris", "region": "TX"}}}

    assert assess_us_location(job).status != OUTSIDE_US


def test_a_city_in_a_description_sentence_is_not_a_location_field():
    job = {"location": "", "description": "Our office in London partners with this team."}

    assert assess_us_location(job).status != OUTSIDE_US


# Ordinary US address formats, and postings that offer a US office beside a
# foreign one. Each of these was rejected as foreign before the second review.
US_EVIDENCE_BESIDE_A_FOREIGN_NAME = [
    # State and ZIP code are not an office number.
    "Dublin, CA 94568",
    "London, OH 43140",
    "Paris, TX 75460",
    "Toronto, OH 43964",
    "London, Ohio 43140",
    "Toronto, NY 12345",
    "Rotterdam, NY 12306",
    "Dublin, OH 43017-1234",
    "London, 43140-1234",
    # Two places joined by a word or a sign, not by punctuation.
    "Seattle & Toronto",
    "Tokyo and Seattle",
    "New York and Toronto",
    "Toronto AND Austin",
    "Toronto + NYC",
    "London & Remote",
    # A US place set off by a dash or brackets.
    "Toronto - Seattle",
    "Seattle - Toronto",
    "Toronto (New York)",
    "Toronto - SF Bay Area",
    "Tokyo [Washington, DC]",
    "London – Boston",
    # Places the line counts but does not name could be anywhere.
    "Katowice, Śląskie, PL, 40-202 +1 more…",
    "London, GB, SE1 2AF +12 more…",
    "London, +2 more",
    "Toronto, 3 sites",
]

# Board formats that decorate one foreign city. They must stay excluded.
DECORATED_FOREIGN_CITY = [
    "IN-Bangalore (3811)",
    "IN: Lilly Bengaluru",
    "CA-ON - Toronto - TOR",
    "CA-Toronto-York St 24",
    "IL - Petah Tikva",
    "CH - Adliswil",
    "VN - Da Nang",
    "Bangalore - Bagmane Tridib",
    "Hyderabad - Phoenix Equinox Tower 2",
    "Hyderabad - TS - IN",
    "GYEONGGI-DO (Seoul)",
    "Tel Aviv-Yafo Municipality",
    "Federal Territory of Kuala Lumpur",
    "Ho Chi Minh City",
    "Tokyo and Jakarta",
    "Toronto & Vilnius",
    "Zurich, CH, 8005",
    "Toronto, ON M5H 0B3",
    "Warsaw, 00-950",
    "Bangalore, 560001",
    "London & Amsterdam",
]


@pytest.mark.parametrize("location", US_EVIDENCE_BESIDE_A_FOREIGN_NAME)
def test_credible_us_evidence_keeps_a_posting_visible(location):
    assert assess_us_location({"location": location}).status != OUTSIDE_US


@pytest.mark.parametrize("location", DECORATED_FOREIGN_CITY)
def test_a_decorated_foreign_city_stays_outside(location):
    assert assess_us_location({"location": location}).status == OUTSIDE_US
