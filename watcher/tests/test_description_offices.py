"""A location field that names a US place is not overruled by another office
mentioned in the description.

A sentence saying that the role itself is based abroad still does overrule it.
"""

from __future__ import annotations

import pytest

from watcher.eligibility import OUTSIDE_US, assess_us_location

# The description mentions another country; the location field names a US place.
OTHER_OFFICES = [
    ("Chicago, IL", "We also operate from additional offices in Sydney, Shanghai, Singapore, and London."),
    ("Seattle", "We have offices around the world, with additional offices in London, Dublin and Tokyo."),
    ("New York City", "The company is based in New York, with global offices in Canada and Scotland."),
    ("San Jose", "You will work in a global team based in London, San Jose, and Singapore."),
    ("CA - Irvine", "For candidates based in China, please refer to this privacy notice."),
    ("San Francisco, California", "Below is the salary range for candidates located in Canada."),
    ("Menlo Park, CA; New York, NY", "Recent work in this role included Canada and Europe launches."),
    ("Greenwich, CT", "The firm has headquarters in Greenwich and offices in London and Hong Kong."),
    ("Boston", "You set the technical bar across our team in the US and India."),
    ("New York, NY", "This role is based in London or New York."),
    ("San Francisco, CA", "This role is based at any US hub and includes site visits in the UK."),
    ("Seattle", "This role is based in London or Seattle."),
    ("Austin, TX", "This position is based in Austin, Texas, and supports customers in Canada."),
    ("Sunnyvale, CA, Toronto, CAN", "This team works across our offices in Canada."),
]


@pytest.mark.parametrize(("location", "sentence"), OTHER_OFFICES)
def test_another_office_in_the_description_does_not_hide_a_us_location(location, sentence):
    assert assess_us_location({"location": location, "description": sentence}).status != OUTSIDE_US


def test_a_role_the_description_places_abroad_stays_outside():
    sentence = "This position is based in Taiwan and requires at least 50% travel within Taiwan."
    job = {"location": "Sunnyvale, CA", "description": sentence}

    assert assess_us_location(job).status == OUTSIDE_US


def test_a_role_that_requires_the_right_to_work_abroad_stays_outside():
    sentence = (
        "You must be permitted to work in Ireland, including under EU work authorization, "
        "without the need for employer sponsorship."
    )
    job = {"location": "Reno, NV; San Ramon, CA", "description": sentence}

    assert assess_us_location(job).status == OUTSIDE_US


def test_a_us_work_requirement_is_no_reason_to_hide_it():
    job = {
        "location": "Chicago, IL",
        "description": "You must be authorized to work in the United States. We also have a London office.",
    }

    assert assess_us_location(job).status != OUTSIDE_US


# Found by review: the pronoun "us" and a city shared with a foreign country
# are not evidence that the role is in the United States.
@pytest.mark.parametrize(
    ("location", "sentence"),
    [
        ("Sunnyvale, CA", "You must be eligible to work in Canada to join us."),
        ("Seattle", "You must be authorized to work in Canada without sponsorship from us."),
        ("San Jose", "This position is located in our San Jose, Costa Rica office."),
        ("Durham", "This role is based in Durham, United Kingdom."),
        ("San Jose", "This role is based in Costa Rica, San Jose."),
        ("San Jose", "This role is based in San Jose, Heredia, Costa Rica."),
        ("Sunnyvale, CA", "This role is based in Ireland and is not open to US applicants."),
    ],
)
def test_a_pronoun_or_a_namesake_does_not_bring_a_role_home(location, sentence):
    job = {"location": location, "description": sentence}

    assert assess_us_location(job).status == OUTSIDE_US
