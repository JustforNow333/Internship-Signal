"""Duplicate detection, posting identity, and source-aware merging.

Watcher rows use the strongest reliable identity available: a stable
source-native requisition/posting ID, then a posting-specific normalized URL,
then normalized company/title/location. Plain CSV rows naturally use the latter
two levels. Similar titles alone never establish duplication.

When duplicates collide we keep the first row and copy any fields the kept row
was missing — duplicates often disagree on which columns they bothered to fill
in. The first-row rule is intentional because watcher direct-source rows are
fed before GitHub backstop rows, preserving the direct source tag.
"""

import hashlib
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Mapping
from typing import NamedTuple
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

# Re-exported for existing callers; these identity primitives are owned by the
# neutral domain package that watcher consumers import directly.
from internship_signal.domain.identity import (
    _TRACKING_QUERY_KEYS,
    _squash,
    norm_company,
    norm_title,
    norm_url,
)

from .normalize import CANONICAL_COLUMNS
from .places import locations_share_no_place

_ATS_ADAPTERS = frozenset(
    {
        "ashby",
        "greenhouse",
        "lever",
        "oracle_hcm",
        "smartrecruiters",
        "talentbrew",
        "workable",
        "workday",
    }
)
_POSTING_ID_QUERY_KEYS = frozenset(
    {
        "gh_jid",
        "jid",
        "job_id",
        "jobid",
        "posting_id",
        "postingid",
        "req_id",
        "reqid",
        "requisition_id",
        "requisitionid",
    }
)
# Oracle Fusion HCM Candidate Experience hosts: `<pod>.fa.oraclecloud.com` or
# the regional `<pod>.fa.<region>.oraclecloud.com` (for example `us2`, `ocs`).
_ORACLE_HCM_HOST = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+fa(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)?"
    r"\.oraclecloud\.com"
)
# Oracle requisition IDs are numeric; requiring a digit keeps route words such
# as `preview` or `apply` from ever becoming an identity.
_ORACLE_HCM_REQUISITION_ID = re.compile(r"(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9][A-Za-z0-9_-]*")
_GENERIC_TERMINAL_SEGMENTS = frozenset(
    {
        "career",
        "careers",
        "early-career",
        "early-careers",
        "intern",
        "internship",
        "internships",
        "job",
        "jobs",
        "join-us",
        "openings",
        "opportunities",
        "positions",
        "results",
        "roles",
        "search",
        "students",
        "university",
    }
)
_GENERIC_PATH_MARKERS = (
    "/job-search",
    "/jobs/search",
    "/search-jobs",
    "/search-results",
)
_SEARCH_QUERY_KEYS = frozenset(
    {
        "keyword",
        "keywords",
        "location",
        "q",
        "query",
        "search",
    }
)
_FRAGMENT_POSTING_ROUTES = frozenset(
    {"job", "jobs", "position", "positions", "role", "roles"}
)
# Query parameters that change how a page is shown, never which posting it is.
_PRESENTATION_QUERY_KEYS = frozenset({"lang", "locale", "mobile", "needsredirect"})
_APPLY_SEGMENTS = frozenset({"apply", "application"})
_LOCALE_SEGMENT = re.compile(r"[a-z]{2}-[A-Za-z]{2}")
# Providers whose requisition numbers repeat between employers or instances.
_TENANT_SCOPED = frozenset({"workday", "oracle_hcm", "url_fragment"})
# Some tenants number requisitions without a letter prefix. Five digits or more,
# so a year in a title is never read as one.
_WORKDAY_NUMERIC_REQUISITION = re.compile(r"_(\d{5,}(?:-\d+)?)$")
# Workday marks a repost with a short suffix. A longer one, or one after a year,
# is the requisition's own serial number ("R2026-1423", "202611-129010").
_REPOST_SUFFIX = re.compile(r"(?<=\d)-\d{1,2}$")
_YEAR_STEM = re.compile(r"[a-z]*(?:(?:19|20)\d\d(?:0[1-9]|1[0-2])?|2\d)", re.IGNORECASE)
_MAX_ALTERNATE_POSTINGS = 10
# iCIMS posting pages end in ``/job``, which reads as a generic segment.
_ICIMS_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.icims\.com")
_ICIMS_PATH = re.compile(r"/jobs/(\d+)(/[^/]+)?/job")


def norm_location(loc: str) -> str:
    # Compare on the city token only: "New York, NY" == "new york".
    return _squash((loc or "").split(",")[0])


def _fragment_posting_id(url: str) -> str:
    """Extract only an explicitly recognized posting ID from a URL fragment."""

    try:
        fragment = unquote(urlsplit(str(url or "").strip()).fragment).strip()
    except (TypeError, ValueError):
        return ""
    if not fragment:
        return ""

    fragment_path, separator, fragment_query = fragment.partition("?")
    query_text = fragment_query if separator else fragment
    if query_text.startswith("?"):
        query_text = query_text[1:]
    for key, value in parse_qsl(query_text, keep_blank_values=True):
        if key.casefold() in _POSTING_ID_QUERY_KEYS and value.strip():
            return value.strip()

    path_segments = [segment.strip() for segment in fragment_path.split("/")]
    if path_segments and not path_segments[0]:
        path_segments = path_segments[1:]
    if (
        len(path_segments) == 2
        and path_segments[0].casefold() in _FRAGMENT_POSTING_ROUTES
        and path_segments[1]
    ):
        return path_segments[1]
    return ""


def _fragment_url_requisition(url: str) -> tuple[str, str, str] | None:
    native_id = _fragment_posting_id(url)
    normalized = norm_url(url)
    if not native_id or not normalized:
        return None
    try:
        parts = urlsplit(normalized)
        host = (parts.hostname or "").casefold()
        if not host:
            return None
        port = parts.port
    except (TypeError, ValueError):
        return None
    normalized_host = f"{host}:{port}" if port is not None else host
    scope_material = "\0".join(
        (normalized_host, parts.path or "/", parts.query)
    )
    scope = hashlib.sha256(scope_material.encode("utf-8")).hexdigest()
    return "url_fragment", scope, native_id


def _normalized_posting_url(url: str) -> str:
    """Normalize a URL and retain only a recognized posting fragment ID."""

    normalized = norm_url(url)
    fragment_id = _fragment_posting_id(url)
    if not normalized or not fragment_id:
        return normalized
    normalized_id = re.sub(r"\s+", "", fragment_id).casefold()
    return f"{normalized}#posting_id={quote(normalized_id, safe='')}"


def canonical_key(row: dict) -> str:
    return "|".join([norm_company(row.get("company", "")), norm_title(row.get("title", "")), norm_location(row.get("location", ""))])


def fallback_posting_key(row: dict) -> str:
    """Return the conservative company/title/location posting identity.

    This is intentionally separate from ``canonical_key`` so historical job
    IDs remain stable. Posting identity retains programming-language markers
    that materially distinguish titles and uses the complete location rather
    than the historical city-only representation.
    """

    return "|".join(
        [
            norm_company(row.get("company", "")),
            _fallback_title(row.get("title", "")),
            _fallback_location(row.get("location", "")),
        ]
    )


def _fallback_title(title: str) -> str:
    protected = re.sub(
        r"(?<![a-z0-9])c\s*\+\+(?![a-z0-9+])",
        " cplusplus ",
        str(title or ""),
        flags=re.I,
    )
    protected = re.sub(
        r"(?<![a-z0-9])c\s*#(?![a-z0-9#])",
        " csharp ",
        protected,
        flags=re.I,
    )
    squashed = _squash(protected)
    retained = _non_latin_title_text(protected)
    if not retained:
        return squashed
    return f"{squashed} {retained}".strip()


def _non_latin_title_text(title: str) -> str:
    """Return the deterministic non-Latin text that ASCII squashing discards.

    ``_squash`` keeps only ``[a-z0-9]``, so a wholly non-Latin title collapsed to
    an empty fallback component and every such posting at one company/location
    shared a single identity. Accented Latin text is unaffected: combining marks
    are stripped first, so "café" still normalizes to "caf" exactly as before and
    existing fallback keys for Latin titles stay byte-identical. This is an exact
    normalization, not fuzzy matching -- distinct scripts stay distinct.
    """

    decomposed = unicodedata.normalize("NFKD", str(title or "")).casefold()
    without_marks = "".join(
        character
        for character in decomposed
        if not unicodedata.combining(character)
    )
    retained = [
        character
        for character in without_marks
        if character.isalnum() and not character.isascii()
    ]
    return unicodedata.normalize("NFKC", "".join(retained))


def _fallback_location(location: str) -> str:
    return _squash(location)


def job_id(row: dict) -> str:
    """Stable id derived from content, so shortlists survive re-ingestion."""
    return hashlib.sha1(canonical_key(row).encode("utf-8")).hexdigest()[:10]


def analyzed_job_ids(rows) -> list[str]:
    """Return deterministic unique IDs for canonical-identity collisions.

    The historical 10-character ID remains unchanged unless multiple retained
    postings share it. Distinct watcher postings can legitimately have the same
    historical normalized company, title, and location, so colliding rows with
    unique posting identities receive a deterministic suffix derived from the
    strongest available identity.

    If a collision group lacks unique strong identities, its legacy IDs are
    left intact so downstream structural validation continues to reject the
    ambiguous collection instead of inventing identity.
    """

    ordered_rows = list(rows)
    legacy_ids = [job_id(row) for row in ordered_rows]
    counts = Counter(legacy_ids)
    if not any(count > 1 for count in counts.values()):
        return legacy_ids

    non_specific_urls = non_specific_posting_urls(ordered_rows)
    grouped_indexes: dict[str, list[int]] = defaultdict(list)
    for index, legacy_id in enumerate(legacy_ids):
        if counts[legacy_id] > 1:
            grouped_indexes[legacy_id].append(index)

    resolved = list(legacy_ids)
    for legacy_id, indexes in grouped_indexes.items():
        identities = [
            posting_identity_key(
                ordered_rows[index],
                non_specific_urls=non_specific_urls,
            )
            for index in indexes
        ]
        if not all(identities):
            continue
        shared = Counter(identities)
        # One requisition posted for two places keeps both openings apart by page.
        identities = [
            f"{identity}|page|{page_mark(ordered_rows[index].get('source_url', ''))}"
            if shared[identity] > 1
            else identity
            for index, identity in zip(indexes, identities)
        ]
        # Rows dedupe kept apart by source ID, tenant or site differ only there;
        # failing that, by where they are listed. One shared ID would reject
        # the whole collection.
        for mark in (_native_mark, _row_mark):
            repeated = Counter(identities)
            identities = [
                f"{identity}|{mark(ordered_rows[index])}"
                if repeated[identity] > 1
                else identity
                for index, identity in zip(indexes, identities)
            ]
        if len(set(identities)) != len(identities):
            continue
        for index, identity in zip(indexes, identities):
            digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
            resolved[index] = f"{legacy_id}-{digest}"
    return resolved


def _native_mark(row: dict) -> str:
    """Tells apart two source postings that show one page."""

    found = direct_native_ids(row.get("source_url", ""), row.get("extra"))
    return "native|" + ",".join(
        sorted(
            f"{item.adapter}:{item.number}@{item.board}#{item.scope}" for item in found
        )
    )


def _row_mark(row: dict) -> str:
    return f"row|{row.get('source_url', '')}|{_fallback_location(row.get('location', ''))}"


def stable_requisition_key(row: dict) -> str:
    """Return a normalized, source-scoped stable requisition identity."""

    extra = row.get("extra")
    if not isinstance(extra, dict):
        extra = {}
    preserved = str(extra.get("posting_requisition_key") or "").strip()
    if preserved:
        return preserved

    source_url = row.get("source_url", "")
    url_identity = _ats_url_requisition(source_url)
    fragment_identity = _fragment_url_requisition(source_url)
    source_adapter = str(extra.get("source_adapter") or "").strip().casefold()
    source_system = str(extra.get("source_system") or "").strip().casefold()
    native_id = str(extra.get("source_requisition_id") or "").strip()
    if not native_id and extra.get("source") == "direct" and source_adapter in _ATS_ADAPTERS:
        native_id = str(extra.get("source_id") or "").strip()

    if native_id:
        provider = (
            source_system
            or (url_identity[0] if url_identity else "")
            or source_adapter
            or "source_native"
        )
        if provider:
            scope = (
                url_identity[1]
                if url_identity and url_identity[0] == provider
                else _squash(str(extra.get("source_scope") or ""))
                or norm_company(row.get("company", ""))
            )
            return _requisition_key(provider, scope, native_id)

    if url_identity:
        return _requisition_key(*url_identity)
    if fragment_identity:
        return _requisition_key(*fragment_identity)
    return ""


def is_posting_specific_url(url: str) -> bool:
    """Conservatively distinguish posting URLs from landing/search URLs."""

    raw_url = url
    normalized = norm_url(raw_url)
    if not normalized:
        return False
    try:
        parts = urlsplit(normalized)
        segments = [
            unquote(segment).strip().casefold()
            for segment in parts.path.split("/")
            if unquote(segment).strip()
        ]
        query = {
            key.casefold(): value
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
        }
    except (TypeError, ValueError):
        return False

    if _ats_url_requisition(normalized) or _fragment_url_requisition(raw_url):
        return True
    if any(key in _POSTING_ID_QUERY_KEYS and str(value).strip() for key, value in query.items()):
        return True

    path = "/" + "/".join(segments)
    if any(marker in path for marker in _GENERIC_PATH_MARKERS):
        return False
    if any(key in _SEARCH_QUERY_KEYS for key in query):
        return False
    if not segments or segments[-1] in _GENERIC_TERMINAL_SEGMENTS:
        return False
    if (
        any(
            segment in {"early-career", "early-careers", "internships", "students", "university"}
            for segment in segments[:-1]
        )
        and not re.search(r"\d", segments[-1])
        and segments[-2] not in {"job", "jobs", "position", "positions", "roles"}
    ):
        return False
    if len(segments) >= 2 and segments[-2] in {"job", "jobs", "position", "positions", "roles"}:
        return True
    if len(segments) >= 2:
        return True
    terminal = segments[-1]
    return bool(
        re.search(r"\d", terminal)
        or (
            "-" in terminal
            and any(token in terminal for token in ("engineer", "intern", "developer", "analyst"))
        )
    )


def non_specific_posting_urls(rows) -> frozenset[str]:
    """Return generic URLs, including URLs shared by distinct requisitions."""

    requisitions_by_url: dict[str, set[str]] = defaultdict(set)
    non_specific: set[str] = set()
    for row in rows:
        raw_url = row.get("source_url", "")
        normalized = _normalized_posting_url(raw_url)
        if not normalized:
            continue
        if not is_posting_specific_url(raw_url) and not icims_posting(raw_url):
            non_specific.add(normalized)
        requisition = stable_requisition_key(row)
        if requisition:
            requisitions_by_url[normalized].add(_comparable_requisition(requisition))
    non_specific.update(
        url
        for url, requisitions in requisitions_by_url.items()
        if len(requisitions) > 1
    )
    return frozenset(non_specific)


def posting_specific_url_key(
    row: dict,
    *,
    non_specific_urls: frozenset[str] = frozenset(),
) -> str:
    raw_url = row.get("source_url", "")
    normalized = _normalized_posting_url(raw_url)
    if not normalized or normalized in non_specific_urls:
        return ""
    return normalized if is_posting_specific_url(raw_url) else ""


def posting_identity_key(
    row: dict,
    *,
    non_specific_urls: frozenset[str] = frozenset(),
) -> str:
    """Return the strongest notification/dedupe identity for one posting."""

    requisition = stable_requisition_key(row)
    if requisition:
        return f"requisition|{requisition}"
    url = posting_specific_url_key(row, non_specific_urls=non_specific_urls)
    if url:
        return f"url|{url}"
    fallback = fallback_posting_key(row)
    return f"fallback|{fallback}" if fallback.strip("|") else ""


def icims_posting(url: str, *, with_slug: bool = False) -> tuple[str, str] | None:
    """``(portal host, posting number)`` of an iCIMS posting page, else ``None``.

    Feeds link most postings without the title slug. ``with_slug`` accepts only
    the full ``/jobs/<number>/<slug>/job`` route.
    """

    try:
        parts = urlsplit(norm_url(url))
        host = (parts.hostname or "").casefold()
    except (TypeError, ValueError):
        return None
    match = _ICIMS_PATH.fullmatch(parts.path)
    if parts.scheme != "https" or not match or not _ICIMS_HOST.fullmatch(host):
        return None
    if with_slug and not match.group(2):
        return None
    return host, match.group(1)


def icims_linked(row_url: object, extra: object = None) -> frozenset[tuple[str, str, str]]:
    """The iCIMS postings a row links: its own page and its merged copies'.

    An iCIMS page is not compared as a URL, because a career-site front end of
    the same posting has another address. Posting numbers are what differ.
    """

    urls = [row_url]
    if isinstance(extra, Mapping):
        urls += [
            item.get("url")
            for item in extra.get("alternate_postings") or ()
            if isinstance(item, Mapping)
        ]
    found = (icims_posting(url) for url in urls if isinstance(url, str) and url)
    return frozenset(("icims", *posting) for posting in found if posting)


def page_mark(url: str) -> str:
    """What tells one posting page from another, or ``""``.

    Second addresses stay apart here: these marks are part of stored job IDs, and a merged copy's own page is kept.
    """

    return comparison_url(url, second_addresses=False) or ":".join(icims_posting(url) or ())


# One employer's posting pages under a second address, which job lists link. Only comparisons use this; stored links
# and IDs keep the address they were collected with. It counts only for a link that names one posting the way that
# employer's own adapter writes it. A link without one clear posting number is compared exactly as before, so two
# openings can never become one page.
_POSTING_NUMBER = re.compile(r"[1-9][0-9]*")
_IBM_LISTED_PATH, _IBM_OWN_PATH = "/en_US/careers/JobDetail", "/careers/JobDetail"
_SIEMENS_LISTED_PATH = re.compile(r"/en_US/externaljobs/JobDetail/[1-9][0-9]{0,17}")


def _employer_page(url: str, netloc: str, path: str) -> tuple[str, str]:
    """``(host, path)`` of the employer's own page when ``url`` is the listed address of one posting."""

    try:
        raw = urlsplit(str(url or "").strip())
    except ValueError:
        return netloc, path
    if raw.scheme.casefold() != "https" or raw.netloc.casefold() != netloc or raw.fragment:
        return netloc, path
    # What the link itself says: blank and repeated values count, tracking and presentation parameters do not.
    query = [
        (name, value)
        for name, value in parse_qsl(raw.query, keep_blank_values=True)
        if not name.casefold().startswith("utm_")
        and name.casefold() not in _TRACKING_QUERY_KEYS | _PRESENTATION_QUERY_KEYS
    ]
    if netloc == "careers.ibm.com" and path == _IBM_LISTED_PATH:
        if len(query) == 1 and query[0][0] == "jobId" and _POSTING_NUMBER.fullmatch(query[0][1]):
            return netloc, _IBM_OWN_PATH
    elif netloc == "siemens.avature.net" and not query and _SIEMENS_LISTED_PATH.fullmatch(path):
        return "jobs.siemens.com", path
    return netloc, path


# Further second addresses job lists use for postings an employer's own adapter stores under another one. Each was
# seen storing one posting twice, and each names a posting by the number the employer's own address carries.
_SECOND_HOSTS = {
    "careers-ice.icims.com": "careers.ice.com",
    "careers-sig.icims.com": "careers.sig.com",
    "ice.jibeapply.com": "careers.ice.com",
    "se.jibeapply.com": "careers.se.com",
}
# The career sites built on iCIMS that the watched employers' own adapter stores postings under. Their front end adds
# icims=1 to a posting's address. On any other host that parameter is left as part of the address.
_ICIMS_CAREER_SITES = frozenset({
    "careers.amd.com", "careers.docusign.com", "careers.garmin.com", "careers.ice.com", "careers.jhuapl.edu",
    "careers.rivian.com", "careers.se.com", "careers.sig.com", "githubinc.jibeapply.com", "jobs.aon.com", "jobs.zs.com",
})
_PORTAL_PATH = re.compile(r"/jobs/([1-9][0-9]*)(?:/[^/]+)?/job")
_FRONT_END_PATH = re.compile(r"/jobs/[1-9][0-9]*")
_TIKTOK_SEARCH_PATH = re.compile(r"/search/([1-9][0-9]*)")
_BYTEDANCE_SECOND_PATH = re.compile(r"/en/position/([1-9][0-9]*)/detail")
_FRONT_END_FLAG = [("icims", "1")]


def own_address(url: str) -> str:
    """The employer's own address of a posting linked under a known second one, else ``url`` unchanged."""

    try:
        raw = urlsplit(str(url or "").strip())
    except ValueError:
        return url
    netloc = raw.netloc.casefold()
    if raw.scheme.casefold() != "https" or raw.fragment or not netloc:
        return url
    # Workday serves a tenant's site under any capitalization of its name.
    if netloc.endswith(".myworkdayjobs.com"):
        segments = raw.path.split("/")
        if "job" not in segments[2:]:
            return url
        site = segments.index("job", 2) - 1
        segments[site] = segments[site].casefold()
        return urlunsplit((raw.scheme, raw.netloc, "/".join(segments), raw.query, ""))
    query = [
        (name, value)
        for name, value in parse_qsl(raw.query, keep_blank_values=True)
        if not name.casefold().startswith("utm_")
        and name.casefold() not in _TRACKING_QUERY_KEYS | _PRESENTATION_QUERY_KEYS
    ]
    path = raw.path.rstrip("/")
    own = _SECOND_HOSTS.get(netloc)
    if own and netloc.endswith(".icims.com"):
        portal = _PORTAL_PATH.fullmatch(path)
        return f"https://{own}/jobs/{portal[1]}" if portal and not query else url
    flagged = netloc in _ICIMS_CAREER_SITES and query == _FRONT_END_FLAG
    if _FRONT_END_PATH.fullmatch(path) and (flagged or (own and query in ([], _FRONT_END_FLAG))):
        return f"https://{own or netloc}{path}"
    if query:
        return url
    if netloc == "lifeattiktok.com" and (number := _TIKTOK_SEARCH_PATH.fullmatch(path)):
        return f"https://lifeattiktok.com/position/{number[1]}/detail"
    if netloc == "jobs.bytedance.com" and (number := _BYTEDANCE_SECOND_PATH.fullmatch(path)):
        return f"https://joinbytedance.com/position/{number[1]}/detail"
    return url


def comparison_url(
    url: str,
    *,
    non_specific_urls: frozenset[str] = frozenset(),
    aliases: bool = True,
    second_addresses: bool = True,
) -> str:
    """A posting-specific URL without locale, presentation or apply-page parts."""

    if aliases and second_addresses:
        url = own_address(url)
    key = posting_specific_url_key(
        {"source_url": url}, non_specific_urls=non_specific_urls
    )
    if not key:
        return ""
    try:
        parts = urlsplit(key)
    except ValueError:
        return key
    segments = [segment for segment in parts.path.split("/") if segment]
    if (
        parts.netloc.endswith(".myworkdayjobs.com")
        and len(segments) > 1
        and _LOCALE_SEGMENT.fullmatch(segments[0])
    ):
        segments = segments[1:]
    if len(segments) > 1 and segments[-1].casefold() in _APPLY_SEGMENTS:
        segments = segments[:-1]
    query = [
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if name.casefold() not in _PRESENTATION_QUERY_KEYS
    ]
    netloc, path = parts.netloc, "/" + "/".join(segments)
    if aliases:
        netloc, path = _employer_page(url, netloc, path)
    return urlunsplit(
        (
            parts.scheme,
            netloc,
            path,
            urlencode(query),
            parts.fragment,
        )
    )


def url_requisitions(url: str) -> frozenset[tuple[str, str, str]]:
    """The requisition or posting IDs a URL itself names, with their tenant.

    For comparison only: stored requisition keys come from
    ``stable_requisition_key`` and keep their own, narrower scope.
    """

    found: set[tuple[str, str, str]] = set()
    icims = icims_posting(url)
    if icims:
        found.add(("icims", *icims))
    parsed = _ats_url_requisition(url) or _fragment_url_requisition(url)
    if parsed:
        provider, scope, number = parsed
        tenant = scope.split(":", 1)[0].casefold() if provider in _TENANT_SCOPED else ""
        found.add((provider, tenant, number.casefold()))
    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").casefold()
        segments = [segment for segment in parts.path.split("/") if segment]
        if (
            not parsed
            and host.endswith(".myworkdayjobs.com")
            and "job" in segments[:-1]
        ):
            numbered = _WORKDAY_NUMERIC_REQUISITION.search(segments[-1])
            if numbered:
                number = _without_repost_suffix(numbered.group(1))
                found.add(("workday", host.split(".", 1)[0], number))
        for name, value in parse_qsl(parts.query):
            key, number = name.casefold(), value.strip().casefold()
            if key == "gh_jid" and number:
                # Greenhouse's own job ID, on whichever site embeds the board.
                found.add(("greenhouse", "", number))
            elif key in _POSTING_ID_QUERY_KEYS and number:
                # Other sites number their own pages: comparable on one host only.
                found.add((f"query:{key}@{host}", host, number))
    except ValueError:
        pass
    return frozenset(found)


# Subdomain names a site uses interchangeably for its own careers pages.
_CAREERS_SUBDOMAINS = frozenset({"www", "careers", "career", "jobs", "job", "apply"})
_BOARD_HOSTS = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
    "jobs.smartrecruiters.com": "smartrecruiters",
    "apply.workable.com": "workable",
}


class NativeId(NamedTuple):
    """An employer source's own posting number, with what it is a number of."""

    adapter: str
    number: str
    # The hiring-system tenant or site the posting's page is on, "" without one.
    board: str
    # The scope the source itself states, "" when it states none.
    scope: str = ""


def posting_board(url: str) -> str:
    """The hiring-system tenant, or else the site, that numbered a page's posting.

    Outside a hiring system a landing or search page is not a posting page: it
    matches neither one of its site's postings nor a missing link.
    """

    try:
        parts = urlsplit(norm_url(url))
        host = (parts.hostname or "").casefold()
    except (TypeError, ValueError):
        return ""
    if not host:
        return ""
    segments = [
        unquote(segment).strip().casefold()
        for segment in parts.path.split("/")
        if segment.strip()
    ]
    if host.endswith(".myworkdayjobs.com"):
        return f"workday:{host.partition('.')[0]}"
    if host.endswith(".myworkdaysite.com") and "recruiting" in segments[:-1]:
        return f"workday:{segments[segments.index('recruiting') + 1]}"
    provider = _BOARD_HOSTS.get(host)
    if provider and segments:
        tenant = segments[0]
        if tenant == "embed":
            tenant = dict(parse_qsl(parts.query)).get("for", "").casefold()
        if tenant:
            return f"{provider}:{tenant}"
    labels = host.split(".")
    if len(labels) > 2 and labels[0] in _CAREERS_SUBDOMAINS:
        labels = labels[1:]
    kind = "site" if is_posting_specific_url(url) else "landing"
    return f"{kind}:{'.'.join(labels)}"


# Hosts of these domains serve many employers, told apart only inside the link.
_HIRING_PLATFORM_DOMAINS = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "smartrecruiters.com",
    "workable.com",
    "myworkdayjobs.com",
    "myworkdaysite.com",
)


def numbering_site(url: str) -> str:
    """The hiring-system board or employer's own site a link is on, or ``""``.

    A hiring platform's host with no board in the link is shared by its
    employers, so it is nobody's site.
    """

    kind, _, name = posting_board(url).partition(":")
    if kind not in ("site", "landing"):
        return f"{kind}:{name}" if name else ""
    shared = any(
        name == domain or name.endswith(f".{domain}")
        for domain in _HIRING_PLATFORM_DOMAINS
    )
    return "" if shared else name


def source_number(number: object) -> str:
    """A source's posting number as numbers are compared: spacing and case are
    how it was written, not part of it."""

    return re.sub(r"\s+", "", str(number or "")).casefold()


def native_ids(
    url: str, *, adapter: str = "", number: str = "", scope: str = ""
) -> frozenset[NativeId]:
    """An employer source's posting number in its scope, when it gives one."""

    cleaned = source_number(number)
    if not cleaned:
        return frozenset()
    return frozenset(
        {
            NativeId(
                str(adapter or "").strip().casefold(),
                cleaned,
                posting_board(url),
                str(scope or "").strip().casefold(),
            )
        }
    )


def direct_native_ids(url: str, extra: object) -> frozenset[NativeId]:
    """``native_ids`` of a collected row; a job list's numbers name its listings."""

    if not isinstance(extra, Mapping) or extra.get("source") != "direct":
        return frozenset()
    return native_ids(
        url,
        adapter=str(extra.get("source_adapter") or ""),
        number=str(
            extra.get("source_requisition_id") or extra.get("source_id") or ""
        ),
        scope=str(extra.get("source_scope") or ""),
    )


def other_scope(first: frozenset[NativeId], second: frozenset[NativeId]) -> bool:
    """Both give a source ID, and nothing shows the two are one numbering.

    A company-wide key built from such IDs is no proof: another tenant or site
    may well have issued the same number.
    """

    return bool(first and second) and not any(
        _same_numbering(mine, theirs) for mine in first for theirs in second
    )


def linked_ids(url: str, extra: object = None) -> frozenset[tuple[str, str, str]]:
    """Every ID the row's page, and its merged copies' iCIMS pages, name."""

    return url_requisitions(url) | icims_linked(url, extra)


def _same_numbering(first: NativeId, second: NativeId) -> bool:
    """Whether the two numbers come from one sequence, as far as both can show."""

    if first.adapter and second.adapter and first.adapter != second.adapter:
        return False
    if first.board != second.board:
        return False
    if first.scope == second.scope:
        return True
    # A scope only one side states adds nothing where a board or posting page
    # already places the number; where nothing does, it is not agreement.
    one_sided = not (first.scope and second.scope)
    return one_sided and bool(first.board) and not first.board.startswith("landing:")


def shared_ids(
    first_linked: frozenset[tuple[str, str, str]],
    first_native: frozenset[NativeId],
    second_linked: frozenset[tuple[str, str, str]],
    second_native: frozenset[NativeId],
) -> bool | None:
    """``True`` if an ID agrees, ``False`` if none compare, ``None`` if one differs.

    ``None`` is a positive contradiction: collection, persistence and the
    notification guard must all treat such a pair as two postings.
    """

    matched = False
    for provider in {item[0] for item in first_linked} & {
        item[0] for item in second_linked
    }:
        mine = {(tenant, number) for p, tenant, number in first_linked if p == provider}
        theirs = {
            (tenant, number) for p, tenant, number in second_linked if p == provider
        }
        if not mine & theirs:
            return None
        matched = True
    comparable = [
        (first.number, second.number)
        for first in first_native
        for second in second_native
        if _same_numbering(first, second)
    ]
    if comparable:
        if not any(first == second for first, second in comparable):
            return None
        matched = True
    return matched


def separated_by_place(
    first_url: str,
    second_url: str,
    first_linked: frozenset[tuple[str, str, str]],
    second_linked: frozenset[tuple[str, str, str]],
    first_location: str,
    second_location: str,
) -> bool:
    """Whether one requisition was posted separately for two places.

    Needs different pages and two readable locations with no place in common.
    A posting ID that both URLs name outside Workday is one posting page, so
    there the location text is only text.
    """

    if not first_url or not second_url or first_url == second_url:
        return False
    if any(provider != "workday" for provider, _tenant, _number in first_linked & second_linked):
        return False
    return locations_share_no_place(first_location, second_location)


def _same_workday_requisition(
    first_linked: frozenset[tuple[str, str, str]],
    second_linked: frozenset[tuple[str, str, str]],
    requisition_keys: tuple[str, str],
) -> bool:
    """One tenant's requisition behind two career sites, locales or reposts."""

    numbers = {
        number for provider, _tenant, number in first_linked & second_linked
        if provider == "workday"
    }
    # A source's own ID is taken as written: only a URL's suffix marks a repost.
    return bool(numbers) and all(
        not key or key.rsplit("|", 1)[-1] in numbers for key in requisition_keys
    )


def posting_match_reason(
    first: dict,
    second: dict,
    *,
    non_specific_urls: frozenset[str] = frozenset(),
) -> str | None:
    """Return the shared identity tier, or ``None`` for distinct postings."""

    first_raw_url = first.get("source_url", "")
    second_raw_url = second.get("source_url", "")
    first_ids = linked_ids(first_raw_url, first.get("extra"))
    second_ids = linked_ids(second_raw_url, second.get("extra"))
    first_native = direct_native_ids(first_raw_url, first.get("extra"))
    second_native = direct_native_ids(second_raw_url, second.get("extra"))
    if shared_ids(first_ids, first_native, second_ids, second_native) is None:
        return None
    # Equal source IDs from two tenants or sites are two openings' numbers.
    unrelated_ids = other_scope(first_native, second_native) and not (
        first_ids & second_ids
    )

    first_req = stable_requisition_key(first)
    second_req = stable_requisition_key(second)
    first_raw = first.get("source_url", "")
    second_raw = second.get("source_url", "")
    first_url = comparison_url(first_raw, non_specific_urls=non_specific_urls)
    second_url = comparison_url(second_raw, non_specific_urls=non_specific_urls)
    first_linked = url_requisitions(first_raw)
    second_linked = url_requisitions(second_raw)

    same_requisition = (
        bool(first_req)
        and _comparable_requisition(first_req) == _comparable_requisition(second_req)
        # Only one shared posting page can tie unrelated numbers together.
        and not (unrelated_ids and not (first_url and first_url == second_url))
    )
    if same_requisition or _same_workday_requisition(
        first_linked, second_linked, (first_req, second_req)
    ):
        if separated_by_place(
            first_url,
            second_url,
            first_linked,
            second_linked,
            first.get("location", ""),
            second.get("location", ""),
        ):
            return None
        return "requisition_id"
    if first_req and second_req:
        return None
    first_icims = icims_linked(first_raw, first.get("extra"))
    second_icims = icims_linked(second_raw, second.get("extra"))
    if first_icims and second_icims:
        # Two posting numbers are two postings, whatever their titles say.
        return "source_url" if first_icims & second_icims else None
    if first_req or second_req:
        if first_url and second_url and first_url == second_url:
            return "source_url"
        return None

    if first_url and second_url:
        return "source_url" if first_url == second_url else None

    first_fallback = fallback_posting_key(first)
    second_fallback = fallback_posting_key(second)
    if (
        first_fallback.strip("|")
        and first_fallback == second_fallback
        and not (first_url and second_url)
        and not unrelated_ids
    ):
        return "company+title+location"
    return None


def postings_match(
    first: dict,
    second: dict,
    *,
    non_specific_urls: frozenset[str] = frozenset(),
) -> bool:
    return posting_match_reason(
        first,
        second,
        non_specific_urls=non_specific_urls,
    ) is not None


def dedupe(rows, *, include_identity_diagnostics: bool = False):
    """Returns (unique_rows, duplicate_report_entries).

    Each report entry: {row_number, duplicate_of, matched_on, merged_fields}.
    Row numbers are 1-based positions in the cleaned input (header excluded).
    """
    kept = []
    by_requisition: dict[str, list[dict]] = defaultdict(list)
    by_key: dict[str, list[dict]] = defaultdict(list)
    by_url: dict[str, list[dict]] = defaultdict(list)
    by_linked: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    report = []
    ordered_rows = list(rows)
    input_positions = {
        id(row): index
        for index, row in enumerate(ordered_rows, start=1)
    }
    non_specific_urls = non_specific_posting_urls(ordered_rows)

    def index_row(row: dict) -> None:
        requisition = stable_requisition_key(row)
        key = fallback_posting_key(row)
        url = comparison_url(row.get("source_url", ""), non_specific_urls=non_specific_urls)
        if requisition:
            by_requisition[requisition].append(row)
        if key.strip("|"):
            by_key[key].append(row)
        if url:
            by_url[url].append(row)
        for linked in url_requisitions(row.get("source_url", "")):
            if linked[0] in ("workday", "icims"):
                by_linked[linked].append(row)

    if any(_has_source_metadata(row) for row in ordered_rows):
        ordered_rows.sort(key=_source_row_sort_key)

    for row in ordered_rows:
        _ensure_source_provenance(row)
        requisition = stable_requisition_key(row)
        key = fallback_posting_key(row)
        url = comparison_url(row.get("source_url", ""), non_specific_urls=non_specific_urls)

        existing = None
        matched_on = None
        candidates = []
        if requisition:
            candidates.extend(by_requisition.get(requisition, ()))
            if url:
                candidates.extend(by_url.get(url, ()))
        elif url:
            candidates.extend(by_url.get(url, ()))
            if key.strip("|"):
                candidates.extend(by_key.get(key, ()))
        elif key.strip("|"):
            candidates.extend(by_key.get(key, ()))
        for linked in sorted(url_requisitions(row.get("source_url", ""))):
            candidates.extend(by_linked.get(linked, ()))
        if url:
            # The row showing this very page is preferred over its siblings.
            candidates.sort(
                key=lambda item: comparison_url(
                    item.get("source_url", ""), non_specific_urls=non_specific_urls
                )
                != url
            )

        checked: set[int] = set()
        for candidate in candidates:
            candidate_marker = id(candidate)
            if candidate_marker in checked:
                continue
            checked.add(candidate_marker)
            reason = posting_match_reason(
                candidate,
                row,
                non_specific_urls=non_specific_urls,
            )
            if reason:
                existing, matched_on = candidate, reason
                break

        if existing is None:
            kept.append(row)
            index_row(row)
            continue

        merged_fields = []
        # Copies joined only by a second address never change the kept row's
        # identity: a filled title or location would give it a new ID.
        first_page, second_page = (
            comparison_url(item.get("source_url", ""), non_specific_urls=non_specific_urls, aliases=False)
            for item in (existing, row)
        )
        by_alias = first_page != second_page and url and url == comparison_url(
            existing.get("source_url", ""), non_specific_urls=non_specific_urls
        )
        first_req, second_req = stable_requisition_key(existing), requisition
        if matched_on == "requisition_id" and first_req != second_req:
            by_alias = by_alias or _comparable_requisition(first_req) == _comparable_requisition(second_req)
        for col in CANONICAL_COLUMNS:
            if by_alias and col in ("company", "title", "location"):
                continue
            if not existing.get(col) and row.get(col):
                existing[col] = row[col]
                merged_fields.append(col)
        _keep_alternate_posting(existing, row)
        _merge_source_provenance(existing, row)
        if merged_fields:
            index_row(existing)
        existing_source = _source_identity(
            existing.get("extra") if isinstance(existing.get("extra"), dict) else {}
        )
        duplicate_source = _source_identity(
            row.get("extra") if isinstance(row.get("extra"), dict) else {}
        )
        report_entry = {
            "row_number": row.get("_row_number"),
            "duplicate_of": existing.get("_row_number"),
            "company": row.get("company", ""),
            "title": row.get("title", ""),
            "matched_on": matched_on,
            "merged_fields": merged_fields,
            "cross_source": existing_source != duplicate_source,
            "kept_source": existing_source,
            "duplicate_source": duplicate_source,
        }
        if include_identity_diagnostics:
            report_entry["_audit_row_index"] = input_positions[id(row)]
            report_entry["_audit_duplicate_of_index"] = input_positions[
                id(existing)
            ]
        report.append(report_entry)

    return kept, report


def _keep_alternate_posting(existing: dict, duplicate: dict) -> None:
    """Remember a merged copy's location or application page when it differs."""

    extra = existing.get("extra")
    if not isinstance(extra, dict) or not _has_source_metadata(existing):
        return
    location = str(duplicate.get("location") or "").strip()
    link = str(duplicate.get("source_url") or "").strip()
    new_location = location and _squash(location) != _squash(existing.get("location", ""))
    new_link = page_mark(link) not in ("", page_mark(existing.get("source_url", "")))
    if not (new_location or new_link):
        return
    alternates = list(extra.get("alternate_postings") or ())
    entry = {"location": location, "url": link}
    if entry not in alternates and len(alternates) < _MAX_ALTERNATE_POSTINGS:
        extra["alternate_postings"] = [*alternates, entry]


def _requisition_key(provider: str, scope: str, native_id: str) -> str:
    normalized_provider = _squash(provider).replace(" ", "_")
    normalized_scope = _squash(scope).replace(" ", "_") or "global"
    normalized_id = re.sub(r"\s+", "", str(native_id or "")).casefold()
    if not normalized_provider or not normalized_id:
        return ""
    return f"{normalized_provider}|{normalized_scope}|{normalized_id}"


def _comparable_requisition(key: str) -> str:
    """A requisition key as it compares; stored keys keep their exact form.

    Google has one posting numbering. Its adapter records a number as ``google:<number>``, a link shows it bare.
    """

    provider, _, rest = key.partition("|")
    number = rest.partition("|")[2]
    if provider == "google_careers" or (provider == "google" and number.startswith("google:")):
        return f"google_careers|{number.removeprefix('google:')}"
    return key


def _without_repost_suffix(requisition: str) -> str:
    stem = _REPOST_SUFFIX.sub("", requisition)
    return requisition if _YEAR_STEM.fullmatch(stem) else stem


def is_truncated_requisition(recorded: str, current: str) -> bool:
    """Whether ``recorded`` is ``current`` as earlier releases cut it short,
    reading a requisition's serial number as a repost suffix."""

    return current.startswith(f"{recorded}-") and recorded.count("|") == current.count("|")


def _ats_url_requisition(url: str) -> tuple[str, str, str] | None:
    normalized = norm_url(url)
    if not normalized:
        return None
    try:
        parts = urlsplit(normalized)
        host = (parts.hostname or "").casefold()
        segments = [unquote(segment).strip() for segment in parts.path.split("/") if segment.strip()]
        query = {
            key.casefold(): value.strip()
            for key, value in parse_qsl(parts.query)
            if value.strip()
        }
    except (TypeError, ValueError):
        return None

    if host in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        if len(segments) >= 3 and segments[-2].casefold() == "jobs":
            return "greenhouse", segments[0], segments[-1]
        gh_jid = query.get("gh_jid")
        if gh_jid:
            return "greenhouse", segments[0] if segments else host, gh_jid
    if host == "jobs.lever.co" and len(segments) >= 2:
        candidate = segments[1]
        if candidate.casefold() != "apply":
            return "lever", segments[0], candidate
    if host == "jobs.ashbyhq.com" and len(segments) >= 2:
        return "ashby", segments[0], segments[1]
    if host == "jobs.smartrecruiters.com" and len(segments) >= 2:
        candidate = re.match(r"([A-Za-z0-9]+)", segments[1])
        if candidate:
            return "smartrecruiters", segments[0], candidate.group(1)
    if host == "apply.workable.com" and len(segments) >= 3 and segments[1].casefold() == "j":
        return "workable", segments[0], segments[2]
    if host.endswith(".myworkdayjobs.com") and segments:
        match = re.search(r"_([A-Za-z]+\d[A-Za-z0-9-]*)$", segments[-1])
        if match:
            scope = f"{host.split('.', 1)[0]}:{segments[0] if segments else ''}"
            native_id = _without_repost_suffix(match.group(1))
            return "workday", scope, native_id
    if _ORACLE_HCM_HOST.fullmatch(host) and _has_valid_port(parts):
        lowered = [segment.casefold() for segment in segments]
        try:
            sites_index = lowered.index("sites")
        except ValueError:
            sites_index = -1
        if sites_index >= 0 and len(segments) > sites_index + 3:
            route = lowered[sites_index + 2]
            if route in {"job", "jobs", "requisition", "requisitions"}:
                site = segments[sites_index + 1]
                id_index = sites_index + 3
                # `requisitions/preview/<id>` names the posting after the
                # marker; the marker itself is never a requisition ID.
                if lowered[id_index] == "preview":
                    id_index += 1
                native_id = segments[id_index] if id_index < len(segments) else ""
                if site and _ORACLE_HCM_REQUISITION_ID.fullmatch(native_id):
                    return "oracle_hcm", f"{host}:{site}", native_id
    if host in {"careers.google.com", "www.google.com"} and "results" in {
        segment.casefold() for segment in segments
    }:
        for index, segment in enumerate(segments[:-1]):
            if segment.casefold() == "results":
                candidate = re.match(r"([A-Za-z0-9]+)", segments[index + 1])
                if candidate:
                    return "google_careers", host, candidate.group(1)
    return None


def _has_valid_port(parts) -> bool:
    try:
        parts.port
    except ValueError:
        return False
    return True


def _has_source_metadata(row: dict) -> bool:
    # Keyed off `source_adapter`, which every adapter row carries via
    # `make_row`. Plain `source` is not enough: a CSV column literally named
    # "source" collides with the source_url alias and lands in `extra`, and
    # user data must never drive dedupe ordering or provenance.
    extra = row.get("extra")
    return isinstance(extra, dict) and bool(
        extra.get("source_adapter")
        or extra.get("source_name")
        or extra.get("source_format")
        or extra.get("source_priority") is not None
    )


def _source_row_sort_key(row: dict) -> tuple:
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    identity = _source_identity(extra)
    return (
        _source_priority(extra),
        identity.casefold(),
        norm_url(row.get("source_url", "")),
        canonical_key(row),
        str(row.get("_row_number") or ""),
    )


def _source_priority(extra: dict) -> int:
    try:
        return int(extra.get("source_priority"))
    except (TypeError, ValueError):
        pass
    if extra.get("source") == "direct":
        return 0
    source_format = str(extra.get("source_format") or "")
    if source_format == "simplify_json":
        return 10
    if source_format == "github_markdown_table":
        return 20
    if extra.get("source") == "github":
        return 50
    return 100


def _source_identity(extra: dict) -> str:
    if extra.get("source") == "direct":
        return "direct_ats"
    return str(
        extra.get("source_name")
        or extra.get("primary_source")
        or extra.get("source_adapter")
        or extra.get("source")
        or "unknown"
    ).strip()


def _ensure_source_provenance(row: dict) -> None:
    extra = row.get("extra")
    if not isinstance(extra, dict) or not _has_source_metadata(row):
        return
    identity = _source_identity(extra)
    priority = _source_priority(extra)
    if extra.get("source") == "direct" and not isinstance(extra.get("active"), bool):
        extra["active"] = True
    extra["primary_source"] = identity
    extra["sources"] = _ordered_source_names((*_source_names(extra), identity), extra)
    details = extra.get("source_details")
    if not isinstance(details, dict):
        details = {}
    details.setdefault(identity, _source_detail(extra, priority))
    extra["source_details"] = details


def _merge_source_provenance(existing: dict, duplicate: dict) -> None:
    existing_extra = existing.get("extra")
    duplicate_extra = duplicate.get("extra")
    if not isinstance(existing_extra, dict) or not isinstance(duplicate_extra, dict):
        return
    _ensure_source_provenance(existing)
    _ensure_source_provenance(duplicate)

    combined_details = {}
    for source_extra in (existing_extra, duplicate_extra):
        details = source_extra.get("source_details")
        if not isinstance(details, dict):
            continue
        for name, detail in details.items():
            if name not in combined_details:
                combined_details[name] = dict(detail) if isinstance(detail, dict) else {}
            elif isinstance(detail, dict):
                for key, value in detail.items():
                    if key not in combined_details[name] or combined_details[name][key] in ("", None):
                        combined_details[name][key] = value

    sources = _ordered_source_names(
        (*_source_names(existing_extra), *_source_names(duplicate_extra)),
        existing_extra,
        duplicate_extra,
        details=combined_details,
    )
    existing_extra["sources"] = sources
    existing_extra["source_details"] = combined_details
    if sources:
        existing_extra["primary_source"] = sources[0]

    if not existing_extra.get("source_added_date") and duplicate_extra.get("source_added_date"):
        existing_extra["source_added_date"] = duplicate_extra["source_added_date"]
    for flag in ("no_sponsorship", "us_citizenship_required"):
        if duplicate_extra.get(flag) is True:
            existing_extra[flag] = True

    primary_detail = combined_details.get(existing_extra.get("primary_source"), {})
    primary_active = primary_detail.get("active") if isinstance(primary_detail, dict) else None
    if isinstance(primary_active, bool):
        existing_extra["active"] = primary_active
        existing_extra["closed"] = not primary_active


def _source_names(extra: dict) -> tuple[str, ...]:
    values = extra.get("sources")
    if isinstance(values, (list, tuple)):
        return tuple(str(value).strip() for value in values if str(value).strip())
    identity = _source_identity(extra)
    return (identity,) if identity else ()


def _ordered_source_names(
    names,
    *extras: dict,
    details: dict | None = None,
) -> list[str]:
    unique = {str(name).strip() for name in names if str(name).strip()}
    priorities = {}
    for extra in extras:
        priorities[_source_identity(extra)] = _source_priority(extra)
    for name, detail in (details or {}).items():
        if isinstance(detail, dict):
            try:
                priorities[name] = int(detail.get("priority"))
            except (TypeError, ValueError):
                pass
    return sorted(unique, key=lambda name: (priorities.get(name, 100), name.casefold()))


def _source_detail(extra: dict, priority: int) -> dict:
    detail = {
        "priority": priority,
        "source": str(extra.get("source") or ""),
        "source_adapter": str(extra.get("source_adapter") or ""),
        "source_format": str(extra.get("source_format") or ""),
    }
    for key in (
        "feed_url",
        "source_requisition_id",
        "source_system",
        "source_added_date",
        "active",
        "closed",
        "no_sponsorship",
        "us_citizenship_required",
    ):
        if key in extra:
            detail[key] = extra[key]
    return detail
