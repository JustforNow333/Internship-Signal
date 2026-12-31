"""A listing that only counts its places, at an address that leads abroad."""

import pytest

from watcher.eligibility import primary_location_abroad

ADDRESS = "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/{}/Software-Engineer-Intern_JR1"


@pytest.mark.parametrize(
    "place",
    [
        "Taiwan-Hsinchu",
        "China-Shanghai",
        "PRC-Shanghai",
        "Germany-Munich",
        "India-Bengaluru",
        "Kanata-Ontario-Canada",
        "Switzerland-Zurich",
        "UK-Remote",
        "Shanghai",
        "Toronto-ON",
        # A city of several words reads as one only with its hyphens as spaces.
        "Tel-Aviv",
        "Sao-Paulo",
        "Kuala-Lumpur",
        "Ho-Chi-Minh-City",
        "IL---Tel-Aviv",
        "MY---Kuala-Lumpur",
        "IN-Bangalore",
    ],
)
def test_a_first_place_abroad_is_recognized(place):
    assert primary_location_abroad("2 Locations", ADDRESS.format(place))


def test_the_place_is_returned_as_words():
    address = ADDRESS.format("Kanata---Ontario%2C-Canada")

    assert primary_location_abroad("2 Locations", address) == "Kanata Ontario, Canada"


@pytest.mark.parametrize(
    "place",
    [
        "US-CA-Santa-Clara",
        "USA---OH---London",
        "Santa-Clara-CA",
        "McLean-VA",
        "San-Jose",
        "Remote---California",
        # The seven protected addresses, as an address writes them.
        "Dublin-CA-94568",
        "London-OH-43140",
        "Paris-TX-75460",
        "Toronto-OH-43964",
        "Seattle--Toronto",
        "Tokyo-and-Seattle",
        "New-York-and-Toronto",
        # US towns named like countries.
        "Poland-OH",
        "Norway-ME",
        "India-Hook-SC",
        "Peru-IL",
        "Mexico-MO",
        # India or Indiana: not certain enough to hold an email.
        "Bangalore-IN",
        # A foreign city's name inside a longer one, or beside another place.
        "Little-Tokyo",
        "Rotterdam-Junction",
        "Seattle-Toronto",
        "Austin-Toronto",
        "SF-Bangalore",
    ],
)
def test_a_first_place_that_could_be_in_the_us_is_not(place):
    assert not primary_location_abroad("2 Locations", ADDRESS.format(place))


@pytest.mark.parametrize(
    "location",
    ["Taiwan, Hsinchu; US, CA, Santa Clara", "Shanghai", "Remote", "", None],
)
def test_only_a_bare_count_of_places_is_judged_by_the_address(location):
    assert not primary_location_abroad(location, ADDRESS.format("China-Shanghai"))


@pytest.mark.parametrize(
    ("url", "abroad"),
    [
        ("https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/China-Shanghai/Intern_R1", True),
        ("https://wd5.myworkdaysite.com/recruiting/acme/Careers/job/China-Shanghai/Intern_R1", True),
        # No place in the address: the one segment is the title.
        ("https://acme.wd1.myworkdayjobs.com/Careers/job/China-Markets-Intern_R1", False),
        ("https://boards.greenhouse.io/acme/job/China-Shanghai/1", False),
        ("https://acme.wd1.myworkdayjobs.com.example.com/Careers/job/China-Shanghai/R1", False),
        ("", False),
        (None, False),
    ],
)
def test_the_address_must_be_a_workday_posting_that_names_a_place(url, abroad):
    assert bool(primary_location_abroad("3 Locations", url)) is abroad
