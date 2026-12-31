"""A United States place listed beside a foreign one keeps a posting visible.

Every string here was stored from a real board. Each place is judged on its own:
a foreign country elsewhere in the line says nothing about the US place beside it.
"""

from __future__ import annotations

import pytest

from watcher.eligibility import LOCATION_US, OUTSIDE_US, assess_us_location

LISTS_A_US_PLACE = [
    "Taiwan, Hsinchu; Santa Clara, CA",
    "Taiwan, Hsinchu; Austin, Texas",
    "Taiwan, Hsinchu; Boston, MA",
    "Taiwan, Hsinchu; San Francisco, CA 94105",
    "Santa Clara, CA; Taiwan, Hsinchu",
    "Canada, Santa Clara, CA",
    "Bellevue, Washington; Chicago, Illinois; New York, New York; Toronto, Ontario, Canada; Washington, DC",
    "Seattle, Canada, New York, California",
    "Berlin, Germany, London, New York, Washington, DC, Ottawa, Toronto",
    "Chicago, Illinois; New York, New York; Toronto, Ontario, Canada; Washington, DC",
    "Mexico City, Mexico; New York, New York; Phoenix, Arizona; Tampa, Florida; Toronto, Canada",
    "Remote - Canada; Remote - DC; Remote - NYC; Remote - SF Bay Area",
    "Bellevue, Washington; Chicago, Illinois; Toronto, Ontario, Canada",
    "Olathe, Kansas; Cochrane, Canada; Cochrane",
    "SF, Bellevue, WA, Mountain View, CA, Vancouver, BC, Canada",
    "Bangalore, Dubai, Geneva, Hong Kong, Houston, London, Madrid, Montreal, New York, Paris, Singapore, Zug, Boston",
    "Houston, London, Madrid, Montreal, New York, Paris, Singapore, Zug, Bangalore, Dubai, Geneva, Hong Kong, Boston",
    "Bellevue, Washington; Mountain View, California; San Francisco, California; Vancouver, Canada",
    "Sunnyvale, CA, Norway, Toronto, CAN, Finland",
    "Toronto, Europe, London, New York",
    "San Francisco, California; Toronto, Ontario, Canada",
    "Chicago, Illinois; New York, New York; San Francisco, California; Toronto, Ontario, Canada; Washington, DC",
    "Palo Alto, California; Vancouver, Canada; 1038 - 1050 Homer Street (Vancouver British Columbia)",
    "London, UK; Remote-Friendly (Travel-Required) | San Francisco, CA | Seattle, WA | New York City, NY",
    "London, Paris, New York, Singapore, Hong Kong",
    "New York, NY, Kraków, Poland",
    "Mexico City, Mexico; New York, New York; Toronto, Canada",
    "London, UK; San Francisco, CA",
    "Bellevue, Washington; Chicago, Illinois; New York, New York; San Francisco, California; "
    "Seattle, Washington; Toronto, Ontario, Canada; Washington, DC",
]

# Foreign places whose region code, or city, is also an American one.
STAYS_OUTSIDE = [
    "San Jose, Costa Rica",
    "Costa Rica, San Jose",
    "CRI - San Jose - San Jose (City Place)",
    "Madrid, MD, Spain",
    "Barcelona, CT, Spain",
    "Italy, MI, Segrate",
    "Nieuwegein, UT, Netherlands",
    "Milano, MI, IT, 20144",
    "Perth, WA, AU, 6000",
    "United Kingdom, Edinburgh, SC, Freer",
    "London, ON, CA, N6A 5S7",
    "Toronto, CA; Canada",
    "Markham, CA; Canada",
    "Montreal, CA; Canada",
    "Bedford, CA; Canada",
    "Casablanca, MA; Morocco",
    "Bogota, CO; Colombia",
    "BUENOS AIRES, AR; Argentina",
    "Be'Er Sheva, IL; Israel",
    "Bangalore, IN; India",
    "IN-Bangalore (3811)",
    "Chennai, TN, IN, 600113",
    "Bengaluru, KA, India; Chennai, TN, India; DLF Downtown 3",
    "Hyderabad - TS - IN",
    "Ehningen, DE; Germany",
    "CA-ON - Toronto - TOR",
    "CA-AB-Calgary-1011 9th Avenue; Calgary, Canada",
    "Australia - Remote, VC; AUS VC Remote; Australia - Remote, WA",
    "Jakarta, ID; Indonesia",
    "Santa Clara, Cuba",
    "Taiwan, Hsinchu; Taiwan, Taipei",
]


@pytest.mark.parametrize("location", LISTS_A_US_PLACE)
def test_a_listed_us_place_keeps_a_mixed_posting(location):
    assert assess_us_location({"location": location}).status == LOCATION_US


@pytest.mark.parametrize("location", STAYS_OUTSIDE)
def test_a_foreign_place_that_looks_american_stays_outside(location):
    assert assess_us_location({"location": location}).status == OUTSIDE_US


@pytest.mark.parametrize("location", ["Malta, NY", "Malta, NY 12020", "Malta, New York"])
def test_malta_beside_its_state_is_the_town(location):
    assert assess_us_location({"location": location}).status == LOCATION_US


@pytest.mark.parametrize("location", ["Malta", "Valletta, Malta", "Malta, MT", "Sliema, Malta; Gzira, Malta"])
def test_malta_the_country_stays_outside(location):
    assert assess_us_location({"location": location}).status == OUTSIDE_US


def test_a_description_that_names_the_town_is_not_evidence_of_the_country():
    job = {"location": "Essex Junction", "description": "This role is based at our Malta, NY campus."}

    assert assess_us_location(job).status != OUTSIDE_US


def test_nor_is_it_evidence_that_a_foreign_posting_is_american():
    job = {
        "location": "Bangalore, IN; India",
        "description": "The company is headquartered in Malta, New York.",
    }

    assert assess_us_location(job).status == OUTSIDE_US


def test_a_structured_foreign_country_is_not_overridden_by_a_city_name():
    assert assess_us_location({"location": "Portland", "country": "GB"}).status == OUTSIDE_US


@pytest.mark.parametrize("location", ["London", "Toronto, Canada", "Bengaluru, India", "Remote - Europe"])
def test_a_foreign_location_with_a_quiet_description_is_unchanged(location):
    job = {"location": location, "description": "Our office partners with teams in London."}

    assert assess_us_location(job).status == OUTSIDE_US


# Found by review: a US-looking token separated from its country, and foreign
# towns that share the name of San Francisco or New York.
LOOKS_AMERICAN_UNTIL_READ_WHOLE = [
    "Washington, Tyne and Wear, United Kingdom",
    "Nieuwegein, UT; Netherlands",
    "Segrate, MI 20090; Italy",
    "Bhubaneswar, OR; India",
    "San Jose; Costa Rica",
    "Costa Rica | San Jose",
    "San Francisco, Heredia, Costa Rica",
    "San Francisco, Panama City, Panama",
    "San Francisco, Cordoba, Argentina",
    "New York, Lincolnshire, United Kingdom",
]


@pytest.mark.parametrize("location", LOOKS_AMERICAN_UNTIL_READ_WHOLE)
def test_a_name_read_apart_from_its_country_proves_nothing(location):
    assert assess_us_location({"location": location}).status == OUTSIDE_US


@pytest.mark.parametrize(
    "location",
    ["New York; Canada", "Austin, TX; Canada", "Taiwan, Hsinchu; Frisco, TX", "Tokyo and Seattle; London"],
)
def test_a_us_place_beside_a_bare_country_still_counts(location):
    assert assess_us_location({"location": location}).status != OUTSIDE_US


@pytest.mark.parametrize("location", ["Malta - NY", "Malta NY", "Malta (NY)"])
def test_the_town_is_read_however_its_state_is_set_off(location):
    assert assess_us_location({"location": location}).status == LOCATION_US


@pytest.mark.parametrize(
    "location",
    [
        "New York, NY and Toronto, Canada",
        "Toronto, Canada and San Francisco, CA",
        "London, UK and New York, NY",
        "Toronto, ON, Canada & Seattle, WA",
    ],
)
def test_two_addresses_joined_by_a_word_are_two_places(location):
    assert assess_us_location({"location": location}).status == LOCATION_US


@pytest.mark.parametrize(
    "location",
    [
        "Nieuwegein, UT; Utrecht, UT; Netherlands",
        "Bhubaneswar, OR; Pune, MH; India",
        "Segrate, MI; Rome, RM; Italy",
    ],
)
def test_a_bare_country_anywhere_in_the_list_leaves_a_bare_code_unproven(location):
    assert assess_us_location({"location": location}).status == OUTSIDE_US
