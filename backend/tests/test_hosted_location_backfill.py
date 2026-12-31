"""Postings the old location rule hid become visible without being announced
(needs PostgreSQL)."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.hosted import location_backfill
from app.hosted.data_cleanup import Refused
from app.hosted.models import (
    HostedJob,
    HostedNotificationItem,
    User,
    UserJobMatch,
    UserPreference,
)
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    create_job,
    hosted,
    match_postgres_url,
)
from tests.test_hosted_source_recovery import collect
from tests.test_hosted_unconfirmed_location import counts, healthy, posting
from watcher import eligibility

MIXED = "Taiwan, Hsinchu; Santa Clara, CA"
OFFICES = "We also operate from additional offices in Sydney, Singapore, and London."
HIDDEN = "US-CA-Santa-Clara"


def old_rule(monkeypatch) -> None:
    """The location rule before listed places counted, as these rows were stored."""

    monkeypatch.setattr(eligibility, "_listed_us_place", lambda location: "")


def stored_hidden(hosted, catalog, monkeypatch, *, days: int = 10):
    """A watched posting collected under the old rule: stored, never matched."""

    services, clock = healthy(hosted)
    with monkeypatch.context() as patch:
        old_rule(patch)
        clock.advance(hours=2)
        collect(services, catalog, clock, [posting(HIDDEN, MIXED)], "b")
    assert counts(services) == (0, 0)
    clock.advance(days=days)
    return services, clock


def changed(services, catalog, clock, marker: str, *others) -> None:
    """A later collection in which the hidden posting's row changes."""

    clock.advance(hours=2)
    jobs = [posting(HIDDEN, MIXED, description=f"Build APIs. {marker}"), *others]
    collect(services, catalog, clock, jobs, marker)


def report(services, clock) -> dict:
    return json.loads(json.dumps(location_backfill.backfill(services.database, apply=False, now=clock())))


def apply(services, clock, reviewed=None) -> dict:
    return location_backfill.backfill(
        services.database, apply=True, reviewed=reviewed or report(services, clock), now=clock()
    )


def history(services) -> int:
    with services.database.session_factory() as db:
        return len(db.scalars(select(HostedJob).where(HostedJob.recovery_history_at.is_not(None))).all())


def test_without_the_backfill_a_later_change_announces_an_old_posting(
    hosted, catalog, monkeypatch
) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch)

    changed(services, catalog, clock, "c")

    assert counts(services) == (1, 1)


def test_the_report_writes_nothing_and_counts_what_is_withheld(hosted, catalog, monkeypatch) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch)

    result = report(services, clock)

    assert (result["count"], result["to_mark"], result["matches_to_add"]) == (1, 1, 1)
    assert result["alerts_withheld"] == 1
    assert counts(services) == (0, 0)
    assert history(services) == 0


def test_it_is_shown_and_no_later_collection_announces_it(hosted, catalog, monkeypatch) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch)

    manifest = apply(services, clock)

    assert counts(services) == (1, 0)
    assert history(services) == 1
    assert len(manifest["match_ids"]) == 1
    changed(services, catalog, clock, "c")
    assert counts(services) == (1, 0)


def test_a_recent_one_is_shown_quietly_too(hosted, catalog, monkeypatch) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch, days=1)

    apply(services, clock)
    changed(services, catalog, clock, "c")

    assert counts(services) == (1, 0)


def test_an_opening_that_arrives_afterwards_is_emailed(hosted, catalog, monkeypatch) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch)
    apply(services, clock)

    changed(services, catalog, clock, "c", posting("US-TX-Austin", "Austin, TX; Toronto, Canada", id="new-2", title="Platform Engineer Intern"))

    assert counts(services) == (2, 1)


def test_a_second_run_changes_nothing(hosted, catalog, monkeypatch) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch)
    apply(services, clock)

    again = report(services, clock)
    assert (again["to_mark"], again["matches_to_add"], again["alerts_withheld"]) == (0, 0, 0)
    assert apply(services, clock)["match_ids"] == []


def test_only_postings_that_need_the_new_rule_are_selected(hosted, catalog) -> None:
    services, clock = healthy(hosted)
    places = {
        "mixed": (MIXED, ""),
        "malta": ("Malta, NY", ""),
        "offices": ("Chicago, IL", OFFICES),
        "plain": ("New York, NY", ""),
        "explicit": ("Toronto, Canada; US, TX, Austin", ""),
        "abroad": ("London", ""),
    }
    with services.database.session_factory.begin() as db:
        for name, (location, description) in places.items():
            job_id = create_job(db, clock, watcher_job_id=name, location=location)
            db.get(HostedJob, job_id).description = description

    selected = set(report(services, clock)["ids"])

    with services.database.session_factory() as db:
        names = {
            job.watcher_job_id for job in db.scalars(select(HostedJob)) if str(job.id) in selected
        }
    assert names == {"mixed", "malta", "offices"}


def test_it_applies_exactly_what_was_reviewed(hosted, catalog, monkeypatch) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch)
    reviewed = report(services, clock)
    with services.database.session_factory.begin() as db:
        create_job(db, clock, watcher_job_id="later", location="Malta, NY")

    with pytest.raises(Refused):
        apply(services, clock, reviewed)

    assert counts(services) == (0, 0)
    assert history(services) == 0


def test_an_undo_takes_back_only_what_the_run_added(hosted, catalog, monkeypatch) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch)
    manifest = json.loads(json.dumps(apply(services, clock)))

    checked = location_backfill.undo(services.database, manifest, apply=False, now=clock())
    assert (checked["matches"], checked["history"]) == (1, 1)
    location_backfill.undo(services.database, manifest, apply=True, now=clock())

    assert counts(services) == (0, 0)
    assert history(services) == 0


def test_an_undo_leaves_a_match_the_user_saved(hosted, catalog, monkeypatch) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch)
    manifest = json.loads(json.dumps(apply(services, clock)))
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserJobMatch)).saved_at = clock()

    location_backfill.undo(services.database, manifest, apply=True, now=clock())

    assert counts(services) == (1, 0)
    with services.database.session_factory() as db:
        assert db.scalar(select(HostedNotificationItem)) is None


def test_a_match_it_reactivated_is_recorded_and_taken_back(hosted, catalog, monkeypatch) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch)
    with services.database.session_factory.begin() as db:
        user_id = db.scalar(select(User.id))
        job_id = db.scalar(select(HostedJob.id))
        db.add(
            UserJobMatch(
                user_id=user_id, job_id=job_id, match_reasons=[], matched_at=clock(),
                last_matched_at=clock(), no_longer_matches_at=clock(),
            )
        )
    clock.advance(hours=1)

    manifest = json.loads(json.dumps(apply(services, clock)))

    assert counts(services) == (1, 0)
    assert (manifest["match_ids"], len(manifest["reactivated_ids"])) == ([], 1)
    assert manifest["matches_by_account"] == [1]
    location_backfill.undo(services.database, manifest, apply=True, now=clock())
    assert counts(services) == (0, 0)


@pytest.mark.parametrize(
    ("location", "description"),
    [
        ("Malta - NY", ""),
        ("Essex Junction", "This role is based at our Malta, NY campus."),
    ],
    ids=["dash", "description"],
)
def test_every_way_of_naming_the_town_is_selected(hosted, catalog, location, description) -> None:
    services, clock = healthy(hosted)
    with services.database.session_factory.begin() as db:
        job_id = create_job(db, clock, watcher_job_id="town", location=location)
        db.get(HostedJob, job_id).description = description

    assert report(services, clock)["ids"] == [str(job_id)]


def test_a_match_it_retired_is_recorded_and_put_back(hosted, catalog, monkeypatch) -> None:
    services, clock = stored_hidden(hosted, catalog, monkeypatch)
    with services.database.session_factory.begin() as db:
        db.add(
            UserJobMatch(
                user_id=db.scalar(select(User.id)), job_id=db.scalar(select(HostedJob.id)),
                match_reasons=[], matched_at=clock(), last_matched_at=clock(),
            )
        )
        # Chosen since, and never reconciled: the run's reconciliation retires it.
        db.scalar(select(UserPreference)).career_levels = ["new_grad_junior"]
    clock.advance(hours=1)

    manifest = json.loads(json.dumps(apply(services, clock)))

    assert counts(services) == (0, 0)
    assert len(manifest["retired_ids"]) == 1
    location_backfill.undo(services.database, manifest, apply=True, now=clock())
    assert counts(services) == (1, 0)


def test_a_head_office_mention_that_never_hid_a_posting_selects_nothing(hosted, catalog) -> None:
    services, clock = healthy(hosted)
    with services.database.session_factory.begin() as db:
        job_id = create_job(db, clock, watcher_job_id="hq", location="Essex Junction")
        db.get(HostedJob, job_id).description = "Our company was founded in Malta, NY."

    assert report(services, clock)["ids"] == []
