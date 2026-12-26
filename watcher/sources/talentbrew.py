"""TalentBrew/Radancy public careers-site source adapter."""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urlencode, urljoin, urlsplit

from watcher.config import CompanyCfg
from watcher.sources.contracts import (
    JsonHttpResponse,
    SourceError,
    SourceFetchError,
    SourceSchemaError,
    TextHttpResponse,
)
from watcher.sources.diagnostics import DirectDiagnosticsMixin
from watcher.sources.parsing import page_fingerprint
from watcher.sources.retry import DEFAULT_MAX_ATTEMPTS, http_retry_delay
from watcher.sources.rows import make_row
from watcher.sources.sanitize import html_to_text
from watcher.sources.sitemap import sitemap_locations
from watcher.sources.transport import get_json_response, get_text_response

DEFAULT_PAGE_SIZE = 16
DEFAULT_MAX_PAGES = 100
DEFAULT_MAX_JOB_PAGES = 250
SITEMAP_LISTING = "sitemap"
_LOCALE_SEGMENT = re.compile(r"[a-z]{2}(?:[-_][a-z]{2})?", re.IGNORECASE)
_IDENTITY_CONFLICT = "job_identity_conflict"
_EARLY_CAREER_SLUG = re.compile(
    r"(?<![a-z])(?:intern(?:ship)?s?|co-?op|(?:under|post)?graduates?|students?"
    r"|apprentice(?:ship)?s?|trainees?|placement|summer-(?:analyst|associate)"
    r"|early-careers?|new-grad|campus)(?![a-z])"
)
_REFERENCE_CODE = re.compile(r"JR-[A-Z0-9-]+", re.IGNORECASE)
# Concrete access interstitials only. "security check" is deliberately absent:
# it is a UK clearance level named in ordinary defence and aerospace postings.
_CHALLENGE_MARKERS = (
    "access denied",
    "captcha",
    "checking your browser",
    "request blocked",
    "verify you are human",
)
_HTML_VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


@dataclass(frozen=True)
class TalentBrewDiagnostics:
    listing_pages_requested: int = 0
    detail_pages_requested: int = 0
    raw_postings_seen: int = 0
    duplicate_postings_skipped: int = 0
    valid_rows_retained: int = 0
    request_attempts: int = 0
    retry_attempts: int = 0


@dataclass(frozen=True)
class _Listing:
    posting_id: str
    title: str
    href: str
    location: str = ""
    date_label: str = ""
    early_career: bool = False


class _IdentityConflict(SourceSchemaError):
    """A job page that says it is a different posting from the one requested."""


@dataclass(frozen=True)
class _SearchPage:
    listings: tuple[_Listing, ...]
    total_results: int
    total_pages: int
    current_page: int
    records_per_page: int


class TalentBrewSource(DirectDiagnosticsMixin):
    """Collect a filtered TalentBrew search and its structured job details.

    TalentBrew's reusable public contract is the JSON envelope returned by
    ``/search-jobs/results``. Its ``results`` member is a platform-owned HTML
    fragment with pagination metadata and stable posting IDs; official detail
    pages add schema.org JobPosting JSON-LD and labelled job facts.

    ``talentbrew_listing: sitemap`` enumerates ``/sitemap.xml`` instead and
    reads the job pages whose title slug is early-career. It exists because
    several tenants' robots.txt disallows ``/search-jobs/``, and because a
    configured category that a tenant has retired makes the search answer with
    a zero that looks like an empty board.
    """

    name = "talentbrew"

    def __init__(
        self,
        *,
        request_json: Callable[[str, str], Any] | None = None,
        request_text: Callable[[str, str], Any] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        jitter: Callable[[float, float], float] = random.uniform,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_pages: int = DEFAULT_MAX_PAGES,
        max_job_pages: int = DEFAULT_MAX_JOB_PAGES,
    ) -> None:
        if not 1 <= max_attempts <= DEFAULT_MAX_ATTEMPTS:
            raise ValueError("max_attempts is outside the supported retry bound")
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be between 1 and 100")
        if not 1 <= max_pages <= DEFAULT_MAX_PAGES:
            raise ValueError("max_pages is outside the supported safeguard")
        self._request_json = request_json
        self._request_text = request_text
        self._sleeper = sleeper
        self._jitter = jitter
        self._max_attempts = max_attempts
        self.page_size = page_size
        self.max_pages = max_pages
        if not 1 <= max_job_pages <= DEFAULT_MAX_JOB_PAGES:
            raise ValueError("max_job_pages is outside the supported safeguard")
        self.max_job_pages = max_job_pages
        self.last_response_metadata: dict[str, object] = {}
        self.last_diagnostics = TalentBrewDiagnostics()
        self._reset_diagnostics()

    @staticmethod
    def search_endpoint(company: CompanyCfg, page: int, page_size: int) -> str:
        host, _site, category_id, category_name = _required_config(company)
        # These are the same public Search Criteria fields serialized by
        # TalentBrew's first-party search.js client.
        params = {
            "ActiveFacetID": "0",
            "CurrentPage": str(page),
            "RecordsPerPage": str(page_size),
            "Distance": "50",
            "RadiusUnitType": "0",
            "Keywords": "",
            "Location": "",
            "Latitude": "",
            "Longitude": "",
            "ShowRadius": "False",
            "IsPagination": "True" if page > 1 else "False",
            "CustomFacetName": "",
            "FacetTerm": "",
            "FacetType": "0",
            "SearchResultsModuleName": "Search Results",
            "SearchFiltersModuleName": "Search Filters",
            "SortCriteria": "0",
            "SortDirection": "0",
            "SearchType": "6",
            "CategoryFacetTerm": "",
            "CategoryFacetType": "0",
            "LocationFacetTerm": "",
            "LocationFacetType": "0",
            "KeywordType": "",
            "LocationType": "",
            "LocationPath": "",
            "OrganizationIds": "",
            "PostalCode": "",
            "ResultsType": "0",
            "fc": "",
            "fl": "",
            "fcf": "",
            "afc": "",
            "afl": "",
            "afcf": "",
            "FacetFilters[0].ID": category_id,
            "FacetFilters[0].FacetType": "1",
            "FacetFilters[0].Count": "0",
            "FacetFilters[0].Display": category_name,
            "FacetFilters[0].IsApplied": "true",
            "FacetFilters[0].FieldName": "",
        }
        return f"https://{host}/search-jobs/results?{urlencode(params)}"

    def fetch(self, company: CompanyCfg) -> list[dict]:
        self._reset_diagnostics()
        if company.talentbrew_listing == SITEMAP_LISTING:
            return self._fetch_sitemap(company)
        listings: list[_Listing] = []
        seen_ids: set[str] = set()
        seen_pages: set[str] = set()
        expected_total: int | None = None

        for requested_page in range(1, self.max_pages + 1):
            self._listing_pages_requested += 1
            payload = self._fetch_json(
                self.search_endpoint(company, requested_page, self.page_size)
            )
            page = self._search_page(
                payload,
                company,
                expected_page=requested_page,
            )
            if expected_total is None:
                expected_total = page.total_results
            elif page.total_results != expected_total:
                raise SourceSchemaError(
                    "talentbrew total-results count changed during pagination"
                )
            fingerprint = page_fingerprint(
                [{"id": item.posting_id, "href": item.href} for item in page.listings]
            )
            if page.listings and fingerprint in seen_pages:
                raise SourceSchemaError(
                    "talentbrew returned a repeated pagination page"
                )
            seen_pages.add(fingerprint)
            new_count = 0
            for listing in page.listings:
                self._raw_postings_seen += 1
                if listing.posting_id in seen_ids:
                    self._duplicate_postings_skipped += 1
                    continue
                seen_ids.add(listing.posting_id)
                listings.append(listing)
                new_count += 1
            if page.total_results == 0:
                self._finish([])
                return []
            if requested_page >= page.total_pages:
                if len(listings) < page.total_results:
                    raise SourceSchemaError(
                        "talentbrew pagination completed before every unique result was collected"
                    )
                return self._details(listings, company)
            if not page.listings or new_count == 0:
                raise SourceSchemaError("talentbrew pagination did not advance")
            if requested_page == self.max_pages:
                raise SourceSchemaError(
                    "talentbrew reached the maximum page safeguard before completion"
                )
        raise AssertionError("unreachable TalentBrew pagination state")

    def _fetch_sitemap(self, company: CompanyCfg) -> list[dict]:
        host, site = _site_config(company)
        self._listing_pages_requested += 1
        sitemap = self._fetch_text(f"https://{host}/sitemap.xml")
        try:
            listings = _sitemap_listings(sitemap, host, site)
        except SourceSchemaError:
            self._snapshot()
            raise
        if not listings:
            # An error page or an index file is not evidence of an empty board.
            self._snapshot()
            raise SourceSchemaError(
                "talentbrew sitemap lists no job pages for the configured site"
            )
        self._raw_postings_seen = len(listings)
        candidates = [listing for listing in listings if listing.early_career]
        rows: list[dict] = []
        missing = unreadable = unavailable = conflicting = 0
        tolerated = max(2, len(candidates) // 10)
        for listing in candidates[: self.max_job_pages]:
            try:
                rows.append(self._detail(listing, company))
            except SourceFetchError as exc:
                if exc.status_code in (404, 410):
                    missing += 1  # removed since the sitemap was built
                    continue
                # A refusal, a challenge or a rate limit stops the source. A
                # page that stays down costs only itself, up to a point.
                if not exc.retryable or exc.status_code == 429:
                    raise
                unavailable += 1
                if unavailable > tolerated:
                    raise
            except _IdentityConflict:
                conflicting += 1
            except SourceSchemaError:
                unreadable += 1
        if candidates and not rows:
            self._snapshot()
            raise SourceSchemaError(
                "talentbrew could not read any job page listed in the sitemap"
            )
        # On a small board, two removed pages may be most of it.
        many_missing = missing > min(tolerated, len(candidates) // 2)
        if unreadable:
            self._record_parse_diagnostics(0, unreadable, ("unreadable_job_page",))
        self._finish(
            rows,
            incomplete=bool(unreadable or unavailable or conflicting) or many_missing,
            truncated=len(candidates) > self.max_job_pages,
            reason_codes=(("job_pages_missing",) if many_missing else ())
            + (("job_pages_unavailable",) if unavailable else ())
            + ((_IDENTITY_CONFLICT,) if conflicting else ()),
        )
        return rows

    def parse(self, payload: Any, company: CompanyCfg) -> list[dict]:
        self._reset_diagnostics()
        page = self._search_page(payload, company)
        self._raw_postings_seen = len(page.listings)
        return self._details(list(page.listings), company)

    def _search_page(
        self,
        payload: Any,
        company: CompanyCfg,
        expected_page: int | None = None,
    ) -> _SearchPage:
        if not isinstance(payload, dict):
            raise SourceSchemaError("talentbrew expected a JSON object")
        required = ("filters", "results", "hasJobs", "hasContent")
        if any(key not in payload for key in required):
            raise SourceSchemaError("talentbrew search envelope is missing required fields")
        if not isinstance(payload["results"], str) or not isinstance(
            payload["filters"], str
        ):
            raise SourceSchemaError("talentbrew search fragments must be strings")
        if not isinstance(payload["hasJobs"], bool) or not isinstance(
            payload["hasContent"], bool
        ):
            raise SourceSchemaError("talentbrew search flags must be booleans")
        host, site, _category_id, _category_name = _required_config(company)
        parser = _SearchResultsParser(host=host, site=site)
        parser.feed(payload["results"])
        page = parser.page()
        if expected_page is not None and page.current_page != expected_page:
            raise SourceSchemaError(
                f"talentbrew returned current page {page.current_page}; expected {expected_page}"
            )
        if not payload["hasJobs"]:
            if page.total_results != 0 or page.listings:
                raise SourceSchemaError("talentbrew hasJobs conflicts with result metadata")
        elif page.total_results <= 0 or not page.listings:
            raise SourceSchemaError("talentbrew reported jobs without valid listing records")
        return page

    def _details(self, listings: list[_Listing], company: CompanyCfg) -> list[dict]:
        rows: list[dict] = []
        conflict: _IdentityConflict | None = None
        for listing in listings:
            try:
                rows.append(self._detail(listing, company))
            except _IdentityConflict as exc:
                conflict = exc
        if conflict is not None and not rows:
            self._snapshot()
            raise conflict
        self._finish(
            rows,
            incomplete=conflict is not None,
            reason_codes=(_IDENTITY_CONFLICT,) if conflict is not None else (),
        )
        return rows

    def _detail(self, listing: _Listing, company: CompanyCfg) -> dict:
        host, site = _site_config(company)
        category_name = (
            ""
            if company.talentbrew_listing == SITEMAP_LISTING
            else _required_config(company)[3]
        )
        listing_url = urljoin(f"https://{host}/", listing.href)
        self._detail_pages_requested += 1
        try:
            html = self._fetch_text(listing_url)
            if _looks_like_challenge(html):
                raise SourceFetchError(
                    "talentbrew returned an access challenge",
                    error_code="html_challenge",
                    retryable=False,
                )
            data, facts, block_id = _detail_data(html)
            named = _named_postings(data, host)
            if block_id:
                named.add(block_id)
            if named - {listing.posting_id}:
                raise _IdentityConflict(
                    f"talentbrew detail {listing.posting_id} describes another posting"
                )
        except SourceFetchError as exc:
            raise SourceFetchError(
                f"talentbrew detail {listing.posting_id} failed: {exc}",
                error_code=exc.error_code,
                status_code=exc.status_code,
                retryable=exc.retryable,
                response_metadata=exc.response_metadata,
                attempt_count=exc.attempt_count,
            ) from exc
        except _IdentityConflict:
            raise
        except SourceSchemaError as exc:
            self._snapshot()
            raise SourceSchemaError(
                f"talentbrew detail {listing.posting_id} failed schema validation: {exc}"
            ) from exc
        canonical_url = _canonical_url(
            data.get("url"), listing_url, host, site, listing.posting_id
        )
        reference = _reference_code(
            facts.get("Reference Code") or data.get("identifier")
        )
        requisition_id = reference or listing.posting_id
        title = html_to_text(data.get("title")) or listing.title
        if not title or not requisition_id:
            raise SourceSchemaError(
                f"talentbrew detail {listing.posting_id} lacks stable identity"
            )
        description_html = str(data.get("description") or "")
        contract = facts.get("Contract", "")
        programme = facts.get("Programme", "")
        work_pattern = facts.get("Work Pattern", "")
        row = make_row(
            source="direct",
            source_adapter=self.name,
            company=company.name,
            title=title,
            location=_locations(data.get("jobLocation")) or listing.location,
            compensation=_compensation(data.get("baseSalary")),
            description=html_to_text(description_html),
            requirements=_requirements(data, description_html),
            source_url=canonical_url,
            date_posted=_date(data.get("datePosted") or facts.get("Date live")),
            deadline=_date(
                data.get("validThrough")
                or facts.get("Application Deadline")
                or facts.get("Closing Date")
            ),
            remote_status=work_pattern or _remote_status(data.get("jobLocationType")),
            internship_type=_joined(
                data.get("employmentType"),
                data.get("workHours"),
                programme,
                data.get("occupationalCategory"),
            ),
            extra={
                "source_id": listing.posting_id,
                "source_requisition_id": requisition_id,
                "source_system": self.name,
                "source_scope": f"{host}:{site}",
                "talentbrew_host": host,
                "talentbrew_site_id": site,
                "talentbrew_posting_id": listing.posting_id,
                "active": True,
                "official_category": facts.get("Area of Expertise") or category_name,
                "official_programme": programme,
                "official_contract": contract or html_to_text(data.get("employmentType")),
                "official_reference_code": reference,
                "official_work_pattern": work_pattern,
            },
        )
        return row

    def _fetch_json(self, url: str) -> Any:
        response = self._request_with_retry(self._request_json or _get_json, url)
        if isinstance(response, JsonHttpResponse):
            self.last_response_metadata = dict(response.metadata)
            return response.payload
        return response

    def _fetch_text(self, url: str) -> str:
        response = self._request_with_retry(self._request_text or _get_text, url)
        if isinstance(response, TextHttpResponse):
            self.last_response_metadata = dict(response.metadata)
            return response.text
        if not isinstance(response, str):
            raise SourceSchemaError("talentbrew detail response must be text")
        return response

    def _request_with_retry(self, request: Callable[[str, str], Any], url: str) -> Any:
        for attempt in range(1, self._max_attempts + 1):
            self._request_attempts += 1
            try:
                return request(url, self.name)
            except SourceFetchError as exc:
                exc.attempt_count = attempt
                if not exc.retryable or attempt >= self._max_attempts:
                    self._snapshot()
                    raise
                self._retry_attempts += 1
                retry_after = exc.response_metadata.get("retry_after_seconds")
                delay = http_retry_delay(
                    attempt,
                    retry_after=retry_after,
                    jitter=self._jitter,
                )
                self._sleeper(delay)
        raise AssertionError("unreachable TalentBrew retry state")

    def _reset_diagnostics(self) -> None:
        self._listing_pages_requested = 0
        self._detail_pages_requested = 0
        self._raw_postings_seen = 0
        self._duplicate_postings_skipped = 0
        self._valid_rows_retained = 0
        self._request_attempts = 0
        self._retry_attempts = 0
        self.last_diagnostics = TalentBrewDiagnostics()
        self._begin_direct_diagnostics()

    def _finish(
        self,
        rows: list[dict],
        *,
        incomplete: bool = False,
        truncated: bool = False,
        reason_codes: tuple[str, ...] = (),
    ) -> None:
        self._valid_rows_retained = len(rows)
        self._walk_outcome = (incomplete, truncated, reason_codes)
        self._snapshot()
        self._publish_health_diagnostics(rows)

    def _publish_health_diagnostics(self, rows: list[dict]) -> None:
        """Publish the shared health contract from TalentBrew's own counters.

        Search pagination is validated strictly and raises rather than returning
        a partial board, so a completed search is always complete. A sitemap
        walk can finish with unreadable or unvisited job pages, and says so.
        Duplicate listings across pages are expected and never degrade the
        collection; a recovered transport retry does.
        """

        incomplete, truncated, reason_codes = self._walk_outcome
        self._finish_direct_diagnostics(
            rows,
            duplicate_row_count=self._duplicate_postings_skipped,
            failed_request_count=self._retry_attempts,
            incomplete=incomplete,
            truncated=truncated,
            degraded=bool(self._retry_attempts) or incomplete or truncated,
            complete=not (incomplete or truncated),
            reason_codes=reason_codes
            + (("request_retry_recovered",) if self._retry_attempts else ()),
        )

    def _snapshot(self) -> None:
        self.last_diagnostics = TalentBrewDiagnostics(
            listing_pages_requested=self._listing_pages_requested,
            detail_pages_requested=self._detail_pages_requested,
            raw_postings_seen=self._raw_postings_seen,
            duplicate_postings_skipped=self._duplicate_postings_skipped,
            valid_rows_retained=self._valid_rows_retained,
            request_attempts=self._request_attempts,
            retry_attempts=self._retry_attempts,
        )


class _SearchResultsParser(HTMLParser):
    def __init__(self, *, host: str, site: str) -> None:
        super().__init__(convert_charrefs=True)
        self.host = host
        self.site = site
        self.metadata: dict[str, str] = {}
        self.listings: list[_Listing] = []
        self.current: dict[str, str] | None = None
        self.current_depth = 0
        self.capture = ""
        self.capture_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        classes = set(values.get("class", "").split())
        is_void = tag.casefold() in _HTML_VOID_ELEMENTS
        if values.get("id") == "search-results":
            self.metadata = values
        is_card = tag == "div" and "list-item" in classes
        if self.current is None and (tag == "li" or is_card):
            self.current = {}
            self.current_depth = 1
        elif self.current is not None and not is_void:
            self.current_depth += 1
        if self.current is None:
            return
        if self.capture and not is_void:
            self.capture_depth += 1
        posting_id = values.get("data-job-id", "").strip()
        href = values.get("href", "").strip()
        # Theme classes vary, but Radancy's stable job anchor carries both the
        # posting ID and its tenant-specific detail route.
        if (
            tag == "a"
            and posting_id
            and _posting_href(href, self.host, self.site, posting_id)
        ):
            self.current["posting_id"] = posting_id
            self.current["href"] = href
            self.capture, self.capture_depth = "title", 1
        elif tag in {"div", "span"} and classes.intersection(
            {"job-location", "location"}
        ):
            self.capture, self.capture_depth = "location", 1
        elif tag == "div" and "job-date" in classes:
            self.capture, self.capture_depth = "date_label", 1

    def handle_data(self, data: str) -> None:
        if self.current is not None and self.capture:
            self.current[self.capture] = self.current.get(self.capture, "") + data

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() in _HTML_VOID_ELEMENTS:
            return
        if self.capture:
            self.capture_depth -= 1
            if self.capture_depth == 0:
                self.capture = ""
        if self.current is not None:
            self.current_depth -= 1
        if self.current is not None and self.current_depth == 0:
            values = {key: html_to_text(value) for key, value in self.current.items()}
            if values.get("posting_id") and values.get("href") and values.get("title"):
                self.listings.append(_Listing(**values))
            self.current = None

    def page(self) -> _SearchPage:
        if not self.metadata:
            raise SourceSchemaError("talentbrew results lack search pagination metadata")
        try:
            combined_results = int(self.metadata["data-total-results"])
            # Some themes mix editorial cards into data-total-results. Their
            # page count and job listings use the explicit job total instead.
            total_results = int(
                self.metadata.get("data-total-job-results", combined_results)
            )
            total_pages = int(self.metadata["data-total-pages"])
            current_page = int(self.metadata["data-current-page"])
            records_per_page = int(self.metadata["data-records-per-page"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceSchemaError("talentbrew pagination metadata is malformed") from exc
        if (
            min(combined_results, total_results, total_pages, records_per_page) < 0
            or current_page < 1
            or records_per_page < 1
            or total_results > combined_results
        ):
            raise SourceSchemaError("talentbrew pagination metadata is out of range")
        if total_results == 0 and (total_pages not in {0, 1} or current_page != 1):
            raise SourceSchemaError(
                "talentbrew zero-results pagination is inconsistent"
            )
        if total_results > 0 and (total_pages < 1 or current_page > total_pages):
            raise SourceSchemaError("talentbrew pagination metadata is inconsistent")
        return _SearchPage(tuple(self.listings), total_results, total_pages, current_page, records_per_page)


def _posting_href(href: str, host: str, site: str, posting_id: str) -> bool:
    try:
        parsed = urlsplit(href)
        parsed_port = parsed.port
    except ValueError:
        return False
    if (
        not href
        or parsed.scheme.casefold() not in {"", "https"}
        or (parsed.hostname and parsed.hostname.casefold() != host)
        or parsed.username is not None
        or parsed.password is not None
        or parsed_port is not None
        or parsed.query
        or parsed.fragment
    ):
        return False
    segments = _path_segments(parsed.path)
    return (
        len(segments) >= 2
        and segments[-2] == site
        and segments[-1] == posting_id
    )


class _DetailParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.json_scripts: list[str] = []
        self.job_block: dict[str, str] = {}
        self.job_date = ""
        self._date_span = False
        self._script: list[str] | None = None
        self._fact: dict[str, str] | None = None
        self._fact_field = ""
        self.facts: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        if values.get("data-selector-name") == "jobdetails" and values.get("data-tm-job-name"):
            self.job_block = values
        if tag == "span" and "job-date" in values.get("class", "").split():
            self._date_span = True
        if tag == "script" and values.get("type", "").casefold() == "application/ld+json":
            self._script = []
        elif tag == "p":
            self._fact = {}
        elif self._fact is not None and tag == "span":
            classes = set(values.get("class", "").split())
            self._fact_field = (
                "value" if "job-info-label-text" in classes else "label"
            )
        elif self._fact is not None and tag == "strong":
            self._fact_field = "value"

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script.append(data)
        if self._date_span:
            self.job_date += data
        if self._fact is not None and self._fact_field:
            self._fact[self._fact_field] = self._fact.get(self._fact_field, "") + data

    def handle_endtag(self, tag: str) -> None:
        if tag == "span":
            self._date_span = False
        if tag == "script" and self._script is not None:
            self.json_scripts.append("".join(self._script))
            self._script = None
        elif tag in {"span", "strong"}:
            self._fact_field = ""
        elif tag == "p" and self._fact is not None:
            label = html_to_text(self._fact.get("label")).rstrip(":").strip()
            value = html_to_text(self._fact.get("value"))
            if label and value:
                self.facts[label] = value
            self._fact = None


def _detail_data(html: str) -> tuple[dict[str, Any], dict[str, str], str]:
    """The page's posting data, labelled facts and job-module posting ID."""

    parser = _DetailParser()
    parser.feed(html)
    block_id = parser.job_block.get("data-job-id", "").strip()
    for script in parser.json_scripts:
        try:
            # ``strict=False`` only tolerates raw control characters inside
            # string values, which RFC 8259 forbids but real boards emit:
            # UnitedHealth Group carries literal tabs from a Knockout template
            # in its description. Structure is still parsed strictly, so a
            # genuinely malformed payload is still skipped.
            candidate = json.loads(script, strict=False)
        except json.JSONDecodeError:
            continue
        candidates = candidate if isinstance(candidate, list) else [candidate]
        for item in candidates:
            if (
                isinstance(item, dict)
                and str(item.get("@type", "")).casefold() == "jobposting"
            ):
                if not item.get("title"):
                    raise SourceSchemaError("talentbrew JobPosting JSON-LD lacks a title")
                return item, parser.facts, block_id
    # Only a page that publishes no structured data at all is read from its
    # rendered job block; broken structured data stays a failure.
    if not parser.json_scripts:
        rendered = _rendered_job(html, parser)
        if rendered is not None:
            return rendered, parser.facts, block_id
    raise SourceSchemaError("talentbrew detail lacks valid JobPosting JSON-LD")


def _rendered_job(html: str, parser: _DetailParser) -> dict[str, Any] | None:
    """The platform's job-details module, shaped like its JSON-LD."""

    block = parser.job_block
    description = _inner_html(html, "ats-description")
    title = block.get("data-tm-job-name", "").strip()
    if not title or not description:
        return None
    posted = re.sub(r"(?i)^\s*date posted\s*|\.", "", parser.job_date).strip()
    posted = posted.replace("Sept ", "Sep ")
    location = block.get("data-tm-job-location", "").strip()
    return {
        "title": title,
        "description": description,
        "datePosted": _date(posted),
        "jobLocation": [{"address": {"addressLocality": location}}],
        "occupationalCategory": block.get("data-tm-job-category", "").strip(),
    }


def _inner_html(html: str, class_name: str) -> str:
    """The contents of the first ``div`` carrying ``class_name``, if it closes."""

    opening = re.search(
        r'<div\b[^>]*\bclass="(?:[^"]*\s)?' + re.escape(class_name) + r'(?:\s[^"]*)?"[^>]*>',
        html,
    )
    if not opening:
        return ""
    depth = 1
    for tag in re.compile(r"<(/?)div\b[^>]*>", re.IGNORECASE).finditer(html, opening.end()):
        depth += -1 if tag.group(1) else 1
        if not depth:
            return html[opening.end() : tag.start()].strip()
    return ""


def _site_config(company: CompanyCfg) -> tuple[str, str]:
    values = (
        str(company.talentbrew_host or "").strip().casefold(),
        str(company.talentbrew_site_id or "").strip(),
    )
    if not all(values):
        raise SourceError(f"talentbrew configuration is incomplete for {company.name}")
    return values


def _path_segments(path: str) -> list[str]:
    return [segment for segment in path.split("/") if segment]


def _sitemap_listings(text: str, host: str, site: str) -> list[_Listing]:
    """Return this site's job pages, ``[/locale]/job/city/title/site/id``.

    One listing a posting. It is early-career when any language's title slug
    says so, and it is read from its unprefixed page where there is one.
    """

    pages: dict[str, list[tuple[bool, str, str]]] = {}
    for url in sitemap_locations(text):
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            continue
        segments = _path_segments(parsed.path)
        localised = len(segments) == 6 and bool(_LOCALE_SEGMENT.fullmatch(segments[0]))
        job = segments[1:] if localised else segments
        if (
            parsed.scheme not in {"http", "https"}
            or (parsed.hostname or "") != host
            or port not in (None, 443 if parsed.scheme == "https" else 80)
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or len(job) != 5
            or job[0] != "job"
            or job[3] != site
            or not job[4].isdigit()
        ):
            continue
        pages.setdefault(job[4], []).append(
            (localised, "/" + "/".join(segments), job[2])
        )
    listings = []
    for posting_id, variants in pages.items():
        _localised, href, slug = min(variants, key=lambda variant: variant[0])
        listings.append(
            _Listing(
                posting_id=posting_id,
                title=slug.replace("-", " "),
                href=href,
                early_career=any(
                    _EARLY_CAREER_SLUG.search(variant[2].casefold()) for variant in variants
                ),
            )
        )
    return listings


def _named_postings(data: dict[str, Any], host: str) -> set[str]:
    """Posting IDs the structured data's own URLs name on this careers host.

    Only a job-page address, ``.../site/id``, on the same host (with or without
    ``www.``) names a posting. A translated or renamed title, a trailing slash
    or a query leaves the ID alone, and an apply link elsewhere names nothing.
    """

    named: set[str] = set()
    entity = data.get("mainEntityOfPage")
    for value in (
        data.get("url"),
        data.get("@id"),
        entity.get("@id") if isinstance(entity, dict) else entity,
    ):
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            parsed = urlsplit(urljoin(f"https://{host}/", value.strip()))
        except ValueError:
            continue
        segments = _path_segments(parsed.path)
        if (
            (parsed.hostname or "").removeprefix("www.") == host.removeprefix("www.")
            and len(segments) >= 4
            and segments[-1].isdigit()
            and segments[-2].isdigit()
        ):
            named.add(segments[-1])
    return named


def _required_config(company: CompanyCfg) -> tuple[str, str, str, str]:
    values = (
        str(company.talentbrew_host or "").strip().casefold(),
        str(company.talentbrew_site_id or "").strip(),
        str(company.talentbrew_category_id or "").strip(),
        str(company.talentbrew_category_name or "").strip(),
    )
    if not all(values):
        raise SourceError(f"talentbrew configuration is incomplete for {company.name}")
    return values


def _get_json(url: str, source_name: str) -> JsonHttpResponse:
    return get_json_response(url, source_name)


def _get_text(url: str, source_name: str) -> TextHttpResponse:
    return get_text_response(url, source_name)


def _looks_like_challenge(html: str) -> bool:
    lowered = html[:16_384].casefold()
    return any(marker in lowered for marker in _CHALLENGE_MARKERS)


def _reference_code(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("value") or value.get("name")
    match = _REFERENCE_CODE.fullmatch(str(value or "").strip())
    return match.group(0).upper() if match else ""


def _canonical_url(
    value: Any,
    fallback: str,
    host: str,
    site: str,
    posting_id: str,
) -> str:
    candidate = str(value or "").strip() or fallback
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        parsed = urlsplit(fallback)
    segments = _path_segments(parsed.path)
    if (
        parsed.scheme.casefold() != "https"
        or (parsed.hostname or "").casefold() != host
        or len(segments) < 2
        or segments[-2] != site
        or segments[-1] != posting_id
    ):
        candidate = fallback
    return candidate.split("#", 1)[0]


def _date(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    for pattern in (
        "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%m/%d/%Y", "%d/%m/%Y", "%b %d, %Y", "%B %d, %Y",
    ):
        try:
            return datetime.strptime(raw, pattern).date().isoformat()
        except ValueError:
            pass
    match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", raw)
    if match:
        try:
            return datetime(*(int(part) for part in match.groups())).date().isoformat()
        except ValueError:
            return ""
    return ""


def _locations(value: Any) -> str:
    items = value if isinstance(value, list) else [value]
    locations: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        address = item.get("address")
        if not isinstance(address, dict):
            continue
        parts = [
            html_to_text(address.get("addressLocality")),
            html_to_text(address.get("addressRegion")),
            html_to_text(address.get("addressCountry")),
        ]
        location = ", ".join(part for part in parts if part)
        if location and location not in locations:
            locations.append(location)
    return "; ".join(locations)


def _requirements(data: dict[str, Any], description_html: str) -> str:
    explicit = _joined(
        data.get("qualifications"),
        data.get("experienceRequirements"),
        data.get("skills"),
    )
    if explicit:
        return explicit
    match = re.search(
        r"(?is)<(?:h[1-6]|b|strong)[^>]*>\s*"
        r"(?:who we are looking for|requirements|qualifications)\s*"
        r"</(?:h[1-6]|b|strong)>\s*(.*?)(?=<(?:h[1-6]|b|strong|i)\b|$)",
        description_html,
    )
    return html_to_text(match.group(1)) if match else ""


def _joined(*values: Any) -> str:
    result: list[str] = []
    for value in values:
        items = value if isinstance(value, list) else [value]
        for item in items:
            text = html_to_text(item)
            if text and text not in result:
                result.append(text)
    return "; ".join(result)


def _remote_status(value: Any) -> str:
    text = html_to_text(value).replace("_", " ").title()
    return "Hybrid" if text == "Hybrid" else text


def _compensation(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    currency = html_to_text(value.get("currency"))
    amount = value.get("value")
    if isinstance(amount, dict):
        low = amount.get("minValue")
        high = amount.get("maxValue")
        unit = html_to_text(amount.get("unitText"))
        if low not in (None, "") and high not in (None, ""):
            return f"{currency} {low}–{high} per {unit}".strip()
        amount = low if low not in (None, "") else high
    return f"{currency} {amount}".strip() if amount not in (None, "") else ""
