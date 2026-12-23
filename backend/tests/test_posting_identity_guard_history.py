"""A sent alert is matched to a row's history only inside one provider and tenant."""

from __future__ import annotations

import pytest
from app.hosted.models import HostedJob
from sqlalchemy import update

from tests import test_hosted_notification_guard as guard
from tests.test_hosted_notifications import (  # noqa: F401 - pytest fixtures
    clean_database,
    clock,
    database,
    notification_postgres_url,
)
from tests.test_posting_identity_foundation import (  # noqa: F401 - pytest fixture
    catalog,
)


# -- 4. Notification history is read inside its provider and tenant ----------


@pytest.mark.parametrize(
    "shown_when_sent",
    [
        pytest.param(
            "https://acme.wd5.myworkdayjobs.com/Acme/job/NY/Intern_R1",
            id="another-tenant",
        ),
        pytest.param("https://jobs.lever.co/acme/r1", id="another-provider"),
    ],
)
def test_history_from_another_scope_never_withholds_an_alert(
    database, catalog, clock, shown_when_sent: str
) -> None:
    """A row an earlier release overwrote: the alert showed another posting.

    The row then showed requisition R1 of another scope when its alert was
    sent. Its number alone must not verify what that alert said.
    """

    guard.add_user(database, clock)
    other = guard.twin_a(source_url=shown_when_sent)
    if "lever" in shown_when_sent:
        other["extra"] = {**other["extra"], "source_adapter": "lever"}
    guard.run(database, catalog, clock, [other], "a", mode=guard.MODE_ENFORCED)
    guard.mark_sent(database, clock)
    current = guard.twin_a()
    with database.session_factory.begin() as db:
        # The overwrite the deployed release performs under one watcher ID.
        db.execute(
            update(HostedJob).values(
                application_url=current["source_url"],
                source_metadata={
                    "source_type": "direct",
                    "adapter": "workday",
                    "requisition_id": "R1",
                },
            )
        )
    guard.run(database, catalog, clock, [current], "b", mode=guard.MODE_ENFORCED)

    result = guard.run(
        database, catalog, clock, [guard.twin_b()], "c", mode=guard.MODE_ENFORCED
    )

    assert ("twin-b", "pending", "pending") in guard.item_rows(database)
    assert result.notification_guard.counters["would_suppress"] == 0


def test_history_in_the_same_scope_still_withholds_a_repeat(
    database, catalog, clock
) -> None:
    guard.add_user(database, clock)
    guard.run(database, catalog, clock, [guard.twin_a()], "a", mode=guard.MODE_ENFORCED)
    guard.mark_sent(database, clock)

    result = guard.run(
        database, catalog, clock, [guard.twin_b()], "c", mode=guard.MODE_ENFORCED
    )

    assert result.notification_guard.counters["would_suppress"] == 1
