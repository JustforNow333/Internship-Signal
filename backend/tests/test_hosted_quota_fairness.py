"""The daily limit does not let newer alerts overtake older ones for ever."""

from __future__ import annotations

from test_hosted_notifications import (  # noqa: F401 - fixtures and helpers
    RecordingTransport,
    _one_user,
    catalog,
    clean_database,
    clock,
    database,
    final_job,
    import_jobs,
    notification_postgres_url,
    worker,
)


def test_nobody_is_starved_while_demand_stays_above_the_limit(database, catalog, clock):
    transport = RecordingTransport()
    capped = worker(database, clock, transport, daily_send_limit=3)
    users = [f"user{index}@example.com" for index in range(5)]
    for email in users:
        _one_user(database, clock, email)
    jobs, received = [], {email: [] for email in users}
    # A new posting for all five users every day, against three emails a day.
    for day, marker in zip(range(8), "abcdef12"):
        jobs.append(final_job(day + 1))
        import_jobs(database, catalog, clock, jobs, marker)
        before = len(transport.messages)
        clock.advance(minutes=30)
        for _pass in range(3):
            capped.run()
        sent = transport.messages[before:]
        assert len(sent) == 3, (day, [message.recipient for message in sent])
        for message in sent:
            received[message.recipient].append(
                (day, {int(part.split()[0]) for part in message.text.split("Engineer Intern ")[1:]})
            )
        clock.advance(hours=23, minutes=30)
    for email, emails in received.items():
        days = [day for day, _numbers in emails]
        assert days[0] <= 1 and max(b - a for a, b in zip(days, days[1:])) <= 2, (email, days)
        # Nothing is skipped: what one email leaves out, the next one carries.
        seen = set().union(*(numbers for _day, numbers in emails))
        assert seen == set(range(1, max(seen) + 1)) and max(seen) >= 7, (email, emails)


def test_one_users_older_alerts_travel_before_their_newer_ones(database, catalog, clock):
    _one_user(database, clock, "busy@example.com")
    transport = RecordingTransport()
    capped = worker(database, clock, transport, daily_send_limit=10)  # one email a day each
    import_jobs(database, catalog, clock, [final_job(1)], "a")
    assert capped.run().sent == 1
    jobs = [final_job(1)]
    for index, marker in zip(range(2, 6), "bcde"):
        clock.advance(hours=1)
        jobs.append(final_job(index))
        import_jobs(database, catalog, clock, jobs, marker)
        assert capped.run().sent == 0  # this user has had today's email
    clock.advance(days=1)

    assert capped.run().sent == 1

    body = transport.messages[-1].text
    assert all(f"Intern {index}" in body for index in range(2, 6)), body
    assert capped.run().claimed == 0
