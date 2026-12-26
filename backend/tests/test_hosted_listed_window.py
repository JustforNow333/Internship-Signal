"""An opening posted long ago that the employer's own site still lists."""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.hosted.admit_listed import admit_all
from app.hosted.match_service import admit_listed_openings, reconcile_user
from app.hosted.models import (
    HostedJob,
    HostedJobImportRun,
    HostedNotificationItem,
    HostedSourceObservation,
    User,
    UserCompanyWatch,
    UserJobMatch,
    UserPreference,
)
from app.hosted.settings import catch_up_listed_days
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    create_job,
    hosted,
    make_client,
    match_postgres_url,
    signup,
)

SETTING = "HOSTED_CATCH_UP_LISTED_DAYS"


def _old_job(services, clock, marker, *, age_days, direct_hours_ago):
    with services.database.session_factory.begin() as db:
        job_id = create_job(db, clock, watcher_job_id=marker, title=f"Software Engineering Intern, {marker}")
        job = db.get(HostedJob, job_id)
        job.posting_date = (clock() - timedelta(days=age_days)).date()
        job.first_seen_at = clock() - timedelta(days=age_days)
        if direct_hours_ago is not None:
            job.last_direct_seen_at = clock() - timedelta(hours=direct_hours_ago)
    return job_id


def _matched(services, clock, client) -> tuple[set[uuid.UUID], object]:
    user_id = uuid.UUID(signup(client, "window@example.com"))
    with services.database.session_factory.begin() as db:
        preferences = db.get(UserPreference, user_id)
        preferences.role_ids = ["software_engineering"]
        preferences.preferred_locations = ["New York, NY"]
        preferences.internship_season = "Any season"
        db.add(UserCompanyWatch(user_id=user_id, company_id="stripe", paused=False,
                                created_at=clock(), updated_at=clock()))
    with services.database.session_factory.begin() as db:
        outcome = reconcile_user(db, user_id, now=clock())
    with services.database.session_factory() as db:
        return set(db.scalars(select(UserJobMatch.job_id).where(UserJobMatch.user_id == user_id))), outcome


@pytest.fixture
def postings(hosted):
    services, _mailer, clock = hosted
    return {
        "recent": _old_job(services, clock, "recent", age_days=10, direct_hours_ago=None),
        "listed": _old_job(services, clock, "listed", age_days=120, direct_hours_ago=2),
        "not-lately": _old_job(services, clock, "not-lately", age_days=120, direct_hours_ago=72),
        "job-list-only": _old_job(services, clock, "job-list-only", age_days=120, direct_hours_ago=None),
        "too-old": _old_job(services, clock, "too-old", age_days=200, direct_hours_ago=2),
    }


def test_only_recent_openings_are_admitted_unless_a_window_is_set(hosted, make_client, postings, monkeypatch) -> None:
    services, _mailer, clock = hosted
    monkeypatch.delenv(SETTING, raising=False)
    matched, _outcome = _matched(services, clock, make_client())
    assert matched == {postings["recent"]}


def test_with_a_window_the_employers_own_current_listings_are_admitted(hosted, make_client, postings, monkeypatch) -> None:
    services, _mailer, clock = hosted
    monkeypatch.setenv(SETTING, "180")
    matched, outcome = _matched(services, clock, make_client())
    assert matched == {postings["recent"], postings["listed"]}
    # Shown, never announced as a new opening.
    assert outcome.new_opening_match_ids == ()


@pytest.mark.parametrize("raw, days", [("", None), ("on", None), ("90", None), ("91", 91), ("365", 365), ("366", None)])
def test_an_unusable_window_means_none(monkeypatch, raw, days) -> None:
    monkeypatch.setenv(SETTING, raw)
    assert catch_up_listed_days() == days


@pytest.mark.parametrize("window, counted", [(None, 1), ("180", 2)])
def test_suggestions_count_what_watching_would_show(hosted, make_client, postings, monkeypatch, window, counted) -> None:
    services, _mailer, _clock = hosted
    if window is None:
        monkeypatch.delenv(SETTING, raising=False)
    else:
        monkeypatch.setenv(SETTING, window)
    client = make_client()
    user_id = uuid.UUID(signup(client, "suggest@example.com"))
    with services.database.session_factory.begin() as db:
        preferences = db.get(UserPreference, user_id)
        preferences.role_ids = ["software_engineering"]
        preferences.preferred_locations = ["New York, NY"]
        preferences.internship_season = "Any season"

    [group] = client.get("/api/company-recommendations").json()["groups"]

    assert [entry["open_now"] for entry in group["companies"]] == [counted]


SOURCE = "direct:stripe:greenhouse"


def _collected(services, at, *, succeeded=True, complete=True, rows=5) -> None:
    """Record one collection of the employer's own source."""

    run_id = uuid.uuid4()
    with services.database.session_factory.begin() as db:
        db.add(HostedJobImportRun(
            id=run_id, source_fingerprint=uuid.uuid4().hex * 2, source_identifier="hosted-collection.json.gz",
            source_type="hosted_collection", started_at=at, completed_at=at, status="succeeded",
            created_at=at, updated_at=at,
        ))
        db.flush()
        db.add(HostedSourceObservation(
            import_run_id=run_id, source_key=SOURCE, source_kind="direct", company_name="Stripe",
            adapter="greenhouse", observed_at=at, attempted=True, succeeded=succeeded,
            complete=complete if succeeded else None, rows_returned=rows if succeeded else None,
        ))


@pytest.fixture
def sighted(hosted):
    """One 120-day-old posting the employer's own source listed five hours ago."""

    services, _mailer, clock = hosted
    job_id = _old_job(services, clock, "sighted", age_days=120, direct_hours_ago=5)
    with services.database.session_factory.begin() as db:
        job = db.get(HostedJob, job_id)
        job.source_key = SOURCE
        job.last_seen_at = job.last_direct_seen_at
    # The source has returned postings before, so an empty result is suspect.
    _collected(services, clock() - timedelta(hours=5))
    return job_id


@pytest.mark.parametrize("job_list_still_has_it", [False, True])
def test_a_later_complete_collection_without_it_rules_it_out(
    hosted, make_client, sighted, monkeypatch, job_list_still_has_it
) -> None:
    services, _mailer, clock = hosted
    monkeypatch.setenv(SETTING, "180")
    _collected(services, clock() - timedelta(hours=2))
    if job_list_still_has_it:
        with services.database.session_factory.begin() as db:
            db.get(HostedJob, sighted).last_seen_at = clock()

    matched, _outcome = _matched(services, clock, make_client())

    assert matched == set()


@pytest.mark.parametrize(
    "later", [{"succeeded": False}, {"complete": False}, {"complete": None}, {"rows": 0}],
    ids=["failed", "partial", "unknown", "suspiciously-empty"],
)
def test_an_untrustworthy_collection_rules_nothing_out(hosted, make_client, sighted, monkeypatch, later) -> None:
    services, _mailer, clock = hosted
    monkeypatch.setenv(SETTING, "180")
    _collected(services, clock() - timedelta(hours=2), **later)

    matched, _outcome = _matched(services, clock, make_client())

    assert matched == {sighted}


def test_suggestions_leave_out_what_the_employer_has_dropped(hosted, make_client, sighted, monkeypatch) -> None:
    services, _mailer, clock = hosted
    monkeypatch.setenv(SETTING, "180")
    _collected(services, clock() - timedelta(hours=2))
    with services.database.session_factory.begin() as db:
        db.get(HostedJob, sighted).last_seen_at = clock()
    client = make_client()
    user_id = uuid.UUID(signup(client, "dropped@example.com"))
    with services.database.session_factory.begin() as db:
        preferences = db.get(UserPreference, user_id)
        preferences.role_ids = ["software_engineering"]
        preferences.preferred_locations = ["New York, NY"]
        preferences.internship_season = "Any season"

    groups = client.get("/api/company-recommendations").json()["groups"]

    assert [entry for group in groups for entry in group["companies"]] == []


def test_the_catch_up_email_stays_at_ninety_days(hosted, make_client, postings, monkeypatch) -> None:
    services, _mailer, clock = hosted
    monkeypatch.setenv(SETTING, "180")
    client = make_client()
    user_id = uuid.UUID(signup(client, "digest@example.com"))
    with services.database.session_factory.begin() as db:
        db.get(User, user_id).email_verified_at = clock()
        preferences = db.get(UserPreference, user_id)
        preferences.role_ids = ["software_engineering"]
        preferences.preferred_locations = ["New York, NY"]
        preferences.internship_season = "Any season"
        for key in ("recent", "listed"):
            job = db.get(HostedJob, postings[key])
            job.last_seen_at = clock()

    response = client.put("/api/watchlist", json={"companies": [{"company_id": "stripe", "paused": False}]})
    assert response.status_code == 200, response.text

    with services.database.session_factory() as db:
        shown = set(db.scalars(select(UserJobMatch.job_id).where(UserJobMatch.user_id == user_id)))
        queued = set(db.scalars(
            select(UserJobMatch.job_id).join(
                HostedNotificationItem, HostedNotificationItem.user_job_match_id == UserJobMatch.id
            ).where(UserJobMatch.user_id == user_id)
        ))
    assert shown == {postings["recent"], postings["listed"]}
    assert queued == {postings["recent"]}


def test_the_client_is_told_the_window(hosted, make_client, monkeypatch) -> None:
    client = make_client()
    monkeypatch.delenv(SETTING, raising=False)
    assert client.get("/api/taxonomy").json()["listed_window_days"] is None
    monkeypatch.setenv(SETTING, "180")
    assert client.get("/api/taxonomy").json()["listed_window_days"] == 180


def _watcher(services, clock, client, email="already@example.com", **preference):
    """Someone who started watching while no window was set."""

    user_id = uuid.UUID(signup(client, email))
    with services.database.session_factory.begin() as db:
        preferences = db.get(UserPreference, user_id)
        preferences.role_ids = ["software_engineering"]
        preferences.preferred_locations = ["New York, NY"]
        preferences.internship_season = "Any season"
        for name, value in preference.items():
            setattr(preferences, name, value)
        db.add(UserCompanyWatch(user_id=user_id, company_id="stripe", paused=False,
                                created_at=clock(), updated_at=clock()))
    with services.database.session_factory.begin() as db:
        reconcile_user(db, user_id, now=clock())
    return user_id


def _rows(services, user_id):
    with services.database.session_factory() as db:
        return {m.job_id: (m.matched_at, m.saved_at, m.dismissed_at, m.no_longer_matches_at, m.updated_at)
                for m in db.scalars(select(UserJobMatch).where(UserJobMatch.user_id == user_id))}


def _admit(services, clock, user_id):
    with services.database.session_factory.begin() as db:
        return admit_listed_openings(db, user_id, now=clock())


def test_existing_watchers_get_the_older_openings_once_and_nothing_else_changes(
    hosted, make_client, postings, monkeypatch
) -> None:
    services, _mailer, clock = hosted
    monkeypatch.delenv(SETTING, raising=False)
    user_id = _watcher(services, clock, make_client())
    with services.database.session_factory.begin() as db:
        match = db.scalar(select(UserJobMatch).where(UserJobMatch.user_id == user_id))
        match.saved_at = match.dismissed_at = clock()
    before = _rows(services, user_id)
    assert set(before) == {postings["recent"]}

    monkeypatch.setenv(SETTING, "180")
    clock.advance(hours=1)
    assert len(_admit(services, clock, user_id)) == 1
    after = _rows(services, user_id)

    assert set(after) == {postings["recent"], postings["listed"]}
    assert after[postings["recent"]] == before[postings["recent"]]
    assert _admit(services, clock, user_id) == ()
    with services.database.session_factory() as db:
        assert list(db.scalars(select(HostedNotificationItem.id))) == []


@pytest.mark.parametrize(
    "window, preference",
    [(None, {}), ("180", {"include_recent_openings": False}), ("180", {"role_ids": ["data_science"]})],
    ids=["no-window", "recent-openings-off", "other-role"],
)
def test_nothing_is_added_without_the_window_or_the_persons_say(
    hosted, make_client, postings, monkeypatch, window, preference
) -> None:
    services, _mailer, clock = hosted
    monkeypatch.delenv(SETTING, raising=False)
    user_id = _watcher(services, clock, make_client(), **preference)
    before = _rows(services, user_id)
    if window:
        monkeypatch.setenv(SETTING, window)

    assert _admit(services, clock, user_id) == ()
    assert _rows(services, user_id) == before


def test_a_paused_company_and_a_dropped_posting_add_nothing(hosted, make_client, sighted, monkeypatch) -> None:
    services, _mailer, clock = hosted
    monkeypatch.delenv(SETTING, raising=False)
    user_id = _watcher(services, clock, make_client())
    monkeypatch.setenv(SETTING, "180")
    with services.database.session_factory.begin() as db:
        db.scalar(select(UserCompanyWatch).where(UserCompanyWatch.user_id == user_id)).paused = True
    assert _admit(services, clock, user_id) == ()

    with services.database.session_factory.begin() as db:
        db.scalar(select(UserCompanyWatch).where(UserCompanyWatch.user_id == user_id)).paused = False
    _collected(services, clock() - timedelta(hours=2))
    assert _admit(services, clock, user_id) == ()
    assert _rows(services, user_id) == {}


@pytest.mark.parametrize("apply", [False, True])
def test_the_one_time_run_reports_before_it_writes(hosted, make_client, postings, monkeypatch, apply) -> None:
    services, _mailer, clock = hosted
    monkeypatch.delenv(SETTING, raising=False)
    user_id = _watcher(services, clock, make_client())
    monkeypatch.setenv(SETTING, "180")

    report = admit_all(services.database, apply=apply, now=clock())

    assert (report["watchers"], report["watchers_gaining"], report["matches_added"]) == (1, 1, 1)
    assert report["notification_items_added"] == 0 and report["applied"] is apply
    assert len(_rows(services, user_id)) == (2 if apply else 1)


def test_an_older_match_the_employer_later_drops_is_marked_not_removed_and_comes_back(
    hosted, make_client, sighted, monkeypatch
) -> None:
    services, _mailer, clock = hosted
    monkeypatch.setenv(SETTING, "180")
    client = make_client()
    matched, _outcome = _matched(services, clock, client)
    assert matched == {sighted}

    def shown():
        [item] = client.get("/api/matches").json()["items"]
        return item["no_longer_listed"]

    assert shown() is False
    clock.advance(hours=1)
    _collected(services, clock())
    clock.advance(hours=2)
    _collected(services, clock())
    assert shown() is True

    # Listed again: the next collection that carries it moves the sighting on.
    with services.database.session_factory.begin() as db:
        job = db.get(HostedJob, sighted)
        job.last_seen_at = job.last_direct_seen_at = clock()
    assert shown() is False
    with services.database.session_factory() as db:
        assert db.scalar(select(UserJobMatch.no_longer_matches_at)) is None
