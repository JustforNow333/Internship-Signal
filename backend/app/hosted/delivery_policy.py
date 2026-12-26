"""When a queued alert stops being worth sending.

Shared by the delivery worker and by the notification guard, which must not
count on an email the worker would no longer send.
"""

from datetime import datetime, timedelta

# A queued posting older than this is dropped instead of announced.
ALERT_MAX_AGE = timedelta(days=14)
# A batch this far past due has been held back: before sending, its postings
# are checked against the latest collections and against the applied mark.
DELAYED_AFTER = timedelta(days=1)
# Room for scheduling: an email this long after its frequency's window is late.
ON_TIME_WITHIN = timedelta(minutes=30)
# A batch this far past due may share one email with the user's other batches.
COMBINE_AFTER = timedelta(hours=3)
# Marks a batch set aside because its postings' role family is switched off.
SUSPENDED_CODE = "family_suspended"
# Results after which the provider may still have accepted the email. Only the
# same key with the same content can then be sent without delivering twice.
ANSWER_LOST_CODES = frozenset(
    {"resend_server_error", "resend_request_timeout", "resend_idempotency_in_progress"}
)
# Resend answers a repeated key from the first request for 24 hours. After
# this, an email whose answer was lost is not sent again.
KEY_REMEMBERED_FOR = timedelta(hours=23)
# A used-up provider quota: the message waits for it instead of failing.
QUOTA_ERROR_CODES = frozenset(
    {"resend_daily_quota_exceeded", "resend_monthly_quota_exceeded"}
)


def waited(due_at: datetime, last_error_code: str | None, now: datetime) -> bool:
    """Whether an email is going out later than it was meant to: the provider
    refused it for quota, or it is ``COMBINE_AFTER`` past due."""

    return last_error_code in QUOTA_ERROR_CODES or now - due_at >= COMBINE_AFTER


def put_off(
    due_at: datetime, next_attempt_at: datetime, last_error_code: str | None, now: datetime
) -> bool:
    """Whether a batch was put off at all, so that an applied posting is left
    out of it. A later error replaces the quota marker; the moved attempt time
    remains."""

    return next_attempt_at > due_at or waited(due_at, last_error_code, now)


def outlived_its_window(created_at: datetime, window: timedelta, now: datetime) -> bool:
    """Whether a queued posting is older than its frequency ever makes one.

    Unlike ``put_off`` this needs no mark on the batch, so it also covers a
    batch held by the daily limit or an outage, and a posting moved between
    batches.
    """

    return now - created_at > window + ON_TIME_WITHIN
