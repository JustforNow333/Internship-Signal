"""Retention, employers and jobs, notification and system figures.

These need ``HOSTED_TEST_DATABASE_URL`` and skip without it. The ``beta``
accounts and dates are described in ``test_hosted_admin``.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.hosted.models import (
    HostedAnalyticsEvent,
    HostedJob,
    HostedJobImportRun,
    HostedNotificationAttempt,
    HostedNotificationBatch,
    HostedNotificationItem,
    HostedSourceObservation,
    UnsupportedCompanyRequest,
    UserCompanyWatch,
    UserJobMatch,
)
from tests.test_hosted_admin import (  # noqa: F401
    NOW,
    add_event,
    beta,
    get,
    owner,
    recorded,
    registered,
    utc,
    watched,
)
from tests.test_hosted_analytics import account, matched, report, switch_on
from tests.test_hosted_match_reconciliation import (  # noqa: F401 - pytest fixtures
    catalog,
    clean_match_database,
    hosted,
    make_client,
    match_postgres_url,
)

VIEWS = ("retention", "content", "notifications", "system")


def session(beta_):
    return beta_["services"].database.session_factory.begin()


def student_match(db, beta_) -> UserJobMatch:
    return db.scalar(select(UserJobMatch).where(UserJobMatch.user_id == beta_["student"]))


# --- retention ------------------------------------------------------------


def test_retention_counts_only_those_who_had_the_time(beta) -> None:
    result = get(beta["client"], "/api/admin/retention", range="7d")

    # The older account's day 1 was before recording began; the student's day 7
    # is still ahead.
    assert result["days"] == [
        {"day": 1, "returned": 0, "eligible": 1},
        {"day": 7, "returned": 0, "eligible": 1},
        {"day": 30, "returned": 0, "eligible": 0},
    ]
    older, student = result["cohorts"]
    assert (older["starting"], older["accounts"]) == ("2026-07-13", 1)
    assert older["weeks"][0] == {"week": 1, "active": 0, "eligible": 0}
    assert older["weeks"][1] == {"week": 2, "active": 1, "eligible": 1}
    assert older["weeks"][2] == {"week": 3, "active": 0, "eligible": 0}
    assert (student["starting"], student["weeks"][0]["eligible"]) == ("2026-07-27", 0)
    assert result["returned_after_signup_day"] == {"count": 1, "eligible": 1}
    assert result["matched_never_engaged"] == {"count": 0, "eligible": 0}
    assert result["once_never_returned"] == {"count": 0, "eligible": 0}


def test_waiting_times_and_conversion(beta) -> None:
    result = get(beta["client"], "/api/admin/retention", range="7d")

    first_match = result["time_to_first_match"]
    assert [bucket["count"] for bucket in first_match["buckets"]] == [0, 0, 1, 0, 1]
    assert first_match["accounts"] == 2 and first_match["median_seconds"] == 47 * 3600
    assert result["time_to_first_interaction"]["accounts"] == 1
    assert [b["count"] for b in result["time_to_first_interaction"]["buckets"]] == [0, 0, 1, 0, 0]
    assert result["conversion"] == {
        "recorded": True,
        "viewed": 1,
        "viewed_then_clicked": 1,
        "clicked_without_view": 0,
        "active_users": 2,
        "saved_or_applied": 0,
    }


def test_quiet_accounts_are_counted_once_they_could_have_returned(beta, make_client) -> None:
    services, clock = beta["services"], beta["clock"]
    clock.value = utc(7, 22)
    _client, quiet = account(services, make_client, "quiet@example.com")
    add_event(services, quiet, "visit", utc(7, 22))
    clock.value = NOW
    with session(beta) as db:
        job_id = student_match(db, beta).job_id
        db.add(
            UserJobMatch(
                user_id=quiet,
                job_id=job_id,
                matched_at=utc(7, 22),
                created_at=utc(7, 22),
                updated_at=utc(7, 22),
                **_match_defaults(db, beta),
            )
        )

    result = get(beta["client"], "/api/admin/retention", range="7d")

    assert result["once_never_returned"] == {"count": 1, "eligible": 1}
    assert result["matched_never_engaged"] == {"count": 1, "eligible": 1}
    assert result["returned_after_signup_day"] == {"count": 1, "eligible": 2}
    assert result["days"][0] == {"day": 1, "returned": 0, "eligible": 2}


def _match_defaults(db, beta_) -> dict:
    """Any further columns a match needs, copied from the student's."""

    existing = student_match(db, beta_)
    skip = {
        "id", "user_id", "job_id", "matched_at", "created_at", "updated_at",
        "saved_at", "dismissed_at", "applied_at", "no_longer_matches_at",
    }
    return {
        column.key: getattr(existing, column.key)
        for column in UserJobMatch.__table__.columns
        if column.key not in skip and getattr(existing, column.key) is not None
    }


def test_lifetime_figures_skip_accounts_not_watched_from_registration(
    hosted, make_client
) -> None:
    services, client, student, _code, _student_client = watched(hosted, make_client)
    registered(services, student, utc(8, 1, 13))  # 09:00 in New York
    recorded(services, (utc(8, 1, 22), None))  # recording from 18:00

    result = get(client, "/api/admin/retention")

    assert result["returned_after_signup_day"] == {"count": 0, "eligible": 0}
    assert result["time_to_first_interaction"]["accounts"] == 0
    assert result["days"][0] == {"day": 1, "returned": 0, "eligible": 1}  # August 2


def test_days_and_weeks_with_recording_off_are_not_counted(hosted, make_client) -> None:
    services, client, student, _code, _student_client = watched(hosted, make_client)
    registered(services, student, utc(7, 2))
    recorded(services, (utc(7, 1), utc(7, 7)), (utc(7, 20), None))

    result = get(client, "/api/admin/retention")

    # Day 7 is July 9, with recording off.
    assert [day["eligible"] for day in result["days"]] == [1, 0, 1]
    [cohort] = result["cohorts"]
    assert [week["eligible"] for week in cohort["weeks"][:5]] == [0, 0, 0, 1, 0]
    assert result["returned_after_signup_day"]["eligible"] == 0


def test_a_click_counts_for_a_view_only_when_it_follows_it(beta) -> None:
    with session(beta) as db:
        job_id = student_match(db, beta).job_id
        for user, event_type, at in (
            # Clicked on the card first, opened the posting afterwards.
            ("older", "apply_clicked", utc(8, 3, 10)),
            ("older", "job_viewed", utc(8, 3, 11)),
        ):
            db.add(
                HostedAnalyticsEvent(
                    user_id=beta[user], event_type=event_type, occurred_at=at, job_id=job_id
                )
            )

    conversion = get(beta["client"], "/api/admin/retention", range="7d")["conversion"]

    assert conversion["viewed"] == 2
    assert conversion["viewed_then_clicked"] == 1  # the student's
    assert conversion["clicked_without_view"] == 1


def test_an_unwatched_range_claims_no_zero(hosted, make_client) -> None:
    services, client, _student, _code, _student_client = watched(hosted, make_client)
    recorded(services, (utc(8, 2), None))

    def figures():
        conversion = get(client, "/api/admin/retention", range="7d")["conversion"]
        pauses = get(client, "/api/admin/notifications", range="7d")["pauses_in_range"]
        return conversion["viewed"], conversion["clicked_without_view"], pauses

    assert figures() == (None, None, None)
    recorded(services, (utc(7, 1), None))
    assert figures() == (0, 0, 0)


# --- employers and jobs ---------------------------------------------------


def _source(db, key, name, *, succeeded=True, kind="direct", run=None, at=None,
            rows=3, partial=False) -> None:
    db.add(
        HostedSourceObservation(
            import_run_id=run,
            source_key=key,
            source_kind=kind,
            company_name=name,
            adapter="workday",
            observed_at=at or utc(8, 3, 10, 35),
            attempted=True,
            succeeded=succeeded,
            complete=succeeded and not partial,
            incomplete=partial or not succeeded,
            rows_returned=rows if succeeded else None,
        )
    )


def test_no_one_is_called_unengaged_for_time_nobody_watched(hosted, make_client) -> None:
    services, _mailer, clock = hosted
    switch_on(services)
    services.settings = replace(
        services.settings, owner_session_max_age_seconds=60 * 24 * 60 * 60
    )
    client, _owner_id = owner(services, make_client)
    student, student_id = account(services, make_client)
    assert report(student, services, type="visit").status_code == 204
    matched(services, clock, student, student_id)
    services.settings = replace(services.settings, analytics_enabled=False)
    recorded(services, (NOW - timedelta(days=1), clock()))
    clock.advance(days=3)

    result = get(client, "/api/admin/retention")

    assert result["matched_never_engaged"] == {"count": 0, "eligible": 0}


def _run(db) -> uuid.UUID:
    run = HostedJobImportRun(
        source_fingerprint=uuid.uuid4().hex * 2,
        source_identifier="snapshot-test.json.gz",
        source_type="hosted_collection",
        started_at=utc(8, 3, 10, 30),
        completed_at=utc(8, 3, 10, 40),
        status="succeeded",
        jobs_received=5,
        jobs_inserted=1,
        matches_created=1,
    )
    db.add(run)
    db.flush()
    return run.id


def _collected(db) -> uuid.UUID:
    run = _run(db)
    _source(db, "company:stripe:direct:workday", "Stripe", run=run)
    _source(db, "company:capitalone:direct:workday", "Capital One", succeeded=False, run=run)
    _source(db, "github:feed", None, kind="github_feed", run=run)
    return run


def test_employers_and_requests(beta) -> None:
    with session(beta) as db:
        _collected(db)
        db.add(UserCompanyWatch(user_id=beta["older"], company_id="capital-one", paused=True))
        for user, name in ((beta["student"], "Acme "), (beta["older"], "acme")):
            db.add(UnsupportedCompanyRequest(user_id=user, company_name=name, status="received"))
        db.add(
            UnsupportedCompanyRequest(
                user_id=beta["owner"], company_name="Owner Only Ltd", status="received"
            )
        )

    result = get(beta["client"], "/api/admin/content", range="7d")

    assert result["followed"] == [
        {"company": "Capital One", "followers": 1, "paused": 1},
        {"company": "Stripe", "followers": 1, "paused": 0},
    ]
    assert result["weak_coverage"] == [
        {"company": "Capital One", "followers": 1, "coverage": "delayed"}
    ]
    assert result["no_matches"] == [
        {"company": "Capital One", "followers": 1, "without_match": 1}
    ]
    assert result["activity"] == [
        {
            "company": "Stripe",
            "matches": 1,
            "users_matched": 1,
            "views": None,
            "clicks": None,
            "saved": None,
            "applied": None,
            "withheld": ["views", "clicks", "saved", "applied"],
        }
    ]
    assert [(r["company"].lower(), r["accounts"]) for r in result["requested"]] == [("acme", 2)]
    assert result["roles"] == {"items": [], "withheld": 1}


def test_employer_engagement_needs_two_accounts(beta) -> None:
    with session(beta) as db:
        job = db.scalar(select(HostedJob))
        # A second account views Stripe; one account alone views an employer
        # with no match, which gets no row at all.
        for company_id, job_id in ((job.company_id, job.id), ("capital-one", None)):
            db.add(
                HostedAnalyticsEvent(
                    user_id=beta["older"],
                    event_type="job_viewed",
                    occurred_at=utc(8, 3, 11),
                    job_id=job_id,
                    company_id=company_id,
                )
            )

    [row] = get(beta["client"], "/api/admin/content", range="7d")["activity"]

    assert (row["company"], row["views"], row["clicks"]) == ("Stripe", 2, None)
    assert row["withheld"] == ["clicks", "saved", "applied"]


def test_a_posting_only_one_account_reached_is_withheld(beta) -> None:
    client = beta["client"]
    first = get(client, "/api/admin/content", range="7d")["postings"]
    assert first["viewed"] == {"items": [], "withheld": 1}
    assert first["saved"] == {"items": [], "withheld": 0}
    assert "Software Engineering Intern" not in json.dumps(first)

    with session(beta) as db:
        job = db.scalar(select(HostedJob))
        db.add(
            HostedAnalyticsEvent(
                user_id=beta["older"],
                event_type="job_viewed",
                occurred_at=utc(8, 3, 11),
                job_id=job.id,
                company_id=job.company_id,
            )
        )
    second = get(client, "/api/admin/content", range="7d")["postings"]

    assert second["viewed"] == {
        "items": [
            {
                "title": "Software Engineering Intern",
                "company": "Stripe",
                "open": True,
                "accounts": 2,
            }
        ],
        "withheld": 0,
    }


def test_unrecorded_rankings_are_unavailable_rather_than_empty(hosted, make_client) -> None:
    services, _mailer, _clock = hosted
    client, _owner_id = owner(services, make_client)

    result = get(client, "/api/admin/content")

    assert result["postings"]["viewed"] is None and result["postings"]["clicked"] is None
    assert result["postings"]["saved"] == {"items": [], "withheld": 0}
    assert result["followed"] == [] and result["activity"] == []


# --- notifications --------------------------------------------------------


def _batch(db, user_id, status, **fields) -> HostedNotificationBatch:
    values = {
        "frequency": "daily",
        "kind": "import",
        "due_at": utc(8, 3, 10),
        "next_attempt_at": utc(8, 3, 10),
        "email_message_id": f"<{uuid.uuid4()}@test>",
        "updated_at": utc(8, 2),
    } | fields
    batch = HostedNotificationBatch(user_id=user_id, status=status, **values)
    db.add(batch)
    db.flush()
    return batch


def _delivery(beta_) -> None:
    with session(beta_) as db:
        run = _run(db)
        match = student_match(db, beta_)
        db.get(HostedJob, match.job_id).first_seen_at = utc(8, 3, 9, 40)
        sent = _batch(
            db,
            beta_["student"],
            "sent",
            send_started_at=utc(8, 3, 11, 40),
            sent_at=utc(8, 3, 11, 40),
        )
        db.add(
            HostedNotificationItem(
                batch_id=sent.id,
                user_job_match_id=match.id,
                source_import_run_id=run,
                status="sent",
                sent_at=utc(8, 3, 11, 40),
            )
        )
        _batch(db, beta_["older"], "pending")
        failed = _batch(db, beta_["older"], "permanent_failed", send_started_at=utc(8, 2))
        db.add(
            HostedNotificationAttempt(
                batch_id=failed.id,
                attempt_number=1,
                started_at=utc(8, 2),
                completed_at=utc(8, 2),
                outcome="permanent_failure",
                error_code="rejected",
            )
        )
        _batch(db, beta_["older"], "cancelled", cancelled_at=utc(8, 1))
        _batch(db, beta_["owner"], "pending")


def test_notification_figures(beta) -> None:
    _delivery(beta)

    result = get(beta["client"], "/api/admin/notifications", range="7d")

    assert result["emails"] == {
        "queued_now": 1,
        "accepted": 1,
        "failed": 1,
        "uncertain": 0,
        "cancelled": 1,
    }
    assert result["accepted_by_kind"] == {"openings": 1, "catch_up": 0}
    assert (result["jobs_in_accepted_emails"], result["recipients"]) == (1, 1)
    assert result["frequencies"] == {"as_detected": 2}
    assert result["paused_now"] == {"paused": 0, "global_pause": 0, "frequency_off": 0}
    assert result["pauses_in_range"] == 0
    assert result["location_alerts"] == {"released": 0, "held_now": 0}
    assert result["latency"] == [
        {"frequency": "daily", "items": 1, "median_seconds": 7200, "p90_seconds": 7200}
    ]
    assert result["queue"] == {"waiting": 0, "due": 1, "oldest_due_minutes": 120}
    assert result["failures"] == [
        {"outcome": "permanent_failure", "error_code": "rejected", "attempts": 1}
    ]
    assert "Email opens" in result["unavailable"]

    rows = get(beta["client"], "/api/admin/users", range="7d", sort="emails_sent")["items"]
    assert [row["emails_sent"] for row in rows] == [1, 0]
    detail = get(beta["client"], f"/api/admin/users/{rows[0]['code']}")["notifications"]
    assert detail["by_status"] == {"sent": 1}
    assert detail["recent"] == [
        {"date": "2026-08-03", "status": "sent", "kind": "import", "frequency": "daily", "items": 1}
    ]
    overview = get(beta["client"], "/api/admin/overview", range="7d")
    assert overview["measures"]["emails_accepted"] == {"value": 1, "previous": 0}


# --- system health --------------------------------------------------------


def test_system_health_reports_the_recorded_collection(beta) -> None:
    with session(beta) as db:
        _collected(db)

    result = get(beta["client"], "/api/admin/system", range="7d")

    collections = result["collections"]
    assert collections["last_success"] == "2026-08-03T10:40:00+00:00"
    assert collections["recent"][0]["minutes_after_slot"] == 13.0
    assert collections["recent"][0]["import_minutes"] == 10.0
    assert collections["daily"][-1] == {
        "date": "2026-08-03",
        "succeeded": 1,
        "failed": 0,
        "minutes": 23.0,
    }
    assert collections["daily"][0]["minutes"] is None
    assert result["sources"]["totals"] == {
        "complete": 2,
        "partial": 0,
        "failed": 1,
        "not_attempted": 0,
    }
    assert result["sources"]["by_adapter"] == [
        {"adapter": "workday", "complete": 2, "partial": 0, "failed": 1, "not_attempted": 0}
    ]
    assert result["problems"]["total"] == 1
    problem = result["problems"]["items"][0]
    assert (problem["source"], problem["state"]) == ("Capital One", "failing")
    assert len(result["unavailable"]) == 2


def test_a_coverage_problem_says_when_the_source_was_last_read_in_full(beta) -> None:
    runs = (utc(7, 30, 10, 35), utc(8, 1, 10, 35), utc(8, 2, 10, 35), utc(8, 3, 10, 35))
    # One entry per run: the rows returned, "part" for a partial read, None for a failure.
    histories = {
        ("company:stripe:direct:workday", "Stripe"): (3, 3, "part", "part"),
        ("company:capitalone:direct:workday", "Capital One"): (3, None, None, None),
        ("company:figma:direct:workday", "Figma"): (None, None, None, None),
        # Empty reads that history contradicts are not a full read.
        ("company:datadog:direct:workday", "Datadog"): (5, 5, 0, 0),
    }
    with session(beta) as db:
        for position, at in enumerate(runs):
            run = _run(db)
            for (key, name), results in histories.items():
                result = results[position]
                _source(
                    db, key, name, run=run, at=at,
                    succeeded=result is not None,
                    partial=result == "part",
                    rows=2 if result == "part" else result,
                )

    items = get(beta["client"], "/api/admin/system")["problems"]["items"]

    assert {item["source"]: (item["state"], item["last_full"]) for item in items} == {
        "Stripe": ("partial", "2026-08-01T10:35:00+00:00"),
        "Capital One": ("failing", "2026-07-30T10:35:00+00:00"),
        "Figma": ("failing", None),
        "Datadog": ("suspect_empty", "2026-08-01T10:35:00+00:00"),
    }
    # Longest without a full read first, partial reads after the rest.
    assert [item["source"] for item in items] == ["Figma", "Capital One", "Datadog", "Stripe"]


def test_an_empty_system_says_so(hosted, make_client) -> None:
    services, _mailer, _clock = hosted
    client, _owner_id = owner(services, make_client)

    result = get(client, "/api/admin/system")

    assert result["collections"]["last_success"] is None
    assert result["collections"]["recent"] == [] and result["problems"]["total"] == 0
    assert result["queue"] == {"waiting": 0, "due": 0, "oldest_due_minutes": None}


def test_the_empty_views_answer(hosted, make_client) -> None:
    services, _mailer, _clock = hosted
    client, _owner_id = owner(services, make_client)

    for view in VIEWS:
        for span in ("today", "90d"):
            get(client, f"/api/admin/{view}", range=span)


@pytest.mark.parametrize("view", VIEWS)
def test_no_insight_identifies_anyone(beta, view) -> None:
    _delivery(beta)
    with session(beta) as db:
        _collected(db)

    text = json.dumps(
        get(beta["client"], f"/api/admin/{view}", range="30d", include_test=True)
    )

    assert "@" not in text
    for name in ("student", "older", "owner"):
        assert str(beta[name]) not in text


def test_an_address_typed_into_a_request_is_not_shown(beta) -> None:
    with session(beta) as db:
        db.add(
            UnsupportedCompanyRequest(
                user_id=beta["student"],
                company_name="Acme - tell me at invented.person@example.com please",
            )
        )

    result = get(beta["client"], "/api/admin/content")

    assert "@" not in json.dumps(result)
    assert "Acme - tell me at [address removed] please" in [
        row["company"] for row in result["requested"]
    ]
