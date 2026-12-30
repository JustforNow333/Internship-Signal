"""A board that changes while it is being read still says what it listed.

Each case reproduces a failure from the collector's logs of 2026-12-28/29,
where every posting read was thrown away. The postings are now published as an
incomplete result, which never retires anything and never counts as a full
list. A read that shows a broken or contradictory posting still fails.
"""

from __future__ import annotations

import copy
from http.client import IncompleteRead

import pytest

from watcher.collection import CollectionStats, collect_rows
from watcher.config import WatcherConfig
from watcher.sources import transport
from watcher.sources.bechtel import PAGE_SIZE as BECHTEL_PAGE
from watcher.sources.contracts import SourceFetchError, SourceSchemaError
from watcher.sources.ibm import IbmSource
from watcher.sources.successfactors import SuccessFactorsSource

import test_bechtel as bechtel
import test_dassault as dassault
import test_eightfold as eightfold
import test_ibm as ibm
import test_lam_research as lam
import test_successfactors as successfactors


def assert_partial(source, rows, count, reason="snapshot_unstable") -> None:
    diagnostics = source.last_health_diagnostics
    assert len(rows) == count
    assert len({row["source_url"] for row in rows}) == count
    assert diagnostics.succeeded is True
    assert diagnostics.complete is False
    assert diagnostics.incomplete is True
    assert diagnostics.degraded is True
    assert diagnostics.retained_row_count == count
    assert reason in diagnostics.reason_codes


def test_bechtel_pages_that_repeat_a_posting_between_passes() -> None:
    records = bechtel.jobs(BECHTEL_PAGE + 2)
    clean = bechtel.snapshot(records)
    # The ordering shifts: the second page repeats a posting from the first.
    shifted = [
        bechtel.page(records[:BECHTEL_PAGE], len(records)),
        bechtel.page([records[0], records[BECHTEL_PAGE]], len(records)),
    ]
    source, _ = bechtel.source_for(clean + shifted + shifted)

    rows = source.fetch(bechtel.company())

    assert_partial(source, rows, BECHTEL_PAGE + 2)


def test_bechtel_with_a_conflicting_posting_still_fails() -> None:
    records = bechtel.jobs(2)
    records[1]["jobSeqNo"] = "BCFBCKUS999999EXTERNALENUS"
    source, _ = bechtel.source_for(bechtel.snapshot(records))

    bechtel.assert_failed(source, match="jobSeqNo")


def test_dassault_that_never_gives_an_exact_terminal_total() -> None:
    payload = dassault.fixture_payload()
    estimated = dassault.terminal(payload, estimated=True)
    source, calls = dassault.source([payload] + [estimated] * 6)

    rows = source.fetch(dassault.company())

    assert_partial(source, rows, 2)
    # One inventory and its probes, as before: nothing more is asked of them.
    assert len(calls) == 7


def test_lam_research_whose_total_changes_under_every_pass() -> None:
    def mutate(url, response, _call):
        response = dict(response, data=dict(response["data"]))
        if "start=2" in url:
            response["data"]["count"] = 3
        return response

    source, _ = lam.source(mutate=mutate)

    rows = source.fetch(lam.company())

    assert_partial(source, rows, 2)


def test_lam_research_rate_limited_partway() -> None:
    def mutate(url, response, _call):
        if "start=2" in url:
            raise SourceFetchError(
                "limited", error_code="rate_limited", status_code=429, retryable=True
            )
        return response

    source, _ = lam.source(mutate=mutate)

    rows = source.fetch(lam.company())

    assert_partial(source, rows, 2, "pagination_request_failed")


def test_lam_research_with_two_postings_under_one_id_still_fails() -> None:
    def mutate(url, response, _call):
        response = copy.deepcopy(response)
        if "start=0" in url:
            positions = response["data"]["positions"]
            positions[1] = dict(positions[0], name="A different posting")
        return response

    source, _ = lam.source(mutate=mutate)

    with pytest.raises(SourceSchemaError, match="conflicting"):
        source.fetch(lam.company())


def lam_positions(count: int) -> list[dict]:
    base = lam.fixture()["data"]["positions"][0]
    return [
        dict(
            base,
            id=base["id"] + index,
            atsJobId=str(203757 + index),
            displayJobId=str(203757 + index),
            positionUrl=f"/careers/job/{base['id'] + index}",
        )
        for index in range(count)
    ]


def lam_page(records: list[dict], total: int) -> dict:
    response = lam.fixture()
    response["data"].update(count=total, positions=records)
    return response


def test_lam_research_posting_edited_while_the_pages_shift_is_read_again() -> None:
    records = lam_positions(11)
    edited = dict(records[0], name="Retitled while being read")
    stable = [lam_page(records[:10], 11), lam_page(records[10:], 11), lam_page([], 11)]
    # The first pass sees the first posting again, changed, on its second page.
    responses = iter([lam_page(records[:10], 11), lam_page([edited], 11)] + stable * 2)
    source, _ = lam.source(mutate=lambda *_: next(responses))

    rows = source.fetch(lam.company())

    assert len(rows) == 11
    assert source.last_health_diagnostics.incomplete is False


def test_bechtel_posting_edited_while_the_pages_shift_is_read_again() -> None:
    records = bechtel.jobs(BECHTEL_PAGE + 1)
    edited = dict(records[0], title="Retitled while being read")
    shifted = [
        bechtel.page(records[:BECHTEL_PAGE], len(records)),
        bechtel.page([edited], len(records)),
    ]
    source, _ = bechtel.source_for(shifted + bechtel.snapshot(records) * 2)

    rows = source.fetch(bechtel.company())

    assert len(rows) == BECHTEL_PAGE + 1
    assert source.last_health_diagnostics.incomplete is False


def test_successfactors_whose_total_changes_again_after_the_restart() -> None:
    pages = iter(
        (
            successfactors.page_html(first=1, last=2, total=4, page=1, pages=2, ids=(1, 2)),
            successfactors.page_html(first=3, last=4, total=5, page=2, pages=3, ids=(3, 4)),
            successfactors.page_html(first=1, last=2, total=6, page=1, pages=3, ids=(1, 12)),
            successfactors.page_html(first=3, last=4, total=7, page=2, pages=4, ids=(13, 14)),
        )
    )
    source = SuccessFactorsSource(request_text=lambda *_: next(pages))

    rows = source.fetch(successfactors.company())

    assert_partial(source, rows, 3)


def test_ibm_whose_set_keeps_moving() -> None:
    responses = iter(
        ibm.pass_pages("101", "102", "103")
        + ibm.pass_pages("101", "102", "104")
        + ibm.pass_pages("101", "102", "105")
    )
    source = IbmSource(
        request_json=lambda *_: next(responses), page_size=2, max_snapshot_passes=3
    )

    rows = source.fetch(ibm.company())

    assert_partial(source, rows, 5)


def test_netflix_rate_limited_after_the_first_pages() -> None:
    first = [eightfold._posting(index) for index in range(1, 11)]
    source, _ = eightfold._source(
        [eightfold._page(first, 30), SourceFetchError("limited", error_code="rate_limited")],
        max_attempts=1,
    )

    rows = source.fetch(eightfold._company())

    assert_partial(source, rows, 10, "pagination_request_failed")


def test_a_partial_read_is_collected_and_never_called_complete() -> None:
    first = [eightfold._posting(index) for index in range(1, 11)]
    source, _ = eightfold._source(
        [eightfold._page(first, 30), SourceFetchError("limited", error_code="rate_limited")],
        max_attempts=1,
    )
    stats = CollectionStats()

    rows, errors = collect_rows(
        WatcherConfig(companies=(eightfold._company(),)),
        direct_sources={"eightfold": source},
        github_source=[],
        stats=stats,
    )

    assert (len(rows), errors) == (10, [])
    attempt = stats.source_attempts[0]
    assert (attempt.succeeded, attempt.incomplete, attempt.complete) == (True, True, False)


@pytest.mark.parametrize("method", ["fetch_json", "get_json_response"])
def test_a_body_cut_off_midway_is_a_fetch_failure(monkeypatch, method) -> None:
    class Response:
        status = 200
        headers: dict[str, str] = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, *_args):
            raise IncompleteRead(b"{")

        def geturl(self):
            return "https://example.com/jobs"

        def getcode(self):
            return 200

    def opener(*_args, **_kwargs):
        return Response()

    monkeypatch.setattr(transport, "urlopen", opener)
    with pytest.raises(SourceFetchError) as caught:
        if method == "fetch_json":
            transport.fetch_json("https://example.com/jobs", "ibm")
        else:
            transport.get_json_response("https://example.com/jobs", "ibm", opener=opener)

    if method == "get_json_response":
        assert caught.value.retryable is True
