"""Incomplete or contradictory later sightings never cost a row its identity.

Real pipeline on PostgreSQL: source rows, dedupe, ID assignment, importer,
match state, new-opening alerts, catch-up digests and the notification guard.
"""

from __future__ import annotations

import pytest
from app.hosted.catch_up import resolve_user_catch_ups
from app.hosted.job_mapper import fits_source_metadata, safe_source_metadata
from app.hosted.models import (
    HostedCatchUpRequest,
    HostedJob,
    HostedNotificationItem,
    UserJobMatch,
    UserPreference,
)
from sqlalchemy import select, update
from watcher.health.state import direct_health_key

from tests import test_hosted_notification_guard as guard
from tests.test_hosted_identity_shadow import attempt
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    clean_database,
    clock,
    database,
    notification_postgres_url,
)
from tests.test_posting_identity_foundation import (  # noqa: F401 - pytest fixture
    CITY,
    add_user,
    alerted_jobs,
    applied_jobs,
    apply_to,
    catalog,
    collect,
    direct,
    listed,
    stored,
)

WORKDAY = "https://stripe.wd5.myworkdayjobs.com/Stripe/job/{}/Software-Engineer-Intern_{}"
SPRINGFIELD_IL = WORKDAY.format("Springfield-IL", "R1111")
SHADOW = pytest.mark.parametrize("shadow", (True, False), ids=("shadow-on", "shadow-off"))
# (adapter, the first ID, another ID, the one page both are shown on)
PAGES = [
    pytest.param(
        "workday", "R1111", "R2222", WORKDAY.format("New-York-NY", "R1111"), id="workday"
    ),
    pytest.param(
        "greenhouse",
        "7001",
        "7002",
        "https://job-boards.greenhouse.io/stripe/jobs/7001",
        id="greenhouse",
    ),
    pytest.param(
        "apple",
        "4410",
        "4411",
        "https://careers.stripe.com/openings/payments-intern",
        id="custom-page",
    ),
]


def natives(database) -> dict:
    return {
        row.id: row.source_metadata.get("requisition_id") for row in stored(database)
    }


# -- 1. Evidence lost by one sighting -----------------------------------------


@SHADOW
@pytest.mark.parametrize(("adapter", "first", "second", "url"), PAGES)
def test_a_sighting_without_its_id_does_not_let_another_opening_take_the_row(
    database, catalog, clock, shadow, adapter, first, second, url
) -> None:
    def seen(source_id: str = ""):
        return collect(
            database,
            catalog,
            clock,
            direct(url, adapter=adapter, source_id=source_id),
            shadow=shadow,
        )

    user_id = add_user(database, clock)
    seen(first)
    (original,) = stored(database)
    apply_to(database, clock, user_id, original.id)

    seen()
    seen()
    assert natives(database) == {original.id: first}

    result = seen(second)

    assert natives(database)[original.id] == first
    (other,) = (row for row in stored(database) if row.id != original.id)
    assert other.source_metadata["requisition_id"] == second
    assert applied_jobs(database) == {original.id}
    assert len(result.new_opening_match_ids) == 1
    assert other.id in alerted_jobs(database)

    # The evidence comes back, goes and comes back: nothing moves, nothing grows.
    for source_id in (first, "", second, "", first, second):
        assert seen(source_id).new_opening_match_ids == ()
    assert natives(database) == {original.id: first, other.id: second}
    assert applied_jobs(database) == {original.id}


@SHADOW
def test_two_openings_on_one_page_each_keep_their_id(
    database, catalog, clock, shadow
) -> None:
    page = "https://careers.stripe.com/openings/interns"
    both = [
        direct(page, adapter="apple", source_id="4410"),
        direct(page, adapter="apple", source_id="4411"),
    ]
    collect(database, catalog, clock, *both, shadow=shadow)
    before = natives(database)
    assert sorted(before.values()) == ["4410", "4411"]

    for _run in range(3):
        collect(database, catalog, clock, direct(page, adapter="apple"), shadow=shadow)
    collect(database, catalog, clock, *both, shadow=shadow)

    assert natives(database) == before


def test_a_stated_scope_survives_a_sighting_without_the_id(
    database, catalog, clock
) -> None:
    page = "https://careers.stripe.com/openings/payments-intern"
    full = direct(page, adapter="apple", source_id="4410", source_scope="stripe-us")
    collect(database, catalog, clock, full)

    collect(database, catalog, clock, direct(page, adapter="apple"))

    (row,) = stored(database)
    assert row.source_metadata["requisition_id"] == "4410"
    assert row.source_metadata["source_scope"] == "stripe-us"


def test_a_stated_scope_survives_a_sighting_that_repeats_the_id_without_it(
    database, catalog, clock
) -> None:
    """The same adapter and number still name the same numbering: leaving the
    scope out does not turn it into one that any other scope may take over."""

    page = "https://careers.stripe.com/openings/payments-intern"
    user_id = add_user(database, clock)
    collect(
        database,
        catalog,
        clock,
        direct(page, adapter="apple", source_id="4410", source_scope="stripe-us"),
    )
    (original,) = stored(database)
    apply_to(database, clock, user_id, original.id)

    collect(database, catalog, clock, direct(page, adapter="apple", source_id="4410"))

    (row,) = stored(database)
    assert row.source_metadata["requisition_id"] == "4410"
    assert row.source_metadata["source_scope"] == "stripe-us"

    # The same number in another scope, on another page of the site, is another
    # opening, not this one again.
    result = collect(
        database,
        catalog,
        clock,
        direct(
            "https://careers.stripe.com/openings/platform-intern",
            adapter="apple",
            source_id="4410",
            source_scope="stripe-eu",
        ),
    )

    rows = {item.id: item for item in stored(database)}
    assert rows[original.id].source_metadata["source_scope"] == "stripe-us"
    assert len(rows) == 2
    assert applied_jobs(database) == {original.id}
    assert len(result.new_opening_match_ids) == 1


def test_a_changed_number_does_not_inherit_the_stored_scope(
    database, catalog, clock
) -> None:
    page = "https://careers.stripe.com/openings/payments-intern"
    collect(
        database,
        catalog,
        clock,
        direct(page, adapter="apple", source_id="4410", source_scope="stripe-us"),
    )

    collect(database, catalog, clock, direct(page, adapter="apple", source_id="4411"))

    rows = {row.source_metadata["requisition_id"]: row for row in stored(database)}
    assert set(rows) == {"4410", "4411"}
    assert "source_scope" not in rows["4411"].source_metadata
    assert rows["4410"].source_metadata["source_scope"] == "stripe-us"


def test_a_number_written_in_another_case_is_still_the_number_that_keeps_its_scope(
    database, catalog, clock
) -> None:
    """A source may change how it writes a number. That is not another number,
    so the scope that tells it apart from other scopes stays."""

    page = "https://careers.stripe.com/openings/payments-intern"
    user_id = add_user(database, clock)
    collect(
        database,
        catalog,
        clock,
        direct(page, adapter="apple", source_id="R12345", source_scope="scope-a"),
    )
    (original,) = stored(database)
    apply_to(database, clock, user_id, original.id)

    collect(database, catalog, clock, direct(page, adapter="apple", source_id="r12345"))

    (row,) = stored(database)
    assert row.source_metadata["source_scope"] == "scope-a"
    assert row.source_metadata["requisition_id"] == "R12345"

    result = collect(
        database,
        catalog,
        clock,
        direct(
            "https://careers.stripe.com/openings/platform-intern",
            adapter="apple",
            source_id="R12345",
            source_scope="scope-b",
        ),
    )

    rows = {item.id: item for item in stored(database)}
    (other,) = (item for item in rows.values() if item.id != original.id)
    assert rows[original.id].source_metadata["source_scope"] == "scope-a"
    assert rows[original.id].application_url == page
    assert other.source_metadata["source_scope"] == "scope-b"
    assert applied_jobs(database) == {original.id}
    assert len(result.new_opening_match_ids) == 1
    assert other.id in alerted_jobs(database)


@pytest.mark.parametrize(
    ("adapter", "number", "scope"),
    [
        ("apple", "r12346", ""),
        ("google", "r12345", ""),
        ("apple", "r12345", "scope-b"),
    ],
    ids=("another-number", "another-adapter", "another-stated-scope"),
)
def test_a_stored_scope_is_not_carried_to_a_different_numbering(
    database, catalog, clock, adapter: str, number: str, scope: str
) -> None:
    page = "https://careers.stripe.com/openings/payments-intern"
    collect(
        database,
        catalog,
        clock,
        direct(page, adapter="apple", source_id="R12345", source_scope="scope-a"),
    )
    extra = {"source_scope": scope} if scope else {}

    collect(
        database,
        catalog,
        clock,
        direct(page, adapter=adapter, source_id=number, **extra),
    )

    written = [
        row.source_metadata
        for row in stored(database)
        if row.source_metadata.get("requisition_id") == number
    ]
    assert len(written) == 1
    assert written[0]["adapter"] == adapter
    assert written[0].get("source_scope", "") == scope


def other_places() -> list[dict]:
    """Application pages that leave almost no room in a row's provenance.

    The importer keeps as many as fit beside what the sighting itself states,
    so a sighting that omits its number and scope has no room left for them.
    """

    def entry(index: int, width: int) -> dict:
        return {
            "location": f"{index} " + "x" * width,
            "url": f"https://careers.stripe.com/openings/{index}/" + "y" * 440,
        }

    entries = [entry(index, 180) for index in range(5)]

    def kept(width: int) -> int:
        provenance = {
            "source": "direct",
            "source_adapter": "apple",
            "alternate_postings": [*entries, entry(5, width)],
        }
        return len(safe_source_metadata(provenance).get("alternate_postings", ()))

    width = 1
    while kept(width + 1) == 6:
        width += 1
    entries.append(entry(5, width))
    return entries


def test_restored_identity_never_pushes_provenance_past_its_size_limit(
    database, catalog, clock
) -> None:
    """What a sighting omits comes back, but the row still fits its limit."""

    page = "https://careers.stripe.com/openings/payments-intern"
    scope = "s" * 200
    collect(
        database,
        catalog,
        clock,
        direct(page, adapter="apple", source_id="4410", source_scope=scope),
    )
    omitted = direct(page, adapter="apple")
    omitted["extra"]["alternate_postings"] = other_places()
    collect(database, catalog, clock, omitted)

    (row,) = stored(database)
    assert row.source_metadata["requisition_id"] == "4410"
    assert row.source_metadata["source_scope"] == scope
    assert fits_source_metadata(row.source_metadata)
    assert row.source_metadata["alternate_postings"]

    # The same again changes nothing, and a sighting stating the number fits too.
    collect(database, catalog, clock, omitted)
    stated = direct(page, adapter="apple", source_id="4410", source_scope=scope)
    stated["extra"]["alternate_postings"] = other_places()
    collect(database, catalog, clock, stated)
    (row,) = stored(database)
    assert fits_source_metadata(row.source_metadata)
    assert row.source_metadata["requisition_id"] == "4410"


def test_a_merged_icims_copy_survives_a_sighting_without_it(
    database, catalog, clock
) -> None:
    """The copy's posting number is evidence too: another number is another
    opening, even behind the same front-end page."""

    front = "https://careers.stripe.com/openings/payments-intern"
    copy = "https://careers-stripe.icims.com/jobs/{}/payments-intern/job"

    def seen(number: str = ""):
        row = direct(front, adapter="apple", source_id="4410")
        if number:
            row["extra"]["alternate_postings"] = [
                {"location": "New York, NY", "url": copy.format(number)}
            ]
        row["extra"].pop("source_requisition_id")
        row["extra"].pop("source_id")
        return collect(database, catalog, clock, row)

    seen("100")
    (original,) = stored(database)
    seen()
    seen("200")

    rows = {row.id: row for row in stored(database)}
    assert len(rows) == 2
    kept = rows[original.id].source_metadata["alternate_postings"]
    assert [item["url"] for item in kept] == [copy.format("100")]


@pytest.mark.parametrize(
    "link",
    [SPRINGFIELD_IL, "https://stripe.com/careers"],
    ids=("posting-page", "company-page"),
)
def test_a_sighting_without_a_link_keeps_the_stored_link(
    database, catalog, clock, link: str
) -> None:
    collect(database, catalog, clock, listed(link, listing="L-1", location=CITY))
    (original,) = stored(database)

    collect(database, catalog, clock, listed("", listing="L-1", location=CITY))

    (row,) = stored(database)
    assert row.id == original.id
    assert row.application_url == original.application_url


# -- 2. A list's listing ID against contradicting places ----------------------

SPRINGFIELD_MA = WORKDAY.format("Springfield-MA", "R1111")


def watching_springfield(database, clock):
    user_id = add_user(database, clock)
    with database.session_factory.begin() as db:
        db.execute(
            update(UserPreference).values(
                preferred_locations=["Springfield, IL", "Springfield, MA"]
            )
        )
    return user_id


@SHADOW
@pytest.mark.parametrize(
    "link",
    [
        pytest.param(SPRINGFIELD_MA, id="same-requisition-other-page"),
        pytest.param("https://stripe.com/jobs/listing/intern/7", id="company-page"),
    ],
)
def test_a_listing_id_does_not_override_contradicting_places(
    database, catalog, clock, shadow, link: str
) -> None:
    illinois = listed(SPRINGFIELD_IL, listing="L-1", location="Springfield, IL")
    massachusetts = listed(link, listing="L-1", location="Springfield, MA")
    user_id = watching_springfield(database, clock)
    collect(database, catalog, clock, illinois, shadow=shadow)
    (original,) = stored(database)
    apply_to(database, clock, user_id, original.id)

    result = collect(database, catalog, clock, massachusetts, shadow=shadow)

    rows = {row.location: row for row in stored(database)}
    assert rows["Springfield, IL"].id == original.id
    assert rows["Springfield, IL"].application_url == original.application_url
    assert set(rows) == {"Springfield, IL", "Springfield, MA"}
    assert applied_jobs(database) == {original.id}
    assert len(result.new_opening_match_ids) == 1
    assert rows["Springfield, MA"].id in alerted_jobs(database)

    for row in (illinois, massachusetts, illinois, massachusetts):
        collect(database, catalog, clock, row, shadow=shadow)
    collect(database, catalog, clock, illinois, massachusetts, shadow=shadow)
    assert {row.id for row in stored(database)} == {r.id for r in rows.values()}


@SHADOW
def test_one_listing_id_in_two_places_is_two_rows_from_the_first_batch(
    database, catalog, clock, shadow
) -> None:
    both = [
        listed(SPRINGFIELD_IL, listing="L-1", location="Springfield, IL"),
        listed(SPRINGFIELD_MA, listing="L-1", location="Springfield, MA"),
    ]
    watching_springfield(database, clock)

    for _run in range(3):
        collect(database, catalog, clock, *both, shadow=shadow)
        collect(database, catalog, clock, both[1], shadow=shadow)
        collect(database, catalog, clock, both[0], shadow=shadow)

    assert sorted(row.location for row in stored(database)) == [
        "Springfield, IL",
        "Springfield, MA",
    ]


@pytest.mark.parametrize(
    "place",
    ["Springfield, IL", "Springfield, Illinois", "Springfield, IL; Chicago, IL"],
)
def test_a_list_that_changes_a_link_keeps_its_row_without_a_contradiction(
    database, catalog, clock, place: str
) -> None:
    user_id = watching_springfield(database, clock)
    collect(
        database,
        catalog,
        clock,
        listed(SPRINGFIELD_IL, listing="L-1", location="Springfield, IL"),
    )
    (original,) = stored(database)
    apply_to(database, clock, user_id, original.id)

    company_page = "https://stripe.com/jobs/listing/intern/7"
    collect(
        database, catalog, clock, listed(company_page, listing="L-1", location=place)
    )

    (row,) = stored(database)
    assert row.id == original.id
    assert row.application_url == company_page
    assert applied_jobs(database) == {original.id}


# -- 3. A source key is a company and an adapter, not a tenant ----------------

GREENHOUSE_KEY = direct_health_key("Stripe", "greenhouse")
US_PAGE = "https://careers.stripe.com/openings/intern-1"


def board(url: str, scope: str = "") -> dict:
    extra = {"source_scope": scope} if scope else {}
    return direct(url, adapter="greenhouse", source_id="7001", **extra)


def import_with_key(database, catalog, clock, row: dict, **options):
    return collect(
        database,
        catalog,
        clock,
        row,
        attempts=(attempt(health_key=GREENHOUSE_KEY, adapter="greenhouse"),),
        **options,
    )


def catch_up_after_a_sent_alert(
    database, catalog, clock, first: dict, second: dict
) -> dict:
    """``first`` is alerted and sent; ``second`` then enters a catch-up digest.

    Both rows carry the stored source key identity tracking gave them.
    """

    user_id = add_user(database, clock)
    import_with_key(database, catalog, clock, first)
    (sent,) = stored(database)
    guard.mark_sent(database, clock)
    import_with_key(database, catalog, clock, second)
    (candidate,) = (row for row in stored(database) if row.id != sent.id)
    with database.session_factory() as db:
        assert set(db.scalars(select(HostedJob.source_key))) == {GREENHOUSE_KEY}
    with database.session_factory.begin() as db:
        match = db.scalar(select(UserJobMatch).where(UserJobMatch.job_id == candidate.id))
        for item in db.scalars(
            select(HostedNotificationItem).where(
                HostedNotificationItem.user_job_match_id == match.id
            )
        ):
            db.delete(item)
    guard.add_catch_up(database, clock, user_id, candidate.watcher_job_id)
    with database.session_factory.begin() as db:
        queued = resolve_user_catch_ups(db, user_id, now=clock())
    with database.session_factory() as db:
        status = db.scalar(select(HostedCatchUpRequest.status))
    return {"queued": queued, "status": status}


OTHER_SCOPES = [
    pytest.param(
        board(US_PAGE, "us"),
        board("https://careers.stripe-eu.example/openings/intern-2", "eu"),
        id="two-domains-two-scopes",
    ),
    pytest.param(
        board(US_PAGE),
        board("https://careers.stripe-eu.example/openings/intern-2"),
        id="two-domains",
    ),
    pytest.param(
        board(US_PAGE, "us"),
        board("https://careers.stripe.com/openings/intern-2", "eu"),
        id="one-domain-two-scopes",
    ),
]


def retitled(url: str) -> tuple[dict, dict]:
    """One requisition under two titles with the same posting text."""

    first = board(US_PAGE)
    second = direct(
        url,
        adapter="greenhouse",
        source_id="7001",
        title="Platform Software Engineer Intern",
    )
    first["description"] = second["description"] = guard.TWIN_TEXT
    return first, second


@pytest.mark.parametrize(("first", "second"), OTHER_SCOPES)
def test_one_source_key_does_not_prove_one_scope(
    database, catalog, clock, monkeypatch, first: dict, second: dict
) -> None:
    guard.enforce(monkeypatch)

    outcome = catch_up_after_a_sent_alert(database, catalog, clock, first, second)

    assert outcome == {"queued": 1, "status": "enqueued"}


@pytest.mark.parametrize(("first", "second"), OTHER_SCOPES)
def test_one_source_key_does_not_withhold_a_new_openings_alert(
    database, catalog, clock, monkeypatch, first: dict, second: dict
) -> None:
    """The same pair through the alert an import raises itself.

    A new row gets its source key only after that import commits, so a key could
    not withhold here before either; this holds the path if that order changes.
    """

    guard.enforce(monkeypatch)
    enforced = {"notification_guard": guard.MODE_ENFORCED}
    add_user(database, clock)
    import_with_key(database, catalog, clock, first, **enforced)
    (sent,) = stored(database)
    guard.mark_sent(database, clock)

    result = import_with_key(database, catalog, clock, second, **enforced)

    (candidate,) = (row for row in stored(database) if row.id != sent.id)
    assert result.notification_guard_suppressed_match_ids == ()
    assert alerted_jobs(database) == {sent.id, candidate.id}


def test_one_source_on_one_site_still_withholds_a_retitle(
    database, catalog, clock, monkeypatch
) -> None:
    """A retitle gets a second row; one site still shows it is one posting."""

    guard.enforce(monkeypatch)

    outcome = catch_up_after_a_sent_alert(
        database,
        catalog,
        clock,
        *retitled("https://careers.stripe.com/openings/intern-1-renamed"),
    )

    assert outcome == {"queued": 0, "status": "empty"}
