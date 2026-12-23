"""The post-import audit credits a guard-withheld alert whatever happens next.

The audit runs right after the import commits and reads current state. A user can
pause alerts, dismiss the match, or the job can close between the commit and that
read. The guard's withholding is a fact the import recorded, so the audit must
count it under ``new_opening_guard_suppressed`` and never under
``new_opening_suppressed`` (or, worse, ``new_opening_missing_notification``),
while every other classification stays exactly as it was.
"""

from __future__ import annotations

import dataclasses

import pytest
from app.hosted import import_audit
from app.hosted.import_audit import collect_import_audit, format_audit_lines
from app.hosted.models import (
    HostedJob,
    HostedNotificationItem,
    User,
    UserJobMatch,
    UserPreference,
)
from sqlalchemy import event, func, select

from tests.test_hosted_notification_guard import (  # noqa: F401 - helpers and fixtures
    MODE_ENFORCED,
    MODE_SHADOW,
    add_user,
    catalog,
    item_rows,
    mark_sent,
    run,
    twin_a,
    twin_b,
)
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    clean_database,
    clock,
    database,
    notification_postgres_url,
)


def _withheld(database, catalog, clock):
    """An enforced import whose only new alert (twin-b) the guard withheld."""

    user_id = add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    mark_sent(database, clock)
    result = run(database, catalog, clock, [twin_b()], "b", mode=MODE_ENFORCED)
    assert len(result.notification_guard_suppressed_match_ids) == 1
    assert item_rows(database) == [("twin-a", "sent", "sent")]
    return user_id, result


def _twin_b_match(db) -> UserJobMatch:
    return db.scalar(
        select(UserJobMatch)
        .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
        .where(HostedJob.watcher_job_id.like("%"))
        .order_by(HostedJob.created_at.desc())
        .limit(1)
    )


def _pause(db, user_id, now) -> None:
    db.get(UserPreference, user_id).globally_paused = True


def _frequency_paused(db, user_id, now) -> None:
    db.get(UserPreference, user_id).alert_frequency = "paused"


def _dismiss(db, user_id, now) -> None:
    _twin_b_match(db).dismissed_at = now


def _no_longer_matches(db, user_id, now) -> None:
    _twin_b_match(db).no_longer_matches_at = now


def _close_job(db, user_id, now) -> None:
    db.get(HostedJob, _twin_b_match(db).job_id).is_open = False


def _deactivate_user(db, user_id, now) -> None:
    db.get(User, user_id).is_active = False


def _unverify_email(db, user_id, now) -> None:
    db.get(User, user_id).email_verified_at = None


CHANGES = {
    "pause": _pause,
    "frequency_paused": _frequency_paused,
    "dismiss": _dismiss,
    "no_longer_matches": _no_longer_matches,
    "job_closed": _close_job,
    "user_inactive": _deactivate_user,
    "email_unverified": _unverify_email,
}


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_a_guard_withheld_alert_is_credited_after_the_match_becomes_ineligible(
    change, database, catalog, clock
) -> None:
    user_id, result = _withheld(database, catalog, clock)
    with database.session_factory.begin() as db:
        CHANGES[change](db, user_id, clock())

    audit = collect_import_audit(database, result)
    rendered = " ".join(format_audit_lines(audit))

    assert audit.new_opening_guard_suppressed == 1
    assert audit.new_opening_suppressed == 0
    assert audit.new_opening_missing_notification == 0
    assert audit.new_opening_matches == 1
    assert audit.notification_eligible_matches == 0  # eligibility is still measured as it is now
    assert not audit.needs_attention
    assert "new_opening_guard_suppressed=1" in rendered
    assert "new_opening_suppressed=0" in rendered


def test_an_eligible_guard_withheld_alert_is_still_credited_and_counted_eligible(
    database, catalog, clock
) -> None:
    _, result = _withheld(database, catalog, clock)

    audit = collect_import_audit(database, result)

    assert audit.new_opening_guard_suppressed == 1
    assert audit.notification_eligible_matches == 1
    assert audit.new_opening_suppressed == audit.new_opening_missing_notification == 0


def test_the_credit_does_not_depend_on_the_state_the_audit_happens_to_read(
    database, catalog, clock
) -> None:
    """Pausing, then resuming, changes nothing about what the import did."""

    user_id, result = _withheld(database, catalog, clock)
    seen = []
    for paused in (True, False, True):
        with database.session_factory.begin() as db:
            db.get(UserPreference, user_id).globally_paused = paused
        audit = collect_import_audit(database, result)
        seen.append(
            (
                audit.new_opening_guard_suppressed,
                audit.new_opening_suppressed,
                audit.new_opening_missing_notification,
            )
        )
    assert seen == [(1, 0, 0)] * 3


def test_a_change_racing_the_audits_own_eligibility_read_cannot_double_count(
    database, catalog, clock, monkeypatch
) -> None:
    """Whichever way the eligibility test falls, the alert is counted exactly once."""

    _, result = _withheld(database, catalog, clock)
    for answer in (True, False):
        monkeypatch.setattr(import_audit, "_notification_eligible", lambda row, a=answer: a)
        audit = collect_import_audit(database, result)
        assert (
            audit.new_opening_guard_suppressed,
            audit.new_opening_suppressed,
            audit.new_opening_missing_notification,
        ) == (1, 0, 0)


def test_a_pause_committed_by_another_session_during_the_audit_read_is_credited(
    database, catalog, clock
) -> None:
    """A real concurrent write, not a stubbed eligibility answer."""

    user_id, result = _withheld(database, catalog, clock)
    fired: list[bool] = []

    def pause_before_the_match_read(conn, cursor, statement, parameters, context, executemany):
        if not fired and "no_longer_matches_at" in statement and "hosted_user_job_matches" in statement:
            fired.append(True)
            with database.session_factory.begin() as other:
                other.get(UserPreference, user_id).globally_paused = True

    event.listen(database.engine, "before_cursor_execute", pause_before_the_match_read)
    try:
        audit = collect_import_audit(database, result)
    finally:
        event.remove(database.engine, "before_cursor_execute", pause_before_the_match_read)

    assert fired == [True]
    assert (
        audit.new_opening_guard_suppressed,
        audit.new_opening_suppressed,
        audit.new_opening_missing_notification,
        audit.notification_eligible_matches,
    ) == (1, 0, 0, 0)


def test_an_ineligible_withheld_id_that_also_has_an_item_is_suppressed_not_credited(
    database, catalog, clock
) -> None:
    """Item present and ID recorded, but the recipient is paused."""

    user_id = add_user(database, clock)
    result = run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    with database.session_factory.begin() as db:
        db.get(UserPreference, user_id).globally_paused = True
    claimed = dataclasses.replace(
        result, notification_guard_suppressed_match_ids=result.new_opening_match_ids
    )

    audit = collect_import_audit(database, claimed)

    assert audit.notification_items_present == 1
    assert audit.new_opening_guard_suppressed == 0
    assert audit.new_opening_suppressed == 1
    assert audit.new_opening_missing_notification == 0


def test_an_ineligible_new_opening_the_guard_did_not_withhold_is_still_suppressed(
    database, catalog, clock
) -> None:
    """Existing classification: nothing credited to the guard that it did not do."""

    user_id = add_user(database, clock)
    with database.session_factory.begin() as db:
        db.get(UserPreference, user_id).globally_paused = True
    result = run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)

    audit = collect_import_audit(database, result)

    assert result.notification_guard_suppressed_match_ids == ()
    assert audit.new_opening_matches == 1
    assert audit.new_opening_suppressed == 1
    assert audit.new_opening_guard_suppressed == 0
    assert audit.new_opening_missing_notification == 0


def test_a_new_opening_that_became_ineligible_after_a_normal_alert_is_still_suppressed(
    database, catalog, clock
) -> None:
    user_id = add_user(database, clock)
    result = run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    with database.session_factory.begin() as db:
        db.get(UserPreference, user_id).globally_paused = True

    audit = collect_import_audit(database, result)

    assert audit.new_opening_suppressed == 1
    assert audit.new_opening_guard_suppressed == 0
    assert audit.new_opening_missing_notification == 0


def test_an_eligible_alert_that_went_missing_for_another_reason_is_still_flagged(
    database, catalog, clock
) -> None:
    add_user(database, clock)
    result = run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    with database.session_factory.begin() as db:
        for item in db.scalars(select(HostedNotificationItem)):
            db.delete(item)

    audit = collect_import_audit(database, result)

    assert audit.new_opening_missing_notification == 1
    assert audit.new_opening_guard_suppressed == 0
    assert audit.new_opening_suppressed == 0
    assert audit.notification_eligible_matches == 1
    assert audit.needs_attention


def test_a_withheld_id_that_has_an_item_is_not_credited_to_the_guard(
    database, catalog, clock
) -> None:
    """The credit is for a new opening with no item, exactly as before."""

    add_user(database, clock)
    result = run(database, catalog, clock, [twin_a()], "a", mode=MODE_ENFORCED)
    claimed = dataclasses.replace(
        result, notification_guard_suppressed_match_ids=result.new_opening_match_ids
    )

    audit = collect_import_audit(database, claimed)

    assert audit.notification_items_present == 1
    assert audit.new_opening_guard_suppressed == 0
    assert audit.new_opening_suppressed == 0
    assert audit.new_opening_missing_notification == 0


def test_a_withheld_id_that_is_not_a_new_opening_of_this_import_is_not_counted(
    database, catalog, clock
) -> None:
    _, result = _withheld(database, catalog, clock)
    elsewhere = dataclasses.replace(result, new_opening_match_ids=())

    audit = collect_import_audit(database, elsewhere)

    assert audit.new_opening_matches == 0
    assert audit.new_opening_guard_suppressed == 0
    assert audit.new_opening_suppressed == 0
    assert audit.new_opening_missing_notification == 0


def test_shadow_mode_never_reports_a_guard_withholding(database, catalog, clock) -> None:
    user_id = add_user(database, clock)
    run(database, catalog, clock, [twin_a()], "a", mode=MODE_SHADOW)
    mark_sent(database, clock)
    result = run(database, catalog, clock, [twin_b()], "b", mode=MODE_SHADOW)
    with database.session_factory.begin() as db:
        db.get(UserPreference, user_id).globally_paused = True

    audit = collect_import_audit(database, result)

    assert result.notification_guard_suppressed_match_ids == ()
    assert audit.new_opening_guard_suppressed == 0
    assert audit.new_opening_suppressed == 1  # the alert was queued, then the user paused
    assert audit.new_opening_missing_notification == 0


def test_the_audit_still_writes_nothing(database, catalog, clock) -> None:
    user_id, result = _withheld(database, catalog, clock)
    with database.session_factory.begin() as db:
        db.get(UserPreference, user_id).globally_paused = True
    with database.session_factory() as db:
        before = (
            db.scalar(select(func.count()).select_from(HostedNotificationItem)),
            db.scalar(select(func.count()).select_from(UserJobMatch)),
        )

    collect_import_audit(database, result)

    with database.session_factory() as db:
        after = (
            db.scalar(select(func.count()).select_from(HostedNotificationItem)),
            db.scalar(select(func.count()).select_from(UserJobMatch)),
        )
    assert after == before
