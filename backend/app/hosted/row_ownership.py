"""Decide which stored row each incoming posting belongs to.

``watcher_job_id`` is a name derived from company, title and city, suffixed only
while several such postings are collected together. It therefore changes, or
points at a different opening, whenever the group changes. The importer treats
it as a hint instead of an identity: within one ID family (the unsuffixed ID
and its suffixed forms) it looks for the row whose stored evidence matches the
posting, and writes a posting into a row only on positive proof that the two are
one opening. Finding nothing that contradicts is not proof: such a posting gets
its own row, so it can neither rewrite another opening, inherit that opening's
saved, dismissed or applied state, nor go unannounced.

That cannot multiply rows. The new row holds exactly the evidence its posting
carries, so the next sighting of the same posting matches it.

Stored IDs are never rewritten, and nothing is merged or deleted. A posting that
cannot take the ID the analysis gave it is inserted under the suffixed ID the
analysis would give it in a group, so no new kind of ID exists.

The location is part of the ID. A source that only counts places when it cannot
read a posting's own page ("2 Locations") would so file one posting under two
IDs. Such a posting, or such a row, is also looked for outside its family, by the
posting itself: the same page, requisition number and title, and no stated place
that differs.
"""

from __future__ import annotations

import hashlib
import itertools
import re
import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.app.dedupe import (
    _fallback_title,
    job_id,
    non_specific_posting_urls,
    other_scope,
    posting_identity_key,
    shared_ids,
)
from backend.app.places import locations_share_no_place
from backend.app.posting_identity import (
    DIFFERENT,
    SAME,
    UNKNOWN,
    Evidence,
    compare,
    content_requisition_keys,
    evidence,
    ids_contradict,
    posting_evidence,
    recorded_verdict,
)

from .identity_shadow import listing_identity

_SUFFIXED = re.compile(r"(?P<family>.+)-[0-9a-f]{64}", re.DOTALL)
# No location at all, or only how many there are.
_UNSTATED_LOCATION = re.compile(r"\s*(?:\d+\s+locations?\s*)?", re.IGNORECASE)
# The locations an ID can have been derived from when a source named no place.
_COUNTS = ("", "1 Location", *(f"{count} Locations" for count in range(2, 201)))
_CHUNK = 2000


def location_unstated(location: object) -> bool:
    """Whether a location text names no place."""

    return bool(_UNSTATED_LOCATION.fullmatch(str(location or "")))


def family_of(watcher_job_id: str) -> str:
    match = _SUFFIXED.fullmatch(watcher_job_id)
    return match["family"] if match else watcher_job_id


@dataclass(frozen=True)
class Incoming:
    watcher_job_id: str
    company_id: str
    evidence: Evidence
    identity_key: str
    # A job list's own name for its listing, scoped to the feed.
    listing: str = ""
    # The evidence a row holds once this posting is stored in it.
    stored: Evidence | None = None
    title: str = ""
    company_name: str = ""


@dataclass(frozen=True)
class StoredRow:
    id: uuid.UUID
    watcher_job_id: str
    company_id: str
    evidence: Evidence
    recorded: frozenset[str] = frozenset()
    listings: frozenset[str] = frozenset()
    is_open: bool = True
    superseded: bool = False
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    title: str = ""


@dataclass(frozen=True)
class Placement:
    """Update ``row_id``, or insert under ``watcher_job_id`` when it is ``None``."""

    watcher_job_id: str
    row_id: uuid.UUID | None = None
    # The row's evidence when it was chosen.
    seen: Evidence | None = field(default=None, compare=False)


@dataclass(frozen=True)
class OwnershipReport:
    """Counts only; never identifiers."""

    # Inserted under another ID because its own names a different opening.
    separated: int = 0
    # Applied to a matching row other than the one its ID names.
    rehomed: int = 0
    # Inserted beside a row of its family that could be neither matched nor
    # ruled out: possible duplicates, kept apart on purpose.
    unproven: int = 0
    # Applied to the posting's own row outside its family, because one of the
    # two sightings states no location. Counted in ``rehomed`` as well.
    joined: int = 0

    def summary_line(self) -> str:
        return (
            f"HOSTED-JOB-OWNERSHIP separated={self.separated} "
            f"rehomed={self.rehomed} unproven={self.unproven} "
            f"joined={self.joined}"
        )


def stored_evidence(
    *,
    company_id: str,
    title: str,
    location: str,
    application_url: str | None,
    source_metadata: object,
    company_name: str = "",
    non_specific_urls: frozenset[str] = frozenset(),
) -> Evidence:
    metadata = source_metadata if isinstance(source_metadata, Mapping) else {}
    direct = metadata.get("source_type") == "direct"
    url = application_url or ""
    adapter = str(metadata.get("adapter") or "") if direct else ""
    native_id = str(metadata.get("requisition_id") or "") if direct else ""
    source_scope = str(metadata.get("source_scope") or "") if direct else ""
    return evidence(
        url=url,
        company=company_id,
        title=title or "",
        location=location or "",
        adapter=adapter,
        native_id=native_id,
        source_scope=source_scope,
        requisitions=content_requisition_keys(
            companies=(company_id, company_name),
            url=url,
            adapter=adapter,
            native_id=native_id,
            source_scope=source_scope,
        ),
        non_specific_urls=non_specific_urls,
        extra=metadata,
    )


def incoming_posting(
    raw: Mapping[str, object],
    *,
    watcher_job_id: str,
    company_id: str,
    non_specific_urls: frozenset[str],
    stored: Evidence | None = None,
) -> Incoming:
    job = {**raw, "company": company_id}
    return Incoming(
        watcher_job_id=watcher_job_id,
        company_id=company_id,
        evidence=posting_evidence(job, non_specific_urls=non_specific_urls),
        identity_key=posting_identity_key(
            _row(raw), non_specific_urls=non_specific_urls
        )
        or watcher_job_id,
        listing=listing_identity(_row(raw)["extra"]),
        stored=stored,
        title=str(job.get("title") or ""),
        company_name=str(raw.get("company") or ""),
    )


def verdict(posting: Incoming, row: StoredRow) -> str:
    """``SAME`` only on positive proof; ``UNKNOWN`` never lets a row be written."""

    # The company is part of the ID itself. A differing ``company_id`` means the
    # catalog was edited, which must not duplicate that company's postings.
    result = compare(posting.evidence, row.evidence)
    bare_row = not (row.evidence.linked or row.evidence.native)
    if result != DIFFERENT and (result == UNKNOWN or bare_row):
        # The row's content may have lost evidence an earlier sighting recorded.
        recorded = recorded_verdict(posting.evidence, row.recorded)
        if recorded == DIFFERENT:
            return DIFFERENT
        # History speaks for a row only while its content can still be that
        # posting: a row an earlier release overwrote now shows another. And a
        # company-wide key is no proof across two tenants or sites.
        if recorded == SAME and (
            not row.evidence.identified
            or posting.evidence.requisitions & row.evidence.requisitions
        ) and not (
            other_scope(posting.evidence.native, row.evidence.native)
            and not posting.evidence.linked & row.evidence.linked
        ):
            return SAME
    feed = _listings_of_same_feed(posting, row)
    if (
        result != SAME
        and feed == {posting.listing}
        and not ids_contradict(posting.evidence, row.evidence)
        and not locations_share_no_place(
            posting.evidence.location, row.evidence.location
        )
    ):
        # The list changed the link of a listing it still calls the same. A row
        # that held two of the list's listings cannot say which it shows now,
        # and a listing ID does not move an opening to another place.
        return SAME
    if result == SAME and not posting.evidence.identified and feed:
        # Only title and place agree, and the list calls it another listing.
        if posting.listing not in feed:
            return UNKNOWN
    if result == UNKNOWN and posting.stored == row.evidence:
        # Storing it would leave the row's identity exactly as it is.
        return SAME
    return result


def _icims_numbers(posting: Incoming) -> set[tuple[str, str]]:
    return {
        (posting.company_id, item.number)
        for item in posting.evidence.native
        if item.adapter == "icims"
    }


def same_posting_elsewhere(
    posting: Incoming, row: StoredRow, listed: Mapping[tuple[str, str], int]
) -> bool:
    """Whether a row outside the posting's ID family is nevertheless its row.

    It takes the posting itself: one page and a shared posting number. An iCIMS
    portal gives a number to one posting and edits it in place, so for the only
    listing of that number in a collection (``listed``) that is enough, whatever
    its title and location now say. Otherwise only a count of places may have
    split the ID: one title and no stated place in disagreement, the count being
    what one of them states now or what the row was filed under before.
    """

    mine, theirs = posting.evidence, row.evidence
    if not (
        posting.company_id == row.company_id
        and mine.url
        and mine.url == theirs.url
        and shared_ids(mine.linked, mine.native, theirs.linked, theirs.native) is True
        and verdict(posting, row) != DIFFERENT
    ):
        return False
    if any(listed[number] == 1 for number in _icims_numbers(posting)):
        return True
    if _fallback_title(posting.title) != _fallback_title(row.title):
        return False
    if location_unstated(mine.location) or location_unstated(theirs.location):
        return True
    return _place_names(mine.location) == _place_names(
        theirs.location
    ) and _filed_under_a_count(posting, row)


def _filed_under_a_count(posting: Incoming, row: StoredRow) -> bool:
    family = family_of(row.watcher_job_id)
    return any(
        job_id({"company": posting.company_name, "title": title, "location": count})
        == family
        for title in {posting.title, row.title}
        for count in _COUNTS
    )


def _place_names(location: str) -> frozenset[str]:
    return frozenset(
        " ".join(part.split()).casefold() for part in location.split(";") if part.strip()
    )


def _listings_of_same_feed(posting: Incoming, row: StoredRow) -> set[str]:
    """The listing identities recorded for a row by this posting's job list."""

    if not posting.listing:
        return set()
    feed = posting.listing.rpartition("|")[0]
    return {key for key in row.listings if key.rpartition("|")[0] == feed}


def plan_placements(
    postings: Sequence[Incoming],
    rows: Sequence[StoredRow],
    *,
    reserved: Collection[uuid.UUID] = (),
) -> tuple[list[Placement], OwnershipReport]:
    """One placement per posting; a row is given to at most one posting.

    A pure function of the postings as a set and the stored rows, so collection
    order never changes the outcome.
    """

    families: dict[str, list[StoredRow]] = {}
    for row in rows:
        families.setdefault(family_of(row.watcher_job_id), []).append(row)
    claimed: set[uuid.UUID] = set(reserved)
    placed: dict[int, Placement] = {}

    matches = []
    for index, posting in enumerate(postings):
        for row in families.get(family_of(posting.watcher_job_id), ()):
            if verdict(posting, row) == SAME:
                matches.append((_preference(posting, row), index, row))
    for _rank, index, row in sorted(matches, key=lambda item: item[0]):
        if index not in placed and row.id not in claimed:
            placed[index] = Placement(row.watcher_job_id, row.id, row.evidence)
            claimed.add(row.id)

    stranded = [index for index in range(len(postings)) if index not in placed]
    listed = Counter(
        number for posting in postings for number in _icims_numbers(posting)
    )
    by_number: dict[tuple[str, str], list[StoredRow]] = {}
    for row in rows:
        for found in row.evidence.native:
            by_number.setdefault((row.company_id, found.number), []).append(row)
    elsewhere = [
        (_preference(postings[index], row), index, row)
        for index in stranded
        for found in postings[index].evidence.native
        for row in by_number.get((postings[index].company_id, found.number), ())
        if same_posting_elsewhere(postings[index], row, listed)
    ]
    joined = 0
    for _rank, index, row in sorted(elsewhere, key=lambda item: item[0]):
        if index not in placed and row.id not in claimed:
            placed[index] = Placement(row.watcher_job_id, row.id, row.evidence)
            claimed.add(row.id)
            joined += 1

    used = {row.watcher_job_id for row in rows}
    remaining = sorted(
        (index for index in range(len(postings)) if index not in placed),
        key=lambda index: (postings[index].watcher_job_id, postings[index].identity_key),
    )
    separated = unproven = 0
    for index in remaining:
        posting = postings[index]
        if any(
            row.id not in claimed and verdict(posting, row) == UNKNOWN
            for row in families.get(family_of(posting.watcher_job_id), ())
        ):
            unproven += 1
        watcher_job_id = posting.watcher_job_id
        if watcher_job_id in used:
            watcher_job_id = new_watcher_job_id(posting, used)
            separated += 1
        used.add(watcher_job_id)
        placed[index] = Placement(watcher_job_id)

    rehomed = sum(
        1
        for index, placement in placed.items()
        if placement.row_id is not None
        and placement.watcher_job_id != postings[index].watcher_job_id
    )
    return (
        [placed[index] for index in range(len(postings))],
        OwnershipReport(
            separated=separated, rehomed=rehomed, unproven=unproven, joined=joined
        ),
    )


def new_watcher_job_id(posting: Incoming, used: Collection[str]) -> str:
    family = family_of(posting.watcher_job_id)[:63]
    for attempt in itertools.count():
        material = f"{posting.identity_key}\0{attempt}" if attempt else posting.identity_key
        candidate = f"{family}-{hashlib.sha256(material.encode('utf-8')).hexdigest()}"
        if candidate not in used:
            return candidate
    raise AssertionError("unreachable")


def batch_non_specific_urls(
    final_jobs: Sequence[Mapping[str, object]],
) -> frozenset[str]:
    """URLs that name no single posting in this collection."""

    return non_specific_posting_urls(
        [_row(job) for job in final_jobs if isinstance(job, Mapping)]
    )


def load_postings(
    final_jobs: Sequence[Mapping[str, object]],
    mapped_jobs: Sequence,
    *,
    non_specific_urls: frozenset[str],
) -> list[Incoming]:
    """Each mapped job with the evidence of the final job it came from."""

    by_id: dict[str, Mapping[str, object]] = {}
    for job in final_jobs:
        if isinstance(job, Mapping) and isinstance(job.get("id"), str):
            by_id.setdefault(job["id"].strip(), job)
    return [
        incoming_posting(
            by_id.get(mapped.watcher_job_id, {}),
            watcher_job_id=mapped.watcher_job_id,
            company_id=mapped.company_id,
            non_specific_urls=non_specific_urls,
            stored=stored_evidence(
                company_id=mapped.company_id,
                company_name=mapped.company_name,
                title=mapped.title,
                location=mapped.location,
                application_url=mapped.application_url,
                source_metadata=mapped.source_metadata,
                non_specific_urls=non_specific_urls,
            ),
        )
        for mapped in mapped_jobs
    ]


def load_rows(
    db: Session,
    postings: Sequence[Incoming],
    *,
    use_records: bool,
    non_specific_urls: frozenset[str],
) -> list[StoredRow]:
    """Every stored row in the postings' ID families, and, for a posting none of
    its family can take, the rows elsewhere that may hold it.

    With ``use_records`` (identity shadow tracking on), each also carries the
    requisition and listing identities recorded for it. A URL that names no
    single posting in this collection names none on a stored row either.
    """

    families = sorted({family_of(posting.watcher_job_id) for posting in postings})
    if not families:
        return []
    found = []
    for chunk in _chunks(families):
        # The first clause uses the unique index; only suffixed forms of these
        # families need the scan.
        found.extend(
            _select_rows(
                db,
                "watcher_job_id = ANY(CAST(:values AS varchar[])) "
                "OR (length(watcher_job_id) > 65 AND "
                "left(watcher_job_id, -65) = ANY(CAST(:values AS varchar[])))",
                chunk,
                use_records=use_records,
            )
        )
    rows = _stored_rows(
        db, found, use_records=use_records, non_specific_urls=non_specific_urls
    )
    return rows + _load_elsewhere(
        db,
        postings,
        rows,
        use_records=use_records,
        non_specific_urls=non_specific_urls,
    )


def _load_elsewhere(
    db: Session,
    postings: Sequence[Incoming],
    rows: Sequence[StoredRow],
    *,
    use_records: bool,
    non_specific_urls: frozenset[str],
) -> list[StoredRow]:
    """Looked up by company and posting number; ``plan_placements`` decides."""

    families: dict[str, list[StoredRow]] = {}
    for row in rows:
        families.setdefault(family_of(row.watcher_job_id), []).append(row)
    wanted = {
        (posting.company_id, item.number)
        for posting in postings
        if posting.evidence.native
        and not any(
            verdict(posting, row) == SAME
            for row in families.get(family_of(posting.watcher_job_id), ())
        )
        for item in posting.evidence.native
    }
    if not wanted:
        return []
    known = {row.id for row in rows}
    found = []
    for chunk in _chunks(sorted(wanted)):
        found.extend(
            row
            for row in _select_rows(
                db,
                "company_id = ANY(CAST(:companies AS varchar[])) AND "
                # Compared as ``source_number`` writes posting numbers.
                "lower(regexp_replace(source_metadata ->> 'requisition_id', '\\s', '', 'g')) "
                "= ANY(CAST(:values AS varchar[]))",
                [number for _company, number in chunk],
                use_records=use_records,
                companies=sorted({company for company, _number in chunk}),
            )
            if row["id"] not in known
        )
    return _stored_rows(
        db, found, use_records=use_records, non_specific_urls=non_specific_urls
    )


def unproven_targets(
    db: Session,
    postings: Sequence[Incoming],
    targets: Sequence[uuid.UUID | None],
    *,
    use_records: bool,
    non_specific_urls: frozenset[str],
) -> set[int]:
    """Positions whose chosen row the posting may not be written into.

    Another part of the importer may choose *which* proven row to update; it
    never gets to write one that ``verdict`` would not.
    """

    chosen = sorted({target for target in targets if target is not None})
    found = []
    for chunk in _chunks(chosen):
        found.extend(
            _select_rows(db, "id = ANY(:values)", chunk, use_records=use_records)
        )
    rows = {
        row.id: row
        for row in _stored_rows(
            db, found, use_records=use_records, non_specific_urls=non_specific_urls
        )
    }
    return {
        index
        for index, (posting, target) in enumerate(zip(postings, targets, strict=True))
        if target is not None
        and (target not in rows or verdict(posting, rows[target]) != SAME)
    }


def _select_rows(
    db: Session,
    condition: str,
    values: Sequence,
    *,
    use_records: bool,
    **parameters: object,
) -> list:
    # Lifecycle columns, like the identity tables, are only read with tracking on.
    superseded = "superseded_by_job_id IS NOT NULL" if use_records else "false"
    return list(
        db.execute(
            text(
                "SELECT id, watcher_job_id, company_id, company_name, "
                "title, location, "
                "application_url, source_metadata, is_open, "
                f"{superseded} AS superseded, "
                "first_seen_at, last_seen_at FROM hosted_jobs "
                f"WHERE {condition}"
            ),
            {"values": values, **parameters},
        ).mappings()
    )


def _stored_rows(
    db: Session,
    found: Sequence,
    *,
    use_records: bool,
    non_specific_urls: frozenset[str],
) -> list[StoredRow]:
    recorded: dict[tuple[str, uuid.UUID], set[str]] = {}
    for chunk in _chunks([row["id"] for row in found] if use_records else []):
        for job_id, kind, key in db.execute(
            text(
                "SELECT job_id, kind, identity_key FROM hosted_job_identities "
                "WHERE job_id = ANY(:ids) AND kind IN ('requisition', 'listing')"
            ),
            {"ids": chunk},
        ):
            recorded.setdefault((kind, job_id), set()).add(key)
    return [
        StoredRow(
            id=row["id"],
            watcher_job_id=row["watcher_job_id"],
            company_id=row["company_id"],
            evidence=stored_evidence(
                company_id=row["company_id"],
                title=row["title"],
                location=row["location"],
                application_url=row["application_url"],
                source_metadata=row["source_metadata"],
                company_name=row["company_name"],
                non_specific_urls=non_specific_urls,
            ),
            recorded=frozenset(recorded.get(("requisition", row["id"]), ())),
            listings=frozenset(recorded.get(("listing", row["id"]), ())),
            is_open=bool(row["is_open"]),
            superseded=bool(row["superseded"]),
            first_seen_at=row["first_seen_at"],
            last_seen_at=row["last_seen_at"],
            title=row["title"] or "",
        )
        for row in found
    ]


def _preference(posting: Incoming, row: StoredRow) -> tuple:
    """Which of several matching rows (existing duplicates) a posting keeps.

    The one updated last stays the choice on every later run, whatever ID the
    analysis gives the posting that day.
    """

    return (
        row.superseded,
        not row.is_open,
        not (posting.evidence.url and posting.evidence.url == row.evidence.url),
        -row.last_seen_at.timestamp() if row.last_seen_at else 0.0,
        row.watcher_job_id != posting.watcher_job_id,
        row.first_seen_at.timestamp() if row.first_seen_at else 0.0,
        row.watcher_job_id,
        posting.watcher_job_id,
        posting.identity_key,
    )


def _row(job: Mapping[str, object]) -> dict:
    extra = job.get("extra")
    url = job.get("source_url")
    return {
        "company": str(job.get("company") or ""),
        "title": str(job.get("title") or ""),
        "location": str(job.get("location") or ""),
        "source_url": url if isinstance(url, str) else "",
        "extra": dict(extra) if isinstance(extra, Mapping) else {},
    }


def _chunks(values: Sequence, size: int = _CHUNK) -> Iterable[list]:
    for start in range(0, len(values), size):
        yield list(values[start : start + size])
