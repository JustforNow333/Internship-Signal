"""One-off cleanups: stale postings and matches the location rule now refuses.

Both report without writing by default, leave saved, applied and dismissed data
alone, do nothing the second time and can be put back (needs PostgreSQL).
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.hosted import data_cleanup
from app.hosted.monitoring import checks
from app.hosted.match_service import reconcile_user
from app.hosted.models import (
    HostedNotificationBatch,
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
    create_user,
    hosted,
    match_postgres_url,
)
from tests.test_hosted_unconfirmed_location import healthy, posting
from tests.test_hosted_source_recovery import collect

PLACES = {
    "abroad-1": "London",
    "abroad-2": "Bangalore, India",
    "abroad-saved": "Shanghai",
    "abroad-applied": "Toronto, ON",
    "abroad-dismissed": "Berlin, Germany",
    "home": "New York, NY",
}
MARKS = {"abroad-saved": "saved_at", "abroad-applied": "applied_at", "abroad-dismissed": "dismissed_at"}


@pytest.fixture
def matched(hosted):
    """One user with a match on each place, made before the US preference."""

    services, _mailer, clock = hosted
    with services.database.session_factory.begin() as db:
        user_id = create_user(db, clock, "us@example.com", preferred_locations=())
        for name, location in PLACES.items():
            create_job(db, clock, watcher_job_id=name, location=location)
    with services.database.session_factory.begin() as db:
        reconcile_user(db, user_id, now=clock())
    with services.database.session_factory.begin() as db:
        for match, name in db.execute(
            select(UserJobMatch, HostedJob.watcher_job_id).join(HostedJob)
        ):
            if name in MARKS:
                setattr(match, MARKS[name], clock())
        db.scalar(select(UserPreference)).preferred_locations = ["United States"]
    clock.advance(hours=1)
    return services, clock


def retired(services) -> set[str]:
    with services.database.session_factory() as db:
        return set(
            db.scalars(
                select(HostedJob.watcher_job_id)
                .join(UserJobMatch)
                .where(UserJobMatch.no_longer_matches_at.is_not(None))
            )
        )


def closed(services) -> set[str]:
    with services.database.session_factory() as db:
        return set(db.scalars(select(HostedJob.watcher_job_id).where(HostedJob.is_open.is_(False))))


def ids_of(services, *names) -> list[str]:
    with services.database.session_factory() as db:
        return [str(i) for i in db.scalars(select(HostedJob.id).where(HostedJob.watcher_job_id.in_(names)))]


def job_ids(services) -> list:
    with services.database.session_factory() as db:
        return list(db.scalars(select(HostedJob.id)))


def evidence(clock, ids, *, age=timedelta(0)) -> dict:
    return {"gathered_at": (clock() - age).isoformat(), "job_ids": ids}


def reviewed_matches(services, clock) -> dict:
    """The dry run's report, as it would be saved to a file and read back."""

    report = data_cleanup.foreign_matches(services.database, apply=False, now=clock())
    return json.loads(json.dumps(report))


def reviewed_postings(services, clock, listed) -> dict:
    report = data_cleanup.stale_postings(
        services.database, evidence(clock, listed), apply=False, now=clock()
    )
    return json.loads(json.dumps(report))


def retire_foreign(services, clock, reviewed=None, **kwargs) -> dict:
    return data_cleanup.foreign_matches(
        services.database,
        apply=True,
        reviewed=reviewed or reviewed_matches(services, clock),
        now=clock(),
        **kwargs,
    )


def close_reviewed(services, clock, reviewed) -> dict:
    """Apply a reviewed report: the report is also the evidence."""

    return data_cleanup.stale_postings(
        services.database,
        data_cleanup.reviewed_evidence(reviewed),
        apply=True,
        reviewed=reviewed,
        now=clock(),
    )


# --- foreign matches ----------------------------------------------------------


def test_a_report_lists_the_foreign_matches_and_writes_nothing(matched) -> None:
    services, clock = matched

    report = data_cleanup.foreign_matches(services.database, apply=False, now=clock())

    assert (report["count"], report["applied"]) == (2, False)
    assert report["skipped"] == {"saved_applied_or_dismissed": 3}
    assert retired(services) == set()


def test_applying_retires_only_untouched_foreign_matches(matched) -> None:
    services, clock = matched
    with services.database.session_factory() as db:
        items = len(db.scalars(select(HostedNotificationItem)).all())

    report = retire_foreign(services, clock)

    assert (report["count"], report["applied"]) == (2, True)
    assert retired(services) == {"abroad-1", "abroad-2"}
    with services.database.session_factory() as db:
        assert len(db.scalars(select(UserJobMatch)).all()) == len(PLACES)
        assert len(db.scalars(select(HostedNotificationItem)).all()) == items
    again = retire_foreign(services, clock)
    assert again["count"] == 0 and retired(services) == {"abroad-1", "abroad-2"}


def swap_one_record(services, clock) -> None:
    """One reviewed match leaves the set and another enters: the count holds."""

    with services.database.session_factory.begin() as db:
        for match, name in db.execute(
            select(UserJobMatch, HostedJob.watcher_job_id).join(HostedJob)
        ):
            if name == "abroad-1":
                match.saved_at = clock()
            if name == "abroad-saved":
                match.saved_at = None


def test_the_same_count_of_other_records_changes_nothing(matched) -> None:
    services, clock = matched
    reviewed = reviewed_matches(services, clock)
    swap_one_record(services, clock)
    assert reviewed_matches(services, clock)["count"] == reviewed["count"]

    with pytest.raises(data_cleanup.Refused, match="1 not in the review, 1 no longer"):
        retire_foreign(services, clock, reviewed)

    assert retired(services) == set()


@pytest.mark.parametrize(
    "spoil",
    [
        lambda report: None,
        lambda report: {**report, "applied": True},
        lambda report: {**report, "kind": "stale-postings"},
        lambda report: {**report, "ids": report["ids"][:1]},
    ],
    ids=["none", "an applied manifest", "another cleanup", "cut short"],
)
def test_only_the_reviewed_dry_run_can_be_applied(matched, spoil) -> None:
    services, clock = matched
    reviewed = spoil(reviewed_matches(services, clock))

    with pytest.raises(data_cleanup.Refused):
        data_cleanup.foreign_matches(
            services.database, apply=True, reviewed=reviewed, now=clock()
        )

    assert retired(services) == set()


def test_restoring_puts_back_exactly_what_was_retired(matched) -> None:
    services, clock = matched
    manifest = json.loads(json.dumps(retire_foreign(services, clock)))

    preview = data_cleanup.restore(services.database, manifest, apply=False)
    assert (preview["count"], retired(services)) == (2, {"abroad-1", "abroad-2"})

    done = data_cleanup.restore(services.database, manifest, apply=True)
    assert (done["count"], retired(services)) == (2, set())
    assert data_cleanup.restore(services.database, manifest, apply=True)["count"] == 0


def test_restoring_leaves_a_match_retired_again_since(matched) -> None:
    services, clock = matched
    manifest = retire_foreign(services, clock)
    with services.database.session_factory.begin() as db:
        match = db.scalar(
            select(UserJobMatch).join(HostedJob).where(HostedJob.watcher_job_id == "abroad-1")
        )
        match.no_longer_matches_at = clock() + timedelta(minutes=5)

    done = data_cleanup.restore(services.database, manifest, apply=True)

    assert (done["count"], retired(services)) == (1, {"abroad-1"})


# --- stale postings -----------------------------------------------------------


def test_stale_postings_close_only_where_nothing_would_be_lost(matched) -> None:
    services, clock = matched
    listed = ids_of(services, "home", "abroad-1", "abroad-saved", "abroad-applied", "abroad-dismissed")

    preview = reviewed_postings(services, clock, listed)
    assert (preview["count"], closed(services), retired(services)) == (3, set(), set())
    assert preview["skipped"] == {"saved_or_applied": 2}

    done = close_reviewed(services, clock, preview)

    assert (done["count"], closed(services)) == (3, {"home", "abroad-1", "abroad-dismissed"})
    # Like an import that closes a posting, but a dismissed match is left as is.
    assert (len(done["match_ids"]), retired(services)) == (2, {"home", "abroad-1"})
    with services.database.session_factory() as db:
        assert checks.matches(db, clock() + timedelta(days=2), checks.Limits(), {}) == []
    with services.database.session_factory() as db:
        for job in db.scalars(select(HostedJob).where(HostedJob.is_open.is_(False))):
            assert job.closed_at is not None and job.closure_reason is None
    second = reviewed_postings(services, clock, listed)
    assert (second["count"], second["skipped"]["already_closed"]) == (0, 3)
    assert close_reviewed(services, clock, second)["count"] == 0
    assert data_cleanup.restore(services.database, done, apply=True)["count"] == 3
    assert (closed(services), retired(services)) == (set(), set())


def test_a_posting_seen_again_since_the_evidence_stays_open(matched) -> None:
    services, clock = matched
    listed = ids_of(services, "home", "abroad-1")
    gathered = evidence(clock, listed)
    reviewed = reviewed_postings(services, clock, listed)
    clock.advance(hours=1)
    with services.database.session_factory.begin() as db:
        db.scalar(select(HostedJob).where(HostedJob.watcher_job_id == "home")).last_seen_at = clock()

    with pytest.raises(data_cleanup.Refused, match="0 not in the review, 2 no longer"):
        close_reviewed(services, clock, reviewed)

    assert closed(services) == set()
    again = data_cleanup.stale_postings(services.database, gathered, apply=False, now=clock())
    assert (again["count"], again["skipped"]) == (1, {"seen_since": 1})


def test_a_match_made_since_the_review_stops_the_cleanup(matched) -> None:
    """The posting is the same, but retiring its new match was never reviewed."""

    services, clock = matched
    listed = ids_of(services, "home")
    reviewed = reviewed_postings(services, clock, listed)
    with services.database.session_factory.begin() as db:
        other = create_user(db, clock, "late@example.com", preferred_locations=())
    with services.database.session_factory.begin() as db:
        reconcile_user(db, other, now=clock())

    with pytest.raises(data_cleanup.Refused, match="1 not in the review"):
        close_reviewed(services, clock, reviewed)

    assert (closed(services), retired(services)) == (set(), set())


def test_evidence_that_aged_after_the_review_is_refused(matched) -> None:
    services, clock = matched
    reviewed = reviewed_postings(services, clock, ids_of(services, "home"))
    clock.advance(hours=25)

    with pytest.raises(data_cleanup.Refused, match="24 hours"):
        close_reviewed(services, clock, reviewed)


@pytest.mark.parametrize("age", [timedelta(hours=25), -timedelta(hours=1)])
def test_old_or_future_evidence_is_refused(matched, age) -> None:
    services, clock = matched

    with pytest.raises(data_cleanup.Refused):
        data_cleanup.stale_postings(
            services.database, evidence(clock, ids_of(services, "home"), age=age),
            apply=False, now=clock(),
        )


def test_the_command_reports_without_writing_by_default(matched, capsys, monkeypatch) -> None:
    services, _clock = matched
    monkeypatch.setattr(data_cleanup, "_database", lambda: services.database)

    assert data_cleanup.main(["foreign-matches"]) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["applied"] is False and retired(services) == set()


@pytest.mark.parametrize("kind", ["foreign-matches", "stale-postings"])
def test_review_apply_verify_and_reverse_from_files(matched, capsys, monkeypatch, tmp_path, kind) -> None:
    services, clock = matched
    monkeypatch.setattr(data_cleanup, "_database", lambda: services.database)
    monkeypatch.setattr(data_cleanup, "_now", clock)

    def run(*arguments) -> dict:
        assert data_cleanup.main(list(arguments)) == 0
        return json.loads(capsys.readouterr().out)

    def saved(name, content) -> str:
        path = tmp_path / name
        path.write_text(json.dumps(content))
        return str(path)

    extra = []
    if kind == "stale-postings":
        listed = evidence(clock, ids_of(services, "home", "abroad-1"))
        extra = ["--evidence", saved("evidence.json", listed)]
    report = saved("report.json", run(kind, *extra))
    assert data_cleanup.main([kind, "--apply", *extra]) == 2
    capsys.readouterr()

    manifest = run(kind, "--apply", "--reviewed", report)
    path = saved("manifest.json", manifest)
    # Verified: everything changed still carries the stamp, and nothing is left.
    check = run("restore", "--manifest", path)
    assert (check["count"], check.get("matches", 0)) == (manifest["count"], manifest.get("matches", 0))
    assert run(kind, *extra)["count"] == 0

    assert run("restore", "--manifest", path, "--apply")["count"] == manifest["count"]
    assert (closed(services), retired(services)) == (set(), set())


# --- queued alerts ------------------------------------------------------------


def test_the_report_counts_queued_alerts_that_delivery_would_then_cancel(hosted, catalog) -> None:
    """Restoring cannot bring a cancelled alert back, so the report says how many."""

    services, clock = healthy(hosted)

    def prefer(*locations):
        with services.database.session_factory.begin() as db:
            db.scalar(select(UserPreference)).preferred_locations = list(locations)

    prefer()
    collect(services, catalog, clock, [posting("London", "London")])
    prefer("United States")
    listed = [str(i) for i in job_ids(services)]
    clock.advance(hours=1)

    matches = reviewed_matches(services, clock)
    jobs = reviewed_postings(services, clock, listed)

    assert (matches["count"], matches["pending_alerts"]) == (1, 1)
    assert jobs["pending_alerts"] == 1
    with pytest.raises(data_cleanup.Refused, match="queued"):
        retire_foreign(services, clock, matches)
    with pytest.raises(data_cleanup.Refused, match="queued"):
        close_reviewed(services, clock, jobs)
    assert (retired(services), closed(services)) == (set(), set())


@pytest.mark.parametrize("state", ["permanent_failed", "uncertain"])
def test_an_alert_delivery_gave_up_on_does_not_stop_a_cleanup(hosted, catalog, state) -> None:
    """Its item stays pending for good, and delivery never looks at it again."""

    services, clock = healthy(hosted)
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserPreference)).preferred_locations = []
    collect(services, catalog, clock, [posting("London", "London")])
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserPreference)).preferred_locations = ["United States"]
        batch = db.scalar(select(HostedNotificationBatch))
        batch.status, batch.send_started_at = state, clock()

    reviewed = reviewed_matches(services, clock)
    assert (reviewed["count"], reviewed["pending_alerts"]) == (1, 0)
    assert retire_foreign(services, clock, reviewed)["count"] == 1


def test_an_alert_queued_while_a_cleanup_runs_stops_it(matched, monkeypatch) -> None:
    services, clock = matched
    reviewed = reviewed_matches(services, clock)
    answers = iter([0, 1])
    monkeypatch.setattr(data_cleanup, "_pending_alerts", lambda *_args: next(answers))

    with pytest.raises(data_cleanup.Refused, match="queued"):
        retire_foreign(services, clock, reviewed)

    assert retired(services) == set()


# --- interruption and races ---------------------------------------------------


def test_the_manifest_is_handed_over_before_anything_is_committed(matched) -> None:
    """A dropped connection must never leave changes without their rollback list."""

    services, clock = matched
    reviewed = reviewed_matches(services, clock)
    seen = []

    def emit(report):
        seen.append((report["count"], len(report["ids"]), retired(services)))
        raise OSError("pipe closed")

    with pytest.raises(OSError):
        retire_foreign(services, clock, reviewed, emit=emit)

    assert seen == [(2, 2, set())] and retired(services) == set()


def test_a_match_saved_while_a_cleanup_runs_stops_it(matched, monkeypatch) -> None:
    services, clock = matched
    listed = ids_of(services, "home", "abroad-1")
    clock.advance(minutes=1)
    reviewed = reviewed_postings(services, clock, listed)
    original = data_cleanup._pending_alerts

    def saved_meanwhile(db, owner, ids):
        with services.database.session_factory.begin() as other:
            other.scalar(
                select(UserJobMatch).join(HostedJob).where(HostedJob.watcher_job_id == "home")
            ).saved_at = clock()
        return original(db, owner, ids)

    monkeypatch.setattr(data_cleanup, "_pending_alerts", saved_meanwhile)

    with pytest.raises(data_cleanup.Refused, match="changed while"):
        close_reviewed(services, clock, reviewed)

    assert (closed(services), retired(services)) == (set(), set())


def test_a_match_retired_while_a_cleanup_runs_keeps_that_retirement(matched, monkeypatch) -> None:
    """Restoring must not revive what the user's own preference change retired."""

    services, clock = matched
    listed = ids_of(services, "home", "abroad-1")
    clock.advance(minutes=1)
    theirs = clock() - timedelta(seconds=30)
    reviewed = reviewed_postings(services, clock, listed)
    original = data_cleanup._pending_alerts

    def retired_meanwhile(db, owner, ids):
        with services.database.session_factory.begin() as other:
            other.scalar(
                select(UserJobMatch).join(HostedJob).where(HostedJob.watcher_job_id == "home")
            ).no_longer_matches_at = theirs
        return original(db, owner, ids)

    monkeypatch.setattr(data_cleanup, "_pending_alerts", retired_meanwhile)
    done = close_reviewed(services, clock, reviewed)

    data_cleanup.restore(services.database, done, apply=True)

    assert (closed(services), retired(services)) == (set(), {"home"})
