"""Whether two sightings name the same opening.

One definition shared by persistence, and by any other comparison of postings
that already agree on company, title and city. Only structured evidence counts:
a source's own posting ID, the requisition or posting ID a URL names, the
posting-specific URL itself, and, when a sighting has none of those, the exact
company, title and location. Titles and locations are never compared loosely.

``SAME`` is positive proof. ``UNKNOWN`` only says nothing contradicts, so it
never justifies writing one posting over another's row. ``DIFFERENT`` rests on
the contradiction rules in ``app.dedupe`` that collection applies too.

Source IDs and URL IDs are separate numbering schemes (some employers use both),
so an ID is only ever compared with one of the same origin to tell postings
apart. A source's ID also only means something inside its tenant or site.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

from backend.app.dedupe import (
    NativeId,
    comparison_url,
    fallback_posting_key,
    is_truncated_requisition,
    linked_ids,
    native_ids,
    separated_by_place,
    shared_ids,
    stable_requisition_key,
)

SAME = "same"
DIFFERENT = "different"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class Evidence:
    """What one sighting, or one stored row, says about which opening it is."""

    # The employer source's own posting ID, in its scope
    native: frozenset[NativeId] = frozenset()
    # (provider, tenant or "", ID) as a URL names it
    linked: frozenset[tuple[str, str, str]] = frozenset()
    # Posting-specific URL in comparison form, and its host
    url: str = ""
    host: str = ""
    # Company, title and complete location
    fallback: str = ""
    location: str = ""
    # Canonical ``provider|scope|ID`` requisition keys
    requisitions: frozenset[str] = frozenset()

    @property
    def identified(self) -> bool:
        return bool(self.native or self.linked or self.url)


def evidence(
    *,
    url: str,
    company: str,
    title: str,
    location: str,
    adapter: str = "",
    native_id: str = "",
    source_scope: str = "",
    requisitions: Iterable[str] = (),
    non_specific_urls: frozenset[str] = frozenset(),
    extra: object = None,
) -> Evidence:
    """Build evidence from a sighting's or a stored row's fields.

    ``native_id`` must come from an employer source; a job list's own listing
    number identifies the listing, not the employer's posting.
    """

    page = comparison_url(url, non_specific_urls=non_specific_urls)
    # A merged row may show a front end and keep the iCIMS page as a copy.
    linked = linked_ids(url, extra)
    keys = {key for key in requisitions if key}
    if url:
        keys.add(stable_requisition_key({"source_url": url}))
    keys.discard("")
    fallback = fallback_posting_key(
        {"company": company, "title": title, "location": location}
    )
    try:
        host = urlsplit(page).netloc
    except ValueError:
        host = ""
    return Evidence(
        native=native_ids(url, adapter=adapter, number=native_id, scope=source_scope),
        linked=linked,
        url=page,
        host=host,
        fallback=fallback,
        location=location,
        requisitions=frozenset(keys),
    )


def posting_evidence(
    job: Mapping[str, object],
    *,
    non_specific_urls: frozenset[str] = frozenset(),
) -> Evidence:
    """Evidence of one collected or analyzed job."""

    extra = job.get("extra")
    extra = extra if isinstance(extra, Mapping) else {}
    url = job.get("source_url")
    url = url if isinstance(url, str) else ""
    native_id = source_scope = ""
    if extra.get("source") == "direct":
        native_id = str(
            extra.get("source_requisition_id") or extra.get("source_id") or ""
        ).strip()
        source_scope = str(extra.get("source_scope") or "")
    row = {
        "company": str(job.get("company") or ""),
        "source_url": url,
        "extra": dict(extra),
    }
    return evidence(
        url=url,
        company=row["company"],
        title=str(job.get("title") or ""),
        location=str(job.get("location") or ""),
        adapter=str(extra.get("source_adapter") or ""),
        native_id=native_id,
        source_scope=source_scope,
        requisitions=(stable_requisition_key(row),),
        non_specific_urls=non_specific_urls,
        extra=extra,
    )


def content_requisition_keys(
    *,
    companies: Iterable[str],
    url: str,
    adapter: str = "",
    native_id: str = "",
    source_scope: str = "",
) -> frozenset[str]:
    """The scoped requisition keys a stored row's present content names.

    The same keys identity tracking records, so history can be checked against
    them within one provider and tenant. ``companies`` are the company's names,
    used as the scope when neither the URL nor the source states one.
    """

    keys = {stable_requisition_key({"source_url": url})} if url else set()
    if native_id:
        extra = {
            "source": "direct",
            "source_adapter": adapter,
            "source_requisition_id": native_id,
            "source_scope": source_scope,
        }
        keys.update(
            stable_requisition_key(
                {"company": company, "source_url": url, "extra": extra}
            )
            for company in companies
            if company
        )
    keys.discard("")
    return frozenset(keys)


def ids_contradict(incoming: Evidence, stored: Evidence) -> bool:
    """Whether the two carry IDs of one numbering scheme that disagree."""

    return _shared_ids(incoming, stored) is None


def compare(incoming: Evidence, stored: Evidence) -> str:
    """``SAME``, ``DIFFERENT`` or ``UNKNOWN``. A contradiction outweighs a match."""

    matched = _shared_ids(incoming, stored)
    if matched is None or (
        matched
        and separated_by_place(
            incoming.url,
            stored.url,
            incoming.linked,
            stored.linked,
            incoming.location,
            stored.location,
        )
    ):
        return DIFFERENT
    if matched or (incoming.url and incoming.url == stored.url):
        return SAME
    if (
        incoming.url
        and stored.url
        and incoming.host == stored.host
        and _different_pages(incoming.url, stored.url)
    ):
        # One site gives different openings different pages.
        return DIFFERENT
    if not incoming.identified and not stored.identified:
        return SAME if incoming.fallback == stored.fallback else UNKNOWN
    return UNKNOWN


def _shared_ids(incoming: Evidence, stored: Evidence) -> bool | None:
    return shared_ids(incoming.linked, incoming.native, stored.linked, stored.native)


def _different_pages(first: str, second: str) -> bool:
    """A different path, or one query parameter naming two different things.

    A parameter only one of the two carries says nothing either way.
    """

    one, two = urlsplit(first), urlsplit(second)
    if (one.path, one.fragment) != (two.path, two.fragment):
        return True
    mine, theirs = dict(parse_qsl(one.query)), dict(parse_qsl(two.query))
    return any(mine[name] != theirs[name] for name in mine.keys() & theirs.keys())


def recorded_verdict(incoming: Evidence, recorded: Iterable[str]) -> str:
    """Compare with requisition keys recorded earlier for a stored row.

    Used when the row's current content no longer carries a requisition.
    """

    def scoped(keys: Iterable[str]) -> dict[str, set[str]]:
        grouped: dict[str, set[str]] = {}
        for key in keys:
            scope, separator, _number = key.rpartition("|")
            if separator:
                grouped.setdefault(scope, set()).add(key)
        return grouped

    mine, theirs = scoped(incoming.requisitions), scoped(recorded)
    shared = set(mine) & set(theirs)
    if not shared:
        return UNKNOWN
    if any(mine[scope] & theirs[scope] for scope in shared):
        return SAME
    if any(
        is_truncated_requisition(old, new)
        for scope in shared
        for old in theirs[scope]
        for new in mine[scope]
    ):
        # Recorded by a release that cut the number short: proves neither.
        return UNKNOWN
    return DIFFERENT
