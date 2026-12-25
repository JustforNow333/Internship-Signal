"""Production monitoring that runs on its own schedule, not inside any session.

``checks`` reads the database, ``platform`` optionally reads the hosting
provider, ``incidents`` turns findings into deduplicated notifications, and
``python -m app.hosted.monitoring`` ties them together.
"""
