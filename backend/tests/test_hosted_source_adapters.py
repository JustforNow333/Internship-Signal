"""Which adapter names are stored, and which may prove two listings are one."""

from __future__ import annotations

import pytest

from app.hosted.job_mapper import safe_source_metadata
from app.hosted.notification_guard import PROOF_ADAPTERS, native_namespace
from watcher.sources.registry import DIRECT_ATS


@pytest.mark.parametrize("adapter", sorted(DIRECT_ATS))
def test_every_registered_direct_adapter_is_stored(adapter) -> None:
    metadata = safe_source_metadata({"source": "direct", "source_adapter": adapter})

    assert metadata["adapter"] == adapter


def test_an_unregistered_adapter_name_is_not_stored() -> None:
    metadata = safe_source_metadata({"source": "direct", "source_adapter": "made_up"})

    assert "adapter" not in metadata


def test_storing_a_name_grants_no_suppression_authority() -> None:
    """The guard's list is its own: registering or storing an adapter adds nothing."""

    proving = {
        adapter
        for adapter in DIRECT_ATS
        if native_namespace({"source_type": "direct", "adapter": adapter})
    }

    assert proving == PROOF_ADAPTERS == {
        "ashby", "greenhouse", "lever", "smartrecruiters", "workable", "workday",
    }
