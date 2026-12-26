"""Prevent repeat alerts for one posting stored under several job rows.

One posting can be stored as several ``hosted_jobs`` rows (a direct and a
backstop copy, or a row per ``watcher_job_id`` it churned through), and each row
earns its own match and lifetime notification item. This guard stops the repeat
email. It does not stop the duplicate rows: it never writes a job, match,
identity, or existing notification, so every row and match stays as it was.

Before an alert or catch-up item is created, the guard compares its job with the
jobs that user already has a notification for at the same company. It reads
stored rows only, so it works whichever row exists and never depends on identity
ownership. Rows are the same posting on strong evidence:

* equal native requisition IDs inside one reliable hiring-system namespace (a
  direct row with exactly one adapter and no merged adapters);
* equal requisitions derived from both URLs, in one provider scope, when each
  is a posting ID of a recognized hiring system: read from that system's
  posting route (never a query value) and in the ID format it issues.

A URL by itself proves nothing, however specific it looks, and neither does an
ID on a site whose hiring system is not recognized. A derived requisition that
is no posting ID still conflicts with a different one, but it never proves.

A requisition number is only meaningful inside its provider and tenant, and a
posting page names one location. Equal numbers therefore stop proving a pair when
positive evidence conflicts: the two URLs name different hiring-system tenants or
providers (``scope_conflict``), or the pair is not on one page and its locations
are all readable places sharing none (``location_conflict``: one requisition
posted for Westlake and for Covington). A URL of an unrecognized hiring system
names no tenant, and missing, placeholder or unreadable location text never
conflicts and never adds proof either.

A URL, or a requisition derived from URLs, that the company's stored rows show
naming conflicting requisitions proves nothing for either row of a pair.

Title, company, and location never prove anything. Anything contradictory or
unproven notifies as before: a false suppression loses an alert for good, while
a missed one only repeats it. For the same reason a changed title (more than
added or dropped words) is withheld only with positive continuity: comparable
posting text with at least half its words shared, and no reliable absence of the
posting from its complete direct source between the two rows.

A requisition number also needs one scope (``scope_unknown``): one posting page;
or no differing stated ``source_scope``, and either one tenant named by both URLs
or one configured direct source showing both on one board or employer site. A
source key is a company and an adapter and proves no scope alone. And because job
rows are mutable while a sent alert
keeps no copy of what it said, a sent row counts only if identity tracking
recorded that requisition or page on it before the email went out
(``unverified_history``). The record must be in the same provider and tenant as
the row's content, and the row's recorded history must name no other posting.
Without identity tracking nothing is withheld.

Two rows whose URLs name different posting IDs are two postings here as they are
to collection and to the importer, whatever else agrees.

Only a notification already sent withholds an item. Sent is terminal, so no later
cancellation can leave the user with neither email. A pending notification may
still be cancelled and nothing would then recover its withheld twin, so pending
and same-run repeats are only reported (``deferred_*``) and still notify, in every
mode.

The reads are separate statements, so another transaction can replace a job row
between them. The last read therefore returns each compared row's version
(``xmin``) again, and a row that no longer has the version first read proves
nothing, so its pair notifies.

``HOSTED_NOTIFICATION_GUARD_SHADOW_ENABLED`` runs the guard in observation mode;
``HOSTED_NOTIFICATION_GUARD_ENABLED`` also applies its decisions, and only with
the shadow flag. Both are off unless explicitly true, and when off the
notification paths never call this module. The guard takes no lock in any mode:
it only reads, so it cannot block or deadlock another transaction, and two
concurrent paths at worst both notify. All work runs in a savepoint, so a failure
notifies as before and reports ``status=failed``. The result is one bounded
``HOSTED-NOTIFICATION-GUARD`` line of counts.
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property, lru_cache
from typing import NamedTuple
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

from sqlalchemy import and_, literal_column, select, tuple_
from sqlalchemy.orm import Session

from watcher.config import load_watchlist
from watcher.health.state import direct_health_key

from ..dedupe import (
    icims_posting,
    linked_ids,
    norm_location,
    norm_title,
    norm_url,
    numbering_site,
    posting_specific_url_key,
    shared_ids,
    stable_requisition_key,
    url_requisitions,
)
from ..posting_identity import content_requisition_keys
from ..places import (
    _fold,
    _places,
    _word_list,
    _words,
    indexes_share_no_place,
    place_index,
)
from .delivery_policy import ALERT_MAX_AGE, DELAYED_AFTER, put_off
from .models import (
    HostedJob,
    HostedJobIdentity,
    HostedNotificationBatch,
    HostedNotificationItem,
    HostedSourceObservation,
    UserJobMatch,
)

LOGGER = logging.getLogger(__name__)

SHADOW_FLAG_ENV = "HOSTED_NOTIFICATION_GUARD_SHADOW_ENABLED"
ENFORCE_FLAG_ENV = "HOSTED_NOTIFICATION_GUARD_ENABLED"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ENFORCED = "enforced"

SOURCE_IMPORT = "import"
SOURCE_CATCH_UP = "catch_up"

SAME = "same"
PROOF_REQUISITION = "requisition"
PROOF_DERIVED = "derived_requisition"
_PROOF_ORDER = (PROOF_REQUISITION, PROOF_DERIVED)

# Why compared rows did not prove one posting, each reported as ``reject_<name>``.
# Three need facts beyond the compared rows' identifiers.
REQUISITION_CONFLICT = "requisition_conflict"
DERIVED_CONFLICT = "derived_conflict"
SCOPE_CONFLICT = "scope_conflict"
LOCATION_CONFLICT = "location_conflict"
NATIVE_URL_DISAGREEMENT = "native_url_disagreement"
GENERIC_URL = "generic_url"
TITLE_ONLY = "title_only"
SHARED_URL = "shared_url"
AMBIGUOUS_REQUISITION = "ambiguous_requisition"
REQUISITION_REUSED = "requisition_reused"
RETITLE_UNCONFIRMED = "retitle_unconfirmed"
NO_EVIDENCE = "no_evidence"
SCOPE_UNKNOWN = "scope_unknown"
UNVERIFIED_HISTORY = "unverified_history"
_REJECTIONS = (
    REQUISITION_CONFLICT,
    DERIVED_CONFLICT,
    NATIVE_URL_DISAGREEMENT,
    GENERIC_URL,
    TITLE_ONLY,
    SHARED_URL,
    AMBIGUOUS_REQUISITION,
    REQUISITION_REUSED,
    RETITLE_UNCONFIRMED,
    SCOPE_CONFLICT,
    LOCATION_CONFLICT,
    SCOPE_UNKNOWN,
    UNVERIFIED_HISTORY,
)

# How an earlier notification counts. Only ``SENT`` withholds an item; a repeat of
# ``PENDING`` or ``SAME_RUN`` is reported, and the other two count for nothing.
SENT = "sent"
PENDING = "pending"
SAME_RUN = "same_run"
CANCELLED = "cancelled"
UNDELIVERABLE = "undeliverable"
_REPEAT_ORDER = (SENT, PENDING, SAME_RUN)
_LIVE_BATCH_STATUSES = frozenset({"pending", "processing"})

COUNTER_NAMES = (
    # What existing behavior would create against what this guard would.
    "existing_would_notify",
    "proposed_would_notify",
    "would_suppress",
    "suppressed",
    "catch_up_candidates",
    "catch_up_would_suppress",
    # Why ``would_suppress`` decided so; each suppression was against ``sent``.
    *(f"evidence_{proof}" for proof in _PROOF_ORDER),
    # Proven repeats that still notify, because the earlier item could yet be
    # cancelled. They count in ``proposed_would_notify``.
    "deferred_pending",
    "deferred_same_run",
    *(f"reject_{reason}" for reason in _REJECTIONS),
    "ignored_cancelled",
    "ignored_undeliverable",
    "no_prior",
    # Suppressions across a changed title with no evidence of reuse.
    "retitled",
)

_CHUNK = 500
# Posting text smaller than this says too little to compare.
_MIN_TEXT_TOKENS = 25
# Reposted text shares most of its words, even when lightly edited, and unrelated
# roles at one company share little beyond boilerplate. Across production's
# same-requisition rows, 91% of pairs share at least 90% and only 2% under half.
_DIFFERENT_TEXT_OVERLAP = 0.5
_YEAR = re.compile(r"(?:19|20)\d\d")
_MIN_ID_DIGITS = 3
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# The hiring systems whose URL-derived requisitions may prove a posting, with the
# posting-ID format each issues (as identity derivation stores it, case-folded),
# from its adapter and fixtures. Any other provider never proves, including
# ``url_fragment``: an ID in the fragment of a site whose hiring system is unknown.
_POSTING_ID_FORMATS = {
    # Adapters require canonical UUIDs (Ashby) or receive them (Lever).
    "ashby": re.compile(_UUID),
    "lever": re.compile(_UUID),
    # Numeric job IDs: Greenhouse ``/<board>/jobs/<id>``, Oracle Candidate
    # Experience ``/sites/<site>/job/<id>``, Google Careers (the segment after its
    # ``results`` route word), and classic iCIMS ``/jobs/<id>/<slug>/job``.
    "greenhouse": re.compile(r"\d+"),
    "oracle_hcm": re.compile(r"\d+"),
    "google_careers": re.compile(r"\d+"),
    "icims": re.compile(r"\d+"),
    # SmartRecruiters posting IDs are long numbers (15 digits in every fixture).
    "smartrecruiters": re.compile(r"\d{12,}"),
    # Workable shortcodes: ten hexadecimal characters after ``/j/``.
    "workable": re.compile(r"[0-9a-f]{10}"),
    # Workday: a letter prefix and digits, at the end of a ``/job/`` route.
    "workday": re.compile(r"[a-z]+\d[a-z0-9-]*"),
}
# Workday names one posting only under this path segment.
_WORKDAY_POSTING_ROUTE = "job"
# Route words of search and listing pages, never of one posting.
_SEARCH_ROUTE = re.compile(
    r"(?:(?:jobs?|careers?|positions?)[-_]?)?(?:search|results?|find|browse|listings?)"
    r"(?:[-_]?(?:jobs?|results?))?|keywords?|query"
)


def _flag_enabled(name: str) -> bool:
    raw = os.getenv(name)
    return raw is not None and raw.strip().casefold() in _TRUE_VALUES


def notification_guard_mode() -> str:
    """The configured mode. Only explicit true values turn anything on."""

    if not _flag_enabled(SHADOW_FLAG_ENV):
        return MODE_OFF
    return MODE_ENFORCED if _flag_enabled(ENFORCE_FLAG_ENV) else MODE_SHADOW


class Comparison(NamedTuple):
    outcome: str
    proof: str | None = None


@dataclass(frozen=True)
class PostingEvidence:
    """What one stored job row can prove about its posting."""

    # The native requisition ID, normalized. Evidence only with a ``namespace``.
    requisition: str = ""
    # The one hiring system that issued ``requisition``: set only for a direct row
    # that records exactly one adapter and no merged adapters.
    namespace: str = ""
    derived: str = ""
    # ``derived`` is a posting ID of a recognized hiring system, read from its
    # posting route. Otherwise it may still conflict, but it never proves.
    derived_names_posting: bool = False
    # Compared only to report why rows did not prove one posting: a URL by
    # itself never proves.
    url: str = ""
    # ``url`` when the URL names the posting itself (a recognized posting route, or
    # a posting-specific URL that carries the requisition), else empty: only such a
    # page is one posting, whatever its location text says.
    page: str = ""
    # The native requisition and the URL name different postings.
    contradicted: bool = False
    # The hiring-system tenant ``derived`` belongs to; requisition numbers repeat
    # across tenants. Empty when the URL names none.
    tenant: str = ""
    # The places the location text names, each as (city words in their order,
    # the region words it may be known by), when every entry reads as
    # ``City, Region``; empty for a missing, placeholder or abbreviated
    # location, which is no evidence either way.
    places: tuple[tuple[tuple[str, ...], frozenset[frozenset[str]]], ...] = ()
    title: str = ""
    location: str = ""
    title_tokens: frozenset[str] = frozenset()
    # The whole title, normalized only for Unicode form, case and spacing.
    title_text: str = ""
    # The health key of the direct source that saw the row (company and adapter).
    source: str = ""
    # The posting IDs the row's URL, and merged iCIMS copies, name.
    linked: frozenset[tuple[str, str, str]] = frozenset()
    # The board or employer site of the URL, and the scope the source states.
    site: str = ""
    scope: str = ""

    @cached_property
    def place_index(self) -> dict[tuple[str, ...], frozenset[frozenset[str]] | None]:
        return place_index(self.places)

    @property
    def native_key(self) -> tuple[str, str] | None:
        if self.namespace and self.requisition:
            return (self.namespace, self.requisition)
        return None


# Adapters whose native requisition number the guard may take as proof. Storing
# another adapter's name, or registering a new one, adds nothing here.
PROOF_ADAPTERS = frozenset(
    {"ashby", "greenhouse", "lever", "smartrecruiters", "workable", "workday"}
)


def native_namespace(metadata: object) -> str:
    """The reliable hiring-system namespace of a row's native requisition, or ``""``."""

    if not isinstance(metadata, Mapping):
        return ""
    if metadata.get("source_type") != "direct":
        return ""
    if metadata.get("merged_adapters") is not None:
        return ""
    adapter = metadata.get("adapter")
    if not isinstance(adapter, str):
        return ""
    adapter = adapter.strip().casefold()
    return adapter if adapter in PROOF_ADAPTERS else ""


def posting_evidence(
    requisition_id: object,
    application_url: str | None,
    *,
    title: str = "",
    location: str = "",
    namespace: str = "",
    source: str = "",
    extra: object = None,
) -> PostingEvidence:
    """Derive one row's evidence from the fields every hosted job stores."""

    requisition = re.sub(r"\s+", "", str(requisition_id or "")).casefold()
    raw_url = str(application_url or "")
    normalized = norm_url(raw_url)
    icims = _icims_requisition(normalized)
    derived = stable_requisition_key({"source_url": raw_url}) or icims
    specific = posting_specific_url_key({"source_url": raw_url})
    names_posting = _derived_names_posting(derived, raw_url)
    url = specific or normalized
    return PostingEvidence(
        requisition=requisition,
        namespace=namespace if requisition else "",
        derived=derived,
        derived_names_posting=names_posting,
        url=url,
        page=_page(url, specific, names_posting, requisition, raw_url),
        contradicted=bool(namespace) and _contradicts(requisition, derived),
        tenant=_tenant(derived, normalized, names_posting),
        places=_places(location),
        title=norm_title(title),
        location=norm_location(location),
        title_tokens=_words(title),
        title_text=" ".join(_fold(title).split()),
        source=source,
        linked=linked_ids(raw_url, extra),
        site=numbering_site(raw_url),
        scope=_source_scope(extra),
    )


def _source_scope(metadata: object) -> str:
    scope = metadata.get("source_scope") if isinstance(metadata, Mapping) else None
    return scope.strip().casefold() if isinstance(scope, str) else ""


def compare_postings(candidate: PostingEvidence, prior: PostingEvidence) -> Comparison:
    """Whether two rows of one company provably name one posting. Pure.

    Native IDs only compare inside one reliable hiring-system namespace; in
    different or unreliable namespaces they prove nothing and conflict with
    nothing, so URL-derived identity decides.
    """

    first, second = candidate.native_key, prior.native_key
    if first and second and first[0] == second[0]:
        if first[1] != second[1]:
            return Comparison(REQUISITION_CONFLICT)
        if _tenants_differ(candidate, prior):
            # The same number in another tenant or provider is another number.
            return Comparison(SCOPE_CONFLICT)
        if _derived_differ(candidate, prior) or _linked_differ(candidate, prior):
            # Equal native IDs vetoed by differing URL-derived IDs in one scope: the
            # derived conflict is the reason, whether or not a URL contradicts its row.
            return Comparison(DERIVED_CONFLICT)
        if _locations_conflict(candidate, prior):
            return Comparison(LOCATION_CONFLICT)
        if not _scopes_agree(candidate, prior):
            # A requisition number is only meaningful inside its tenant, and an
            # unknown tenant is not an agreeing one.
            return Comparison(SCOPE_UNKNOWN)
        return Comparison(SAME, PROOF_REQUISITION)

    same_url = bool(candidate.url) and candidate.url == prior.url
    same_derived = bool(candidate.derived) and candidate.derived == prior.derived
    contradicted = candidate.contradicted or prior.contradicted
    if contradicted and (same_url or same_derived):
        return Comparison(NATIVE_URL_DISAGREEMENT)
    if (
        not contradicted
        and same_derived
        and candidate.derived_names_posting
        and prior.derived_names_posting
    ):
        if _linked_differ(candidate, prior):
            return Comparison(DERIVED_CONFLICT)
        if _locations_conflict(candidate, prior):
            return Comparison(LOCATION_CONFLICT)
        return Comparison(SAME, PROOF_DERIVED)
    # Reported whether or not a native ID contradicts either row's URL.
    if _derived_differ(candidate, prior):
        return Comparison(DERIVED_CONFLICT)
    if same_url:
        # One URL, or one derived ID that is no posting ID, proves nothing.
        return Comparison(GENERIC_URL)
    if (
        candidate.title
        and candidate.location
        and candidate.title == prior.title
        and candidate.location == prior.location
    ):
        return Comparison(TITLE_ONLY)
    return Comparison(NO_EVIDENCE)


def _derived_differ(first: PostingEvidence, second: PostingEvidence) -> bool:
    return bool(
        first.derived
        and second.derived
        and first.derived != second.derived
        and _scope(first.derived) == _scope(second.derived)
    )


def _linked_differ(first: PostingEvidence, second: PostingEvidence) -> bool:
    """The URL contradiction collection and the importer apply."""

    return shared_ids(first.linked, frozenset(), second.linked, frozenset()) is None


def _tenants_differ(first: PostingEvidence, second: PostingEvidence) -> bool:
    """Both URLs name a tenant, and not the same one."""

    return bool(first.tenant and second.tenant and first.tenant != second.tenant)


def _scopes_agree(first: PostingEvidence, second: PostingEvidence) -> bool:
    """Both show one posting page; or their sources state no different scope,
    and both URLs name one tenant, or one configured direct source, stating one
    scope or none, shows both on one board or employer site.

    A source key names a company and an adapter, which may span several tenants
    and sites, so by itself it never proves the scope of a number.
    """

    if first.page and first.page == second.page:
        return True
    if first.scope and second.scope and first.scope != second.scope:
        return False
    if first.tenant and first.tenant == second.tenant:
        return True
    return (
        bool(first.source)
        and first.source == second.source
        and first.scope == second.scope
        and bool(first.site)
        and first.site == second.site
    )


def _locations_conflict(first: PostingEvidence, second: PostingEvidence) -> bool:
    """Different pages whose readable places share none.

    One posting-specific page is one posting, whatever its location text says; a
    URL that names no posting (a search or landing page) is not one page. Anything
    unreadable on either side is no evidence of a conflict.
    """

    if not first.places or not second.places:
        return False
    if first.page and first.page == second.page:
        return False
    return indexes_share_no_place(first.place_index, second.place_index)


def _page(url: str, specific: str, names_posting: bool, requisition: str, raw_url: str) -> str:
    """``url`` when it names the posting itself, else ``""``.

    A recognized posting route does. Otherwise a posting-specific URL does only
    when it carries the row's own requisition, which a search or listing route
    never does however specific it looks.
    """

    if names_posting:
        return url
    if not requisition:
        return ""
    icims = _icims_requisition(norm_url(raw_url))
    if icims and icims.rsplit("|", 1)[-1] == requisition:
        return url  # A posting route even when its number looks like a year.
    if not specific:
        return ""
    try:
        parts = urlsplit(raw_url if "://" in raw_url else f"https://{raw_url}")
        path = unquote(parts.path).casefold()
        query = parse_qs(parts.query)
    except ValueError:
        return ""
    segments = [segment for segment in path.split("/") if segment]
    if any(_SEARCH_ROUTE.fullmatch(segment) for segment in segments[:-1]):
        return ""  # A search route: its last segment is a keyword, not a posting.
    carries = rf"(?<![a-z0-9]){re.escape(requisition)}(?![a-z0-9])"
    if re.search(carries, path):
        return url
    # An embedded Greenhouse board names its posting by the gh_jid parameter.
    if any(value.strip().casefold() == requisition for value in query.get("gh_jid", ())):
        return url
    return ""


def _tenant(derived: str, normalized_url: str, names_posting: bool) -> str:
    """The tenant a URL-derived requisition belongs to, or ``""``.

    Workday names its tenant by the first label of the host; the derived scope
    also carries a site or locale path segment, which is not part of it.
    """

    workday = _workday_tenant(normalized_url)
    if workday:
        return workday
    # Only an ID read from a recognized provider's posting route names a tenant.
    # An unrecognized provider (a fragment ID on a custom site) names none, and
    # neither does an ID a query value supplies: the scope of such a URL is its
    # host (a hosting platform or a custom domain), not a board.
    return _scope(derived) if names_posting else ""


def _workday_tenant(normalized_url: str) -> str:
    """``workday|<tenant>``: the host's first label on ``myworkdayjobs.com``, the
    path segment after ``/recruiting/`` on ``myworkdaysite.com``."""

    try:
        parts = urlsplit(normalized_url)
        host = (parts.hostname or "").casefold()
    except ValueError:
        return ""
    if host.endswith(".myworkdayjobs.com"):
        label = host.partition(".")[0]
        return f"workday|{label}" if label else ""
    if host.endswith(".myworkdaysite.com"):
        segments = [segment.casefold() for segment in parts.path.split("/") if segment]
        if "recruiting" in segments[:-1]:
            tenant = segments[segments.index("recruiting") + 1]
            return f"workday|{tenant}"
    return ""


def _icims_requisition(normalized_url: str) -> str:
    """The guard's iCIMS requisition, scoped to the portal host: one posting on
    two portals proves nothing and simply notifies. Only the full route counts:
    telling postings apart takes less than withholding an alert."""

    found = icims_posting(normalized_url, with_slug=True)
    return f"icims|{found[0]}|{found[1]}" if found else ""


def _scope(requisition_key: str) -> str:
    return requisition_key.rsplit("|", 1)[0]


def _contradicts(requisition: str, derived: str) -> bool:
    if not requisition or not derived:
        return False
    native_id = derived.rsplit("|", 1)[-1]
    return not re.search(
        rf"(?<![a-z0-9]){re.escape(native_id)}(?![a-z0-9])", requisition
    )


def _is_id_token(token: str) -> bool:
    """At least three digits once year-like numbers are removed: no year, page,
    or short count is an ID, and no word without digits is."""

    return sum(c in "0123456789" for c in _YEAR.sub("", token.casefold())) >= _MIN_ID_DIGITS


def _derived_names_posting(derived: str, raw_url: str) -> bool:
    """Whether a URL-derived requisition is a posting ID of a recognized hiring
    system: in the format that system issues, and read from its posting route.

    The route is the URL without its query and fragment: an ID that only a query
    value (``gh_jid``) or a fragment supplies never proves. iCIMS IDs are read by
    this module from the path alone.
    """

    if not derived:
        return False
    provider = derived.split("|", 1)[0]
    native_id = derived.rsplit("|", 1)[-1]
    posting_id = _POSTING_ID_FORMATS.get(provider)
    if posting_id is None or not posting_id.fullmatch(native_id):
        return False
    if not _is_id_token(native_id):
        return False
    if provider == "icims":
        return True
    text = raw_url.strip()
    try:
        parts = urlsplit(text if "://" in text else f"https://{text}")
    except ValueError:
        return False
    route = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    if stable_requisition_key({"source_url": route}) != derived:
        return False
    if provider == "workday":
        segments = [s.casefold() for s in parts.path.split("/") if s]
        return _WORKDAY_POSTING_ROUTE in segments[:-1]
    return True


def title_changed(first: PostingEvidence, second: PostingEvidence) -> bool:
    """Whether titles differ by more than added or dropped words.

    Not a similarity score, which would call an ordinary retitle a new job: this
    only opens the question, and reuse still needs evidence of its own.
    """

    a, b = first.title_tokens, second.title_tokens
    if not a or not b:
        # A title without a single word gives no basis for "only words were added":
        # anything but the identical title counts as changed, so only text can withhold.
        return first.title_text != second.title_text
    return not (a <= b or b <= a)


def retitle_verdict(
    first: PostingEvidence,
    second: PostingEvidence,
    *,
    first_text: str | None = None,
    second_text: str | None = None,
    absence: bool = False,
) -> str | None:
    """What a proven pair's changed title means. Pure.

    ``None`` when the pair may be withheld: the title did not change, or both
    rows have comparable text that overlaps by at least half and no reliable
    absence lies between them. ``REQUISITION_REUSED`` for a reliable absence or
    text overlapping under half; ``RETITLE_UNCONFIRMED`` when either row lacks
    comparable text. The older row is ``first``.
    """

    if not title_changed(first, second):
        return None
    if absence:
        return REQUISITION_REUSED
    a, b = _text_tokens(first_text), _text_tokens(second_text)
    if len(a) < _MIN_TEXT_TOKENS or len(b) < _MIN_TEXT_TOKENS:
        return RETITLE_UNCONFIRMED
    if len(a & b) / len(a | b) < _DIFFERENT_TEXT_OVERLAP:
        return REQUISITION_REUSED
    return None


def _text_tokens(text: str | None) -> frozenset[str]:
    return _words(text)


@dataclass(frozen=True)
class NotificationGuardReport:
    """Bounded, privacy-safe outcome of one guarded path: counts only."""

    mode: str
    status: str = "ok"
    counters: Mapping[str, int] = field(default_factory=dict)

    def lines(self) -> list[str]:
        prefix = f"HOSTED-NOTIFICATION-GUARD mode={self.mode} status={self.status}"
        if self.status != "ok":
            return [prefix]
        return [
            " ".join(
                (
                    prefix,
                    *(f"{name}={int(self.counters.get(name, 0))}" for name in COUNTER_NAMES),
                )
            )
        ]


@dataclass(frozen=True)
class _Job:
    id: uuid.UUID
    evidence: PostingEvidence
    direct: bool
    source_key: str | None
    first_seen_at: datetime
    last_direct_seen_at: datetime | None
    version: str
    # The scoped requisition keys the row's content names now.
    requisitions: frozenset[str] = frozenset()


@dataclass
class _Candidate:
    match_id: uuid.UUID
    user_id: uuid.UUID
    company_id: str
    job: _Job


@dataclass
class _Prior:
    job: _Job
    status: str
    # When the alert went out, for a sent one.
    sent_at: datetime | None = None


class NotificationGuard:
    """Decides which of a path's new items repeat an existing notification.

    One instance covers one transaction. A recoverable failure of the guard's own
    work rolls back its savepoint, reports ``status=failed``, and withholds nothing
    from that call or any later one. Errors that are not the guard's own (the
    caller's pending writes failing to flush, or the savepoint itself failing)
    propagate unchanged.
    """

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.status = "ok"
        self.counters: Counter[str] = Counter()
        self.suppressed_match_ids: list[uuid.UUID] = []

    def report(self) -> NotificationGuardReport:
        return NotificationGuardReport(
            mode=self.mode,
            status=self.status,
            counters={name: self.counters[name] for name in COUNTER_NAMES},
        )

    def log(self) -> None:
        """Emit the line from a process that does not print a summary.

        A warning, because the API process configures no ``app`` logger and
        would otherwise discard it.
        """

        if self.status != "ok" or self.counters["existing_would_notify"]:
            for line in self.report().lines():
                LOGGER.warning("%s", line)

    def evaluate(
        self,
        db: Session,
        match_ids: Iterable[uuid.UUID],
        *,
        source: str,
        now: datetime,
    ) -> frozenset[uuid.UUID]:
        """The matches to skip. Always empty unless enforcing."""

        unique_ids = list(dict.fromkeys(match_ids))
        if not unique_ids or self.status != "ok":
            return frozenset()
        # The caller's pending writes flush here, outside the recovery below, so
        # their errors propagate exactly as they would without the guard.
        db.flush()
        nested = db.begin_nested()
        # SQLAlchemy may defer the SAVEPOINT until the connection is first used;
        # emit it now, so a savepoint failure is never mistaken for the guard's.
        db.connection()
        counters: Counter[str] = Counter()
        try:
            suppressed = self._decide(db, unique_ids, source, now, counters)
        except Exception as exc:  # noqa: BLE001 - never fail the transaction
            nested.rollback()
            self._fail(exc)
            return frozenset()
        nested.commit()
        self.counters.update(counters)
        if self.mode != MODE_ENFORCED:
            return frozenset()
        self.suppressed_match_ids.extend(suppressed)
        return frozenset(suppressed)

    def _fail(self, exc: Exception) -> None:
        LOGGER.warning("Notification guard failed open (%s).", type(exc).__name__)
        self.status = "failed"

    def _decide(
        self,
        db: Session,
        match_ids: Sequence[uuid.UUID],
        source: str,
        now: datetime,
        counters: Counter[str],
    ) -> list[uuid.UUID]:
        candidates = _load_candidates(db, match_ids)
        priors = _load_priors(db, candidates, now)
        context = _load_context(db, candidates, priors)

        suppressed: list[uuid.UUID] = []
        same_run: dict[tuple[uuid.UUID, str], list[_Prior]] = defaultdict(list)
        for candidate in sorted(candidates, key=lambda item: str(item.match_id)):
            key = (candidate.user_id, candidate.company_id)
            earlier = [
                prior
                for prior in (*priors.get(key, ()), *same_run[key])
                if prior.job.id != candidate.job.id
            ]
            verdict = _verdict(candidate, earlier, context)
            counters["existing_would_notify"] += 1
            if source == SOURCE_CATCH_UP:
                counters["catch_up_candidates"] += 1
            if verdict.repeat_of != SENT:
                _count_notified(counters, earlier, verdict)
                same_run[key].append(_Prior(candidate.job, SAME_RUN))
                continue
            suppressed.append(candidate.match_id)
            counters["would_suppress"] += 1
            if self.mode == MODE_ENFORCED:
                counters["suppressed"] += 1
            if source == SOURCE_CATCH_UP:
                counters["catch_up_would_suppress"] += 1
            counters[f"evidence_{verdict.proof}"] += 1
            if verdict.retitled:
                counters["retitled"] += 1
        return suppressed


@dataclass
class _Verdict:
    proof: str | None = None
    repeat_of: str | None = None
    retitled: bool = False
    # One ``reject_*`` / ``ignored_*`` counter name per prior that explains why
    # that prior did not withhold; counted only when no prior was a proven repeat.
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Context:
    """Facts about a compared pair beyond its identifiers."""

    # Jobs owning two requisitions in one provider scope, which a legacy
    # overwrite left naming more than one posting.
    ambiguous: frozenset[uuid.UUID] = frozenset()
    # ``(company, url)`` pairs that conflicting requisitions at the company share.
    shared_urls: frozenset[tuple[str, str]] = frozenset()
    # ``(company, derived requisition)`` pairs that rows with conflicting native
    # requisitions at the company carry, on one URL or on several.
    shared_derived: frozenset[tuple[str, str]] = frozenset()
    # What a changed title means for a proven pair: the reason it does not
    # continue the posting. Pairs that may be withheld are absent.
    retitles: Mapping[frozenset[uuid.UUID], str] = field(default_factory=dict)
    # Jobs replaced while the guard was reading, whose facts may mix two versions.
    rewritten: frozenset[uuid.UUID] = frozenset()
    # Each sent job's recorded requisitions and URLs: ``(kind, key, first seen)``.
    recorded: Mapping[uuid.UUID, Sequence[tuple[str, str, datetime]]] = field(
        default_factory=dict
    )


def _verdict(
    candidate: _Candidate,
    earlier: Sequence[_Prior],
    context: _Context,
) -> _Verdict:
    verdict = _Verdict()
    repeats: list[tuple[int, int, bool]] = []
    for prior in earlier:
        outcome, proof = compare_postings(candidate.job.evidence, prior.job.evidence)
        if outcome != SAME:
            if outcome != NO_EVIDENCE:
                verdict.reasons.append(f"reject_{outcome}")
            continue
        pair = frozenset((candidate.job.id, prior.job.id))
        if pair & context.rewritten:
            continue  # No evidence at all, so no reason is counted either.
        if proof == PROOF_DERIVED and _names_conflicting_requisitions(
            candidate.company_id, (candidate.job.evidence, prior.job.evidence), context
        ):
            verdict.reasons.append(f"reject_{SHARED_URL}")
        elif candidate.job.id in context.ambiguous or prior.job.id in context.ambiguous:
            verdict.reasons.append(f"reject_{AMBIGUOUS_REQUISITION}")
        elif pair in context.retitles:
            verdict.reasons.append(f"reject_{context.retitles[pair]}")
        elif prior.status == SENT and not _held_when_sent(prior, context):
            verdict.reasons.append(f"reject_{UNVERIFIED_HISTORY}")
        elif prior.status in _REPEAT_ORDER:
            repeats.append(
                (
                    _REPEAT_ORDER.index(prior.status),
                    _PROOF_ORDER.index(proof),
                    title_changed(candidate.job.evidence, prior.job.evidence),
                )
            )
        else:
            verdict.reasons.append(f"ignored_{prior.status}")
    if repeats:
        status_rank, proof_rank, retitled = min(repeats)
        verdict.repeat_of = _REPEAT_ORDER[status_rank]
        verdict.proof = _PROOF_ORDER[proof_rank]
        verdict.retitled = retitled
    return verdict


def _held_when_sent(prior: _Prior, context: _Context) -> bool:
    """Whether the sent row is known to have shown this posting when it was sent.

    Job rows are mutable and a sent alert keeps no copy of what it said, so the
    row's present content is evidence only if identity tracking recorded that
    requisition, in the same provider and tenant, or that page on the row before
    the email went out. History that also names another posting leaves what was
    sent unknown. No record, or one made afterwards, proves nothing.
    """

    if prior.sent_at is None:
        return False
    history = context.recorded.get(prior.job.id, ())
    page = prior.job.evidence.url
    named = url_requisitions(page)

    def this_posting(kind: str, key: str) -> bool:
        if kind == "requisition":
            return key in prior.job.requisitions
        return key == page or bool(named & url_requisitions(key))

    if not all(this_posting(kind, key) for kind, key, _seen in history):
        return False
    return any(first_seen_at <= prior.sent_at for _kind, _key, first_seen_at in history)


def _names_conflicting_requisitions(
    company_id: str, pair: Sequence[PostingEvidence], context: _Context
) -> bool:
    """Whether a URL of either row, or its derived requisition, is known to name
    conflicting requisitions at the company, so it proves nothing for this pair."""

    return any(
        (company_id, evidence.url) in context.shared_urls
        or (evidence.derived and (company_id, evidence.derived) in context.shared_derived)
        for evidence in pair
    )


def _count_notified(
    counters: Counter[str],
    earlier: Sequence[_Prior],
    verdict: _Verdict,
) -> None:
    counters["proposed_would_notify"] += 1
    if not earlier:
        counters["no_prior"] += 1
    if verdict.repeat_of is not None:
        counters[f"deferred_{verdict.repeat_of}"] += 1
        return
    for reason in verdict.reasons:
        counters[reason] += 1


def _job(row) -> _Job:
    metadata = row.source_metadata if isinstance(row.source_metadata, Mapping) else {}
    return _Job(
        id=row.job_id,
        evidence=posting_evidence(
            metadata.get("requisition_id"),
            row.application_url,
            title=row.title,
            location=row.location,
            namespace=native_namespace(metadata),
            source=(row.source_key or "") if metadata.get("source_type") == "direct" else "",
            extra=metadata,
        ),
        requisitions=_content_keys(row, metadata),
        direct=metadata.get("source_type") == "direct",
        source_key=row.source_key,
        first_seen_at=row.first_seen_at,
        last_direct_seen_at=row.last_direct_seen_at,
        version=row.row_version,
    )


def _content_keys(row, metadata: Mapping[str, object]) -> frozenset[str]:
    direct = metadata.get("source_type") == "direct"
    return content_requisition_keys(
        companies=(row.company_id, row.company_name),
        url=row.application_url or "",
        adapter=str(metadata.get("adapter") or ""),
        native_id=str(metadata.get("requisition_id") or "") if direct else "",
        source_scope=str(metadata.get("source_scope") or ""),
    )


# PostgreSQL gives a row a new ``xmin`` each time it is updated.
_ROW_VERSION = literal_column("hosted_jobs.xmin")

_JOB_COLUMNS = (
    HostedJob.id.label("job_id"),
    HostedJob.company_id,
    HostedJob.company_name,
    HostedJob.title,
    HostedJob.location,
    HostedJob.application_url,
    HostedJob.source_metadata,
    HostedJob.source_key,
    HostedJob.first_seen_at,
    HostedJob.last_direct_seen_at,
    _ROW_VERSION.label("row_version"),
)


def _chunks(values: Sequence, size: int = _CHUNK) -> Iterable[Sequence]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _load_candidates(db: Session, match_ids: Sequence[uuid.UUID]) -> list[_Candidate]:
    candidates: list[_Candidate] = []
    for chunk in _chunks(match_ids):
        rows = db.execute(
            select(UserJobMatch.id, UserJobMatch.user_id, *_JOB_COLUMNS)
            .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
            .where(UserJobMatch.id.in_(chunk))
        )
        candidates.extend(
            _Candidate(row.id, row.user_id, row.company_id, _job(row)) for row in rows
        )
    return candidates


def _load_priors(
    db: Session,
    candidates: Sequence[_Candidate],
    now: datetime,
) -> dict[tuple[uuid.UUID, str], list[_Prior]]:
    """Each candidate's user's notifications at the candidate's company."""

    # Imported here because ``catch_up`` imports this module.
    from .catch_up import unconfirmed_job_ids

    wanted = sorted(
        {(candidate.user_id, candidate.company_id) for candidate in candidates},
        key=lambda key: (str(key[0]), key[1]),
    )
    rows = []
    for chunk in _chunks(wanted):
        rows.extend(
            db.execute(
                select(
                    UserJobMatch.user_id,
                    UserJobMatch.no_longer_matches_at,
                    UserJobMatch.dismissed_at,
                    UserJobMatch.applied_at,
                    *_JOB_COLUMNS,
                    HostedJob.is_open,
                    HostedNotificationItem.created_at.label("item_created_at"),
                    HostedNotificationItem.status.label("item_status"),
                    HostedNotificationItem.sent_at.label("item_sent_at"),
                    HostedNotificationBatch.status.label("batch_status"),
                    HostedNotificationBatch.kind.label("batch_kind"),
                    HostedNotificationBatch.due_at.label("batch_due_at"),
                    HostedNotificationBatch.next_attempt_at.label("batch_next_attempt_at"),
                    HostedNotificationBatch.last_error_code.label("batch_error_code"),
                    HostedNotificationBatch.user_id.label("batch_user_id"),
                )
                .select_from(HostedNotificationItem)
                .join(UserJobMatch, UserJobMatch.id == HostedNotificationItem.user_job_match_id)
                .join(HostedJob, HostedJob.id == UserJobMatch.job_id)
                .join(
                    HostedNotificationBatch,
                    HostedNotificationBatch.id == HostedNotificationItem.batch_id,
                )
                .where(
                    tuple_(UserJobMatch.user_id, HostedJob.company_id).in_(
                        [tuple(key) for key in chunk]
                    )
                )
            )
        )
    unconfirmed = unconfirmed_job_ids(
        db,
        [
            row.job_id
            for row in rows
            if row.item_status == "pending" and _checked_for_listing(row, now)
        ],
        now=now,
    )
    priors: dict[tuple[uuid.UUID, str], list[_Prior]] = defaultdict(list)
    for row in rows:
        priors[(row.user_id, row.company_id)].append(
            _Prior(_job(row), _prior_status(row, unconfirmed, now), row.item_sent_at)
        )
    return priors


def _held_back(row, now: datetime) -> bool:
    return now - row.batch_due_at >= DELAYED_AFTER


def _checked_for_listing(row, now: datetime) -> bool:
    """Whether the worker would confirm the posting is still listed."""

    return row.batch_kind == "catch_up" or _held_back(row, now)


def _prior_status(row, unconfirmed: set[uuid.UUID], now: datetime) -> str:
    """How an earlier item counts, matching what the worker would do with it.

    Failed and uncertain batches leave their items pending for good, and the
    worker cancels the rest at send time, so neither promises an email. An item
    counts as sent only inside a sent batch: a sent item in any other batch is
    inconsistent history, and only an email both records confirm may withhold.
    The worker addresses a batch to the batch's user, so an item in a batch of
    another user than its match's never shows what the match's user was sent.
    """

    if row.batch_user_id != row.user_id:
        return UNDELIVERABLE
    if row.item_status == "sent":
        return SENT if row.batch_status == "sent" else UNDELIVERABLE
    if row.item_status != "pending":
        return CANCELLED
    if (
        row.batch_status not in _LIVE_BATCH_STATUSES
        or row.no_longer_matches_at is not None
        or row.dismissed_at is not None
        or not row.is_open
        or now - row.item_created_at >= ALERT_MAX_AGE
        or (
            row.applied_at is not None
            and put_off(row.batch_due_at, row.batch_next_attempt_at, row.batch_error_code, now)
        )
        # The worker checks listing confirmation for catch-up digests and for
        # alerts that were held back.
        or (_checked_for_listing(row, now) and row.job_id in unconfirmed)
    ):
        return UNDELIVERABLE
    return PENDING


def _load_context(
    db: Session,
    candidates: Sequence[_Candidate],
    priors: Mapping[tuple[uuid.UUID, str], Sequence[_Prior]],
) -> _Context:
    """Read what only compared pairs that look the same need, and only for them."""

    jobs: dict[uuid.UUID, _Job] = {}
    url_companies: set[str] = set()
    retitled: set[frozenset[uuid.UUID]] = set()
    by_key: dict[tuple[uuid.UUID, str], list[_Candidate]] = defaultdict(list)
    for candidate in candidates:
        by_key[(candidate.user_id, candidate.company_id)].append(candidate)
    for key, group in by_key.items():
        others = [prior.job for prior in priors.get(key, ())]
        others.extend(item.job for item in group)
        for candidate in group:
            for other in others:
                if other.id == candidate.job.id:
                    continue
                outcome, proof = compare_postings(candidate.job.evidence, other.evidence)
                if outcome != SAME:
                    continue
                jobs[candidate.job.id] = candidate.job
                jobs[other.id] = other
                if proof == PROOF_DERIVED:
                    url_companies.add(candidate.company_id)
                if title_changed(candidate.job.evidence, other.evidence):
                    retitled.add(frozenset((candidate.job.id, other.id)))
    shared_urls, shared_derived = _shared_identifiers(db, url_companies)
    retitles = _retitle_rejections(db, jobs, retitled)
    # This must stay the last read: a row that still has the version first read was
    # then unchanged during every read above.
    ambiguous, recorded, versions = _identities_and_versions(db, set(jobs))
    first_reads = [candidate.job for candidate in candidates]
    first_reads.extend(prior.job for group in priors.values() for prior in group)
    return _Context(
        ambiguous=ambiguous,
        recorded=recorded,
        shared_urls=shared_urls,
        shared_derived=shared_derived,
        retitles=retitles,
        rewritten=frozenset(
            job.id
            for job in first_reads
            if job.id in jobs and job.version != versions.get(job.id)
        ),
    )


def _retitle_rejections(
    db: Session,
    jobs: Mapping[uuid.UUID, _Job],
    retitled: set[frozenset[uuid.UUID]],
) -> dict[frozenset[uuid.UUID], str]:
    """Why each changed-title pair may not be withheld. Pairs that may are absent."""

    if not retitled:
        return {}
    texts = _posting_texts(db, {job_id for pair in retitled for job_id in pair})
    pairs = [tuple(sorted((jobs[a], jobs[b]), key=_age)) for a, b in map(tuple, retitled)]
    observations = _absence_observations(db, pairs)
    rejections: dict[frozenset[uuid.UUID], str] = {}
    for older, newer in pairs:
        verdict = retitle_verdict(
            older.evidence,
            newer.evidence,
            first_text=texts.get(older.id),
            second_text=texts.get(newer.id),
            absence=_reliable_absence(older, newer, observations),
        )
        if verdict is not None:
            rejections[frozenset((older.id, newer.id))] = verdict
    return rejections


def _age(job: _Job) -> tuple[datetime, str]:
    return (job.first_seen_at, str(job.id))


def _posting_texts(db: Session, job_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    ordered = sorted(job_ids, key=str)
    texts: dict[uuid.UUID, str] = {}
    for chunk in _chunks(ordered):
        for job_id, description, requirements in db.execute(
            select(HostedJob.id, HostedJob.description, HostedJob.requirements).where(
                HostedJob.id.in_(chunk)
            )
        ):
            texts[job_id] = f"{description or ''}\n{requirements or ''}"
    return texts


def _absence_window(older: _Job, newer: _Job) -> tuple[str, datetime, datetime] | None:
    if not (older.direct and older.source_key and older.last_direct_seen_at):
        return None
    if older.last_direct_seen_at >= newer.first_seen_at:
        return None
    return (older.source_key, older.last_direct_seen_at, newer.first_seen_at)


@lru_cache(maxsize=1)
def filtered_inventory_prefixes() -> tuple[str, ...]:
    """Sources that read only part of what they list. A TalentBrew sitemap walk
    opens early-career addresses only, so a posting that was renamed, or whose
    page was missing, can be listed still although it was not returned."""

    return tuple(
        direct_health_key(company.name, company.ats).rsplit(":", 1)[0] + ":"
        for company in load_watchlist().companies
        if company.talentbrew_listing
    )


def _absence_observations(
    db: Session, pairs: Sequence[tuple[_Job, _Job]]
) -> dict[str, list[datetime]]:
    """When each older row's direct source reliably reported a complete inventory.

    Only an attempted, successful, complete observation of the direct source
    counts: a failed, incomplete, truncated, degraded or unknown one, or a
    backstop feed's, says nothing about the posting. Nor does a source that
    reads only part of what it lists.
    """

    partial = filtered_inventory_prefixes()
    windows = [
        w
        for w in (_absence_window(o, n) for o, n in pairs)
        if w and not w[0].startswith(partial)
    ]
    if not windows:
        return {}
    earliest = min(window[1] for window in windows)
    latest = max(window[2] for window in windows)
    times: dict[str, list[datetime]] = defaultdict(list)
    for chunk in _chunks(sorted({window[0] for window in windows})):
        for source_key, observed_at in db.execute(
            select(HostedSourceObservation.source_key, HostedSourceObservation.observed_at)
            .where(
                HostedSourceObservation.source_key.in_(chunk),
                HostedSourceObservation.source_kind == "direct",
                HostedSourceObservation.attempted.is_(True),
                HostedSourceObservation.succeeded.is_(True),
                HostedSourceObservation.complete.is_(True),
                HostedSourceObservation.incomplete.is_not(True),
                HostedSourceObservation.truncated.is_not(True),
                HostedSourceObservation.degraded.is_not(True),
                HostedSourceObservation.observed_at > earliest,
                HostedSourceObservation.observed_at < latest,
            )
            .order_by(HostedSourceObservation.observed_at)
        ):
            times[source_key].append(observed_at)
    return times


def _reliable_absence(
    older: _Job, newer: _Job, observations: Mapping[str, Sequence[datetime]]
) -> bool:
    window = _absence_window(older, newer)
    if window is None:
        return False
    source_key, after, before = window
    return any(after < observed < before for observed in observations.get(source_key, ()))


def _identities_and_versions(
    db: Session, job_ids: set[uuid.UUID]
) -> tuple[
    frozenset[uuid.UUID],
    dict[uuid.UUID, list[tuple[str, str, datetime]]],
    dict[uuid.UUID, str],
]:
    """Which jobs own two requisitions in one provider scope, the requisitions and
    URLs recorded for each, and every job's row version now. One statement per
    chunk answers all three; a deleted row has none."""

    ordered = sorted(job_ids, key=str)
    scopes: dict[tuple[uuid.UUID, str], int] = Counter()
    recorded: dict[uuid.UUID, list[tuple[str, str, datetime]]] = defaultdict(list)
    versions: dict[uuid.UUID, str] = {}
    for chunk in _chunks(ordered):
        for job_id, version, kind, key, first_seen_at in db.execute(
            select(
                HostedJob.id,
                _ROW_VERSION,
                HostedJobIdentity.kind,
                HostedJobIdentity.identity_key,
                HostedJobIdentity.first_seen_at,
            )
            .outerjoin(
                HostedJobIdentity,
                and_(
                    HostedJobIdentity.job_id == HostedJob.id,
                    HostedJobIdentity.kind.in_(("requisition", "url")),
                ),
            )
            .where(HostedJob.id.in_(chunk))
        ):
            versions[job_id] = version
            if key is None:
                continue
            recorded[job_id].append((kind, key, first_seen_at))
            if kind == "requisition":
                scopes[(job_id, _scope(key))] += 1
    ambiguous = frozenset(
        job_id for (job_id, _scope_key), count in scopes.items() if count > 1
    )
    return ambiguous, recorded, versions


def _shared_identifiers(
    db: Session, company_ids: set[str]
) -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]]:
    """URLs and URL-derived requisitions known to name conflicting requisitions.

    A URL is shared when rows on it carry conflicting identifiers: native IDs
    compare only inside one hiring system, URL-derived IDs only inside one
    provider scope, and a row's own native and derived identifiers are one
    requisition, so they never conflict with each other. A derived requisition is
    shared when the rows carrying it, on any of the company's URLs, carry
    conflicting native IDs in one hiring system.
    """

    if not company_ids:
        return frozenset(), frozenset()
    by_url: dict[tuple[str, str], dict[tuple[str, str], set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    by_derived: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    for chunk in _chunks(sorted(company_ids)):
        for company_id, url, metadata in db.execute(
            select(
                HostedJob.company_id, HostedJob.application_url, HostedJob.source_metadata
            ).where(
                HostedJob.company_id.in_(chunk),
                HostedJob.application_url.is_not(None),
            )
        ):
            stored = metadata if isinstance(metadata, Mapping) else {}
            evidence = posting_evidence(
                stored.get("requisition_id"), url, namespace=native_namespace(stored)
            )
            if not evidence.url:
                continue
            seen = by_url[(company_id, evidence.url)]
            if evidence.native_key:
                seen[("native", evidence.namespace)].add(evidence.requisition)
            if evidence.derived:
                seen[("derived", _scope(evidence.derived))].add(evidence.derived)
                if evidence.native_key:
                    by_derived[(company_id, evidence.derived)][evidence.namespace].add(
                        evidence.requisition
                    )
    return (
        _conflicting(by_url),
        _conflicting(by_derived),
    )


def _conflicting(groups: Mapping[tuple[str, str], Mapping]) -> frozenset[tuple[str, str]]:
    return frozenset(
        key for key, values in groups.items() if any(len(ids) > 1 for ids in values.values())
    )
