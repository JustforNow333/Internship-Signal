"""Store rows by ``watcher_job_id`` alone, as releases before row ownership did.

Rows written that way exist in production, and the identity diagnostics and the
notification guard still have to read them correctly. The importer itself no
longer produces them, so tests of that handling recreate the old keying here.
"""

from __future__ import annotations

import pytest
from app.hosted import job_import


@pytest.fixture
def legacy_keying(monkeypatch) -> None:
    monkeypatch.setattr(job_import, "load_rows", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(job_import, "compare", lambda *_args: job_import.SAME)
