"""A contradiction inside one response is never excused as a moving board.

One response is one view of the board. Two different records under one ID, or a
record that cannot be read, cannot come from postings shifting between requests.
So an adapter that retries, or publishes a partial read, judges the whole of a
response before it judges the pagination. Nor may a partial read, built from
several responses, publish two postings under one identity.
"""

from __future__ import annotations

import copy

import pytest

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
from test_partial_inventories import lam_page, lam_positions


def assert_rejected(source, company, match: str) -> None:
    with pytest.raises(SourceSchemaError, match=match):
        source.fetch(company)
    assert source.last_health_diagnostics.complete is False
    assert source.last_health_diagnostics.retained_row_count == 0


def answering(*responses):
    queue = iter(responses)
    source, _ = lam.source(mutate=lambda *_: next(queue))
    return source


def retitled(record: dict, key: str = "name") -> dict:
    return dict(record, **{key: "A contradictory title"})


def both_orders(first: dict, second: dict) -> list[list[dict]]:
    return [[first, second], [second, first]]


# -- Lam Research -----------------------------------------------------------

LAM = lam_positions(14)
# Three clean pages of eleven postings, twice: a board that has settled.
LAM_CLEAN = [lam_page(LAM[:10], 11), lam_page(LAM[10:11], 11), lam_page([], 11)] * 2


def lam_repeated_then_conflicting(order: int) -> list[dict]:
    """Page two repeats a page one posting, then lists another version of it."""

    second = both_orders(LAM[0], retitled(LAM[0]))[order]
    return [lam_page(LAM[:10], 12), lam_page(second, 12)]


@pytest.mark.parametrize("order", [0, 1])
def test_lam_conflict_behind_a_repeated_posting_fails_every_pass(order) -> None:
    source = answering(*lam_repeated_then_conflicting(order) * 3)

    assert_rejected(source, lam.company(), "conflicting")


@pytest.mark.parametrize("order", [0, 1])
def test_lam_conflict_is_not_forgotten_when_later_passes_are_clean(order) -> None:
    source = answering(*lam_repeated_then_conflicting(order), *LAM_CLEAN)

    assert_rejected(source, lam.company(), "conflicting")


@pytest.mark.parametrize("order", [0, 1])
@pytest.mark.parametrize("seen_before", [False, True])
def test_lam_conflict_on_a_page_whose_total_changed(order, seen_before) -> None:
    record = LAM[0] if seen_before else LAM[10]
    page_two = lam_page(both_orders(record, retitled(record))[order], 13)
    source = answering(*[lam_page(LAM[:10], 12), page_two] * 3, *LAM_CLEAN)

    assert_rejected(source, lam.company(), "conflicting")


@pytest.mark.parametrize("order", [0, 1])
def test_lam_conflict_on_a_page_of_the_wrong_size(order) -> None:
    page_two = lam_page(both_orders(LAM[10], retitled(LAM[10]))[order], 13)
    source = answering(*[lam_page(LAM[:10], 13), page_two] * 3)

    assert_rejected(source, lam.company(), "conflicting")


@pytest.mark.parametrize("order", [0, 1])
@pytest.mark.parametrize("total", [12, 13])
def test_lam_unreadable_posting_behind_a_repeated_or_moved_total(order, total) -> None:
    page_two = both_orders(LAM[0], dict(LAM[10], name=""))[order]
    source = answering(*[lam_page(LAM[:10], 12), lam_page(page_two, total)] * 3)

    assert_rejected(source, lam.company(), "posting title")


@pytest.mark.parametrize("order", [0, 1])
@pytest.mark.parametrize("total", [12, 13])
def test_lam_one_requisition_under_two_ids_in_one_response(order, total) -> None:
    other = dict(
        LAM[11], atsJobId=LAM[10]["atsJobId"], displayJobId=LAM[10]["atsJobId"]
    )
    page_two = lam_page(both_orders(LAM[10], other)[order], total)
    source = answering(*[lam_page(LAM[:10], 12), page_two] * 3)

    assert_rejected(source, lam.company(), "conflicting ATS job IDs")


def test_lam_empty_total_that_still_lists_postings_on_a_later_page() -> None:
    source = answering(*[lam_page(LAM[:10], 12), lam_page(LAM[10:12], 0)] * 3)

    assert_rejected(source, lam.company(), "zero-result")


def test_lam_partial_read_never_holds_one_requisition_twice() -> None:
    # Across passes the same requisition appears under a second ID and no pass
    # settles: nothing shows which posting is the real one.
    reissued = dict(
        LAM[11], atsJobId=LAM[0]["atsJobId"], displayJobId=LAM[0]["atsJobId"]
    )
    first = [lam_page(LAM[:10], 11), lam_page(LAM[10:11], 12)]
    later = [lam_page([reissued, *LAM[1:10]], 11), lam_page(LAM[10:11], 12)]
    source = answering(*first, *later, *later)

    assert_rejected(source, lam.company(), "one ATS job ID")


def test_lam_requisition_under_two_ids_on_different_pages_every_pass() -> None:
    # The second posting never enters the partial list, so the first one must
    # not be published as though nothing disputed it.
    reissued = dict(
        LAM[11], atsJobId=LAM[0]["atsJobId"], displayJobId=LAM[0]["atsJobId"]
    )
    source = answering(*[lam_page(LAM[:10], 11), lam_page([reissued], 11)] * 3)

    assert_rejected(source, lam.company(), "one ATS job ID")


def test_lam_requisition_reissued_while_reading_still_completes() -> None:
    reissued = dict(
        LAM[11], atsJobId=LAM[0]["atsJobId"], displayJobId=LAM[0]["atsJobId"]
    )
    moving = [lam_page(LAM[:10], 11), lam_page([reissued], 11)]
    settled = [
        lam_page([reissued, *LAM[1:10]], 11),
        lam_page(LAM[10:11], 11),
        lam_page([], 11),
    ]
    source = answering(*moving, *settled, *settled)

    rows = source.fetch(lam.company())

    assert len(rows) == 11
    assert source.last_health_diagnostics.incomplete is False


# -- Bechtel ----------------------------------------------------------------

BOARD = bechtel.jobs(BECHTEL_PAGE + 2)


def bechtel_first_page(total: int) -> dict:
    return bechtel.page(BOARD[:BECHTEL_PAGE], total)


@pytest.mark.parametrize("order", [0, 1])
@pytest.mark.parametrize("seen_before", [False, True])
def test_bechtel_conflict_on_a_page_whose_total_changed(order, seen_before) -> None:
    record = BOARD[0] if seen_before else BOARD[BECHTEL_PAGE]
    second = bechtel.page(
        both_orders(record, retitled(record, "title"))[order], len(BOARD) + 1
    )
    moved = [bechtel_first_page(len(BOARD)), second]
    source, _ = bechtel.source_for(moved * 3)

    bechtel.assert_failed(source, match="conflicting")


@pytest.mark.parametrize("order", [0, 1])
def test_bechtel_moved_total_conflict_is_not_forgotten(order) -> None:
    record = BOARD[BECHTEL_PAGE]
    second = bechtel.page(
        both_orders(record, retitled(record, "title"))[order], len(BOARD) + 1
    )
    source, _ = bechtel.source_for(
        [bechtel_first_page(len(BOARD)), second] + bechtel.snapshot(BOARD) * 2
    )

    bechtel.assert_failed(source, match="conflicting")


@pytest.mark.parametrize("order", [0, 1])
def test_bechtel_conflict_on_a_page_of_the_wrong_size(order) -> None:
    record = BOARD[BECHTEL_PAGE]
    second = bechtel.page(
        both_orders(record, retitled(record, "title"))[order], len(BOARD) + 1
    )
    source, _ = bechtel.source_for([bechtel_first_page(len(BOARD) + 1), second] * 3)

    bechtel.assert_failed(source, match="conflicting")


@pytest.mark.parametrize("order", [0, 1])
def test_bechtel_conflict_where_the_board_should_have_ended(order) -> None:
    extra = both_orders(BOARD[0], retitled(BOARD[0], "title"))[order]
    pass_ = [bechtel.page(BOARD[:2], 2), bechtel.page(extra, 2)]
    source, _ = bechtel.source_for(pass_ * 3)

    bechtel.assert_failed(source, match="conflicting")


@pytest.mark.parametrize("order", [0, 1])
def test_bechtel_unreadable_posting_on_a_page_whose_total_changed(order) -> None:
    broken = dict(BOARD[BECHTEL_PAGE + 1], title="")
    second = bechtel.page(
        both_orders(BOARD[BECHTEL_PAGE], broken)[order], len(BOARD) + 1
    )
    source, _ = bechtel.source_for([bechtel_first_page(len(BOARD)), second] * 3)

    bechtel.assert_failed(source, match="title")


def test_bechtel_empty_total_that_still_lists_postings() -> None:
    pass_ = [bechtel_first_page(len(BOARD)), bechtel.page(BOARD[-2:], 0)]
    source, _ = bechtel.source_for(pass_ * 3)

    bechtel.assert_failed(source, match="zero-result")


# -- IBM --------------------------------------------------------------------


def ibm_pages(second: list[dict], *, total: int, later_total: int, size: int = 2):
    first = [ibm.document(str(101 + index)) for index in range(size)]
    return [
        ibm.page(*first, total=total),
        ibm.page(*second, total=later_total, start=size),
    ]


def ibm_source(responses, size: int = 2) -> IbmSource:
    queue = iter(responses)
    return IbmSource(request_json=lambda *_: next(queue), page_size=size)


@pytest.mark.parametrize("order", [0, 1])
@pytest.mark.parametrize(
    "total, later_total",
    [(4, 5), (3, 3)],
    ids=["total-changed", "more-than-total"],
)
def test_ibm_conflicting_job_on_an_unstable_page(order, total, later_total) -> None:
    second = both_orders(ibm.document("103"), ibm.document("103", title="Other"))
    pages = ibm_pages(second[order], total=total, later_total=later_total)
    source = ibm_source(pages * 3)

    assert_rejected(source, ibm.company(), "conflicting jobId")


@pytest.mark.parametrize("order", [0, 1])
def test_ibm_conflicting_job_on_a_page_that_ends_early(order) -> None:
    second = both_orders(ibm.document("104"), ibm.document("104", title="Other"))
    pages = ibm_pages(second[order], total=9, later_total=9, size=3)
    source = ibm_source(pages * 3, size=3)

    assert_rejected(source, ibm.company(), "conflicting jobId")


@pytest.mark.parametrize("order", [0, 1])
def test_ibm_one_index_document_naming_two_jobs_on_an_unstable_page(order) -> None:
    # The fixture's index ID repeats the job ID's last digit.
    second = both_orders(ibm.document("103"), ibm.document("113"))
    pages = ibm_pages(second[order], total=4, later_total=5)
    source = ibm_source(pages * 3)

    assert_rejected(source, ibm.company(), "index document ID")


def test_ibm_partial_read_still_reports_the_records_it_could_not_read() -> None:
    def pass_(job_id: str) -> list[dict]:
        unreadable = dict(ibm.document("109"), title="")
        return ibm_pages(
            [ibm.document(job_id), unreadable], total=4, later_total=4
        )

    source = ibm_source(pass_("103") + pass_("104") + pass_("105"))

    rows = source.fetch(ibm.company())

    diagnostics = source.last_health_diagnostics
    assert len(rows) == 5
    assert diagnostics.schema_error_row_count == 1
    assert "schema_invalid_records_skipped" in diagnostics.reason_codes


# -- SuccessFactors ---------------------------------------------------------


def results(*, first, total, page, pages, ids) -> str:
    return successfactors.page_html(
        first=first,
        last=first + len(ids) - 1,
        total=total,
        page=page,
        pages=pages,
        ids=ids,
    )


def conflicting_page(*, order: int) -> str:
    html = results(first=3, total=5, page=2, pages=3, ids=(3, 3))
    spot = html.find(">Role 3<") if order == 0 else html.rfind(">Role 3<")
    return html[:spot] + ">Another role<" + html[spot + len(">Role 3<") :]


@pytest.mark.parametrize("order", [0, 1])
def test_successfactors_conflict_on_the_page_that_changed_the_total(order) -> None:
    pages = iter(
        (
            results(first=1, total=4, page=1, pages=2, ids=(1, 2)),
            conflicting_page(order=order),
            # A clean second crawl must not erase what the first one showed.
            results(first=1, total=4, page=1, pages=2, ids=(1, 2)),
            results(first=3, total=4, page=2, pages=2, ids=(3, 4)),
        )
    )
    source = SuccessFactorsSource(request_text=lambda *_: next(pages))

    assert_rejected(source, successfactors.company(), "conflicting")


def test_successfactors_partial_read_reports_the_first_crawls_skipped_record() -> None:
    unreadable = results(first=1, total=4, page=1, pages=2, ids=(1, 2)).replace(
        ">Role 2<", "><"
    )
    pages = iter(
        (
            unreadable,
            results(first=3, total=5, page=2, pages=3, ids=(3, 4)),
            results(first=1, total=6, page=1, pages=3, ids=(1, 12)),
            results(first=3, total=7, page=2, pages=4, ids=(13, 14)),
        )
    )
    source = SuccessFactorsSource(request_text=lambda *_: next(pages))

    source.fetch(successfactors.company())

    diagnostics = source.last_health_diagnostics
    assert diagnostics.schema_error_row_count == 1
    assert "schema_invalid_records_skipped" in diagnostics.reason_codes


def test_successfactors_partial_read_holds_each_posting_once() -> None:
    renamed = results(first=1, total=6, page=1, pages=3, ids=(1, 12)).replace(
        "City-Role-State/1/", "City-New-Role-State/1/"
    )
    pages = iter(
        (
            results(first=1, total=4, page=1, pages=2, ids=(1, 2)),
            results(first=3, total=5, page=2, pages=3, ids=(3, 4)),
            renamed,
            results(first=3, total=7, page=2, pages=4, ids=(13, 14)),
        )
    )
    source = SuccessFactorsSource(request_text=lambda *_: next(pages))

    rows = source.fetch(successfactors.company())

    identities = [row["extra"]["source_requisition_id"] for row in rows]
    assert len(identities) == len(set(identities))
    # Posting 1 is kept as it was listed last.
    assert any("City-New-Role-State/1/" in row["source_url"] for row in rows)
    assert source.last_health_diagnostics.incomplete is True


# -- Dassault ---------------------------------------------------------------


def test_dassault_unreadable_posting_in_the_boundary_probe() -> None:
    payload = dassault.fixture_payload()
    total = payload["nhits"]
    broken = dict(payload["hits"][0], did=0)
    probe = dassault.page([broken], total=total + 1)
    probe["start"] = total
    source, _ = dassault.source([payload, probe])

    assert_rejected(source, dassault.company(), "invalid posting")


# -- A response that lists more than its own total -------------------------


@pytest.mark.parametrize("total", [1, 0])
def test_lam_first_page_listing_more_than_its_total(total) -> None:
    source = answering(lam_page(LAM[:2], total), *LAM_CLEAN)

    assert_rejected(source, lam.company(), "more postings than its total|zero-result")


@pytest.mark.parametrize("later_total", [11, 12])
def test_lam_later_page_listing_more_than_its_total(later_total) -> None:
    # Ten are read; a total of 11 or 12 cannot also hold three more.
    pass_ = [lam_page(LAM[:10], 11), lam_page(LAM[10:13], later_total)]
    source = answering(*pass_ * 3)

    assert_rejected(source, lam.company(), "more postings than its total")


def test_lam_board_that_shrank_below_the_next_page_is_read_again() -> None:
    shrunk = [lam_page(LAM[:10], 12), lam_page([], 9)]
    source = answering(*shrunk, *LAM_CLEAN)

    assert len(source.fetch(lam.company())) == 11
    assert source.last_health_diagnostics.incomplete is False


def test_bechtel_first_page_listing_more_than_its_total() -> None:
    source, _ = bechtel.source_for(
        [bechtel.page(BOARD[:3], 2)] + bechtel.snapshot(BOARD[:2]) * 2
    )

    bechtel.assert_failed(source, match="more postings than its total")


def test_bechtel_later_page_listing_more_than_its_total() -> None:
    over = [
        bechtel_first_page(BECHTEL_PAGE + 1),
        bechtel.page(BOARD[BECHTEL_PAGE:], BECHTEL_PAGE + 1),
    ]
    source, _ = bechtel.source_for(over * 3)

    bechtel.assert_failed(source, match="more postings than its total")


def test_bechtel_page_larger_than_was_asked_for() -> None:
    oversized = bechtel.page(BOARD[: BECHTEL_PAGE + 1], len(BOARD))
    source, _ = bechtel.source_for([oversized] + bechtel.snapshot(BOARD) * 2)

    bechtel.assert_failed(source, match="page exceeded")


def test_bechtel_board_that_shrank_below_the_next_page_is_read_again() -> None:
    shrunk = [bechtel_first_page(len(BOARD)), bechtel.page([], BECHTEL_PAGE - 1)]
    source, _ = bechtel.source_for(shrunk + bechtel.snapshot(BOARD) * 2)

    assert len(source.fetch(bechtel.company())) == len(BOARD)
    assert source.last_health_diagnostics.incomplete is False


@pytest.mark.parametrize(
    "responses",
    [
        [ibm.page(ibm.document("101"), ibm.document("102"), total=1)],
        ibm_pages(
            [ibm.document("103"), ibm.document("104")], total=3, later_total=3
        ),
    ],
    ids=["first-page", "later-page"],
)
def test_ibm_page_listing_more_than_its_total(responses) -> None:
    source = ibm_source(responses * 3)

    assert_rejected(source, ibm.company(), "more documents than totalresults")


# -- A refusal on a later page stays a failure ------------------------------


def refusal(
    code: str, status: int, *, retryable: bool, page: str = "text"
) -> SourceFetchError:
    return SourceFetchError(
        "refused",
        error_code=code,
        status_code=status,
        retryable=retryable,
        response_metadata={"body_kind": page},
    )


REFUSALS = [
    refusal("html_challenge", 403, retryable=True),
    refusal("html_challenge", 200, retryable=True),
    refusal("permanent_http_error", 403, retryable=False),
    refusal("redirected_to_html", 200, retryable=True),
    refusal("ats_maintenance", 200, retryable=False),
    # A challenge page is a refusal whatever status it is sent with.
    refusal("rate_limited", 429, retryable=True, page="html_challenge"),
    refusal("transient_http_error", 503, retryable=True, page="html_challenge"),
]
PASSING = [
    refusal("rate_limited", 429, retryable=True),
    refusal("transient_http_error", 503, retryable=True),
    refusal("timeout", None, retryable=True),
    refusal("network_failure", None, retryable=True),
]
REFUSAL_IDS = [f"{error.error_code}-{error.status_code}" for error in REFUSALS]
PASSING_IDS = [error.error_code for error in PASSING]


def lam_failing_on_page_two(error: SourceFetchError):
    def mutate(url, response, _call):
        if "start=2" in url:
            raise error
        return response

    return lam.source(mutate=mutate)[0], lam.company()


def ibm_failing_on_page_two(error: SourceFetchError):
    first = ibm.page(ibm.document("101"), ibm.document("102"), total=4)

    def request(url, _name):
        if "fr=0&" in url:
            return first
        raise error

    source = IbmSource(request_json=request, page_size=2, sleeper=lambda _: None)
    return source, ibm.company()


def netflix_failing_on_page_two(error: SourceFetchError):
    first = [eightfold._posting(index) for index in range(1, 11)]
    source, _ = eightfold._source(
        [eightfold._page(first, 30), error], max_attempts=1
    )
    return source, eightfold._company()


ADAPTERS = [lam_failing_on_page_two, ibm_failing_on_page_two, netflix_failing_on_page_two]


@pytest.mark.parametrize("failing", ADAPTERS)
@pytest.mark.parametrize("error", REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_partway_is_never_a_partial_success(failing, error) -> None:
    source, company = failing(copy.copy(error))

    with pytest.raises(SourceFetchError):
        source.fetch(company)

    assert source.last_health_diagnostics.succeeded is not True


@pytest.mark.parametrize("failing", ADAPTERS)
@pytest.mark.parametrize("error", PASSING, ids=PASSING_IDS)
def test_passing_trouble_partway_keeps_what_was_read(failing, error) -> None:
    source, company = failing(copy.copy(error))

    rows = source.fetch(company)

    assert rows
    assert source.last_health_diagnostics.incomplete is True
    assert "pagination_request_failed" in source.last_health_diagnostics.reason_codes
