import json
from email.message import Message
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from backend.app.dedupe import dedupe, stable_requisition_key
from watcher.collection_concurrency import direct_origin_key
from watcher.collection_snapshot import collection_config_fingerprint
from watcher.config import DEFAULT_WATCHLIST_PATH, CompanyCfg, ConfigError, WatcherConfig, load_watchlist
from watcher.run import CollectionStats, _default_direct_sources, collect_rows
from watcher.sources import SourceFetchError, SourceSchemaError, TalentBrewSource
from watcher.sources.base import (
    DirectSourceDiagnostics,
    get_text_response,
    make_row,
)
from watcher.sources.talentbrew import _SearchResultsParser, _posting_href


FIXTURES = Path(__file__).parent / "fixtures"


def json_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def text_fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def company():
    return CompanyCfg(
        name="Barclays",
        ats="talentbrew",
        talentbrew_host="search.jobs.barclays",
        talentbrew_site_id="13015",
        talentbrew_category_id="8736272",
        talentbrew_category_name="Early Careers",
        source_url="https://search.jobs.barclays/search-jobs",
        terms=("intern", "internship", "early careers"),
    )


def arm_company():
    return CompanyCfg(
        name="Arm",
        ats="talentbrew",
        talentbrew_host="careers.arm.com",
        talentbrew_site_id="33099",
        talentbrew_category_id="8097056",
        talentbrew_category_name="Graduate",
        source_url="https://careers.arm.com/search-jobs",
        terms=("intern", "internship", "graduate"),
    )


def premise_company():
    return CompanyCfg(
        name="Premise Health",
        ats="talentbrew",
        talentbrew_host="jobs.premisehealth.com",
        talentbrew_site_id="1388",
        talentbrew_category_id="8343072",
        talentbrew_category_name="Information Technology Jobs",
        source_url="https://jobs.premisehealth.com/search-jobs",
        terms=("intern", "internship", "student"),
    )


def synopsys_company():
    return CompanyCfg(
        name="Synopsys",
        ats="talentbrew",
        talentbrew_host="careers.synopsys.com",
        talentbrew_site_id="44408",
        talentbrew_category_id="8675664",
        talentbrew_category_name="Interns/Temp",
        source_url="https://careers.synopsys.com/search-jobs",
        terms=("intern", "internship"),
    )


def search_payload(card):
    return {
        "filters": '<section id="search-filters"></section>',
        "results": (
            '<section id="search-results" data-total-results="1" '
            'data-total-job-results="1" data-total-pages="1" '
            'data-current-page="1" data-records-per-page="16">'
            f"<ul>{card}</ul></section>"
        ),
        "hasJobs": True,
        "hasContent": False,
    }


def parsed_listings(payload, configured_company):
    parser = _SearchResultsParser(
        host=configured_company.talentbrew_host,
        site=configured_company.talentbrew_site_id,
    )
    parser.feed(payload["results"])
    return parser.page().listings


DETAILS = {
    "97463249760": "talentbrew_detail_reference.html",
    "97500000001": "talentbrew_detail_fallback.html",
    "97500000002": "talentbrew_detail_minimal.html",
}


def detail_request(url, _source_name):
    posting_id = urlsplit(url).path.rstrip("/").split("/")[-1]
    return text_fixture(DETAILS[posting_id])


def variant_detail_request(url, _source_name):
    parsed = urlsplit(url)
    posting_id = parsed.path.rstrip("/").split("/")[-1]
    if parsed.hostname == "careers.arm.com":
        title = {
            "98111111111": "Graduate Software Engineer",
            "98111111112": "Graduate Hardware Engineer",
        }[posting_id]
        location = ""
    else:
        title = {
            "98222222221": "Software Engineer Intern",
            "98222222222": "Data Analyst Intern",
            "98222222223": "Security Intern",
        }[posting_id]
        location = (
            ', "jobLocation": {"@type": "Place", "address": '
            '{"@type": "PostalAddress", "addressLocality": "Brentwood", '
            '"addressRegion": "Tennessee", "addressCountry": "United States"}}'
        )
    return (
        '<script type="application/ld+json">'
        f'{{"@context": "https://schema.org", "@type": "JobPosting", '
        f'"title": {json.dumps(title)}, "url": {json.dumps(url)}{location}}}'
        "</script>"
    )


def synopsys_detail_request(url, _source_name):
    return (
        '<script type="application/ld+json">'
        '{"@context":"https://schema.org","@type":"JobPosting",'
        '"title":"Digital Mission Engineering Software Development Internship",'
        f'"url":{json.dumps(url)},"datePosted":"2026-08-31",'
        '"description":"<p>Build mission engineering software.</p>",'
        '"jobLocation":{"@type":"Place","address":{"@type":"PostalAddress",'
        '"addressLocality":"Exton","addressRegion":"Pennsylvania",'
        '"addressCountry":"United States"}}}'
        "</script>"
    )


def test_existing_normal_talentbrew_cards_keep_the_same_parse_shape():
    listings = parsed_listings(
        json_fixture("talentbrew_search_heading_card.json"),
        premise_company(),
    )

    assert [(item.posting_id, item.title, item.href) for item in listings] == [
        (
            "98222222221",
            "Software Engineer Intern",
            "/en/job/brentwood/software-engineer-intern/1388/98222222221",
        ),
        (
            "98222222222",
            "Data Analyst Intern",
            "/en/job/nashville/data-analyst-intern/1388/98222222222",
        ),
    ]


def test_card_with_ordinary_img_elements_parses():
    listings = parsed_listings(
        json_fixture("talentbrew_search_synopsys_void_elements.json"),
        synopsys_company(),
    )

    assert [(item.posting_id, item.title, item.location) for item in listings] == [
        (
            "100128500176",
            "Digital Mission Engineering Software Development Internship",
            "Exton, Pennsylvania",
        )
    ]


def test_multiple_html_void_elements_do_not_affect_card_depth():
    payload = search_payload(
        '<li><a href="/job/austin/software-intern/44408/100000000001" '
        'data-job-id="100000000001"><strong>Software Intern</strong><br><img '
        'src="/arrow.svg" alt=""></a><hr><input type="hidden"><meta '
        'itemprop="position"><link rel="help" href="/help"><span '
        'class="job-location">Austin, Texas</span></li>'
    )

    listings = parsed_listings(payload, synopsys_company())

    assert [(item.posting_id, item.title, item.location) for item in listings] == [
        ("100000000001", "Software Intern", "Austin, Texas")
    ]


def test_nested_non_void_elements_still_balance_normally():
    payload = search_payload(
        '<li><div><a href="/job/austin/software-intern/44408/100000000002" '
        'data-job-id="100000000002"><span><strong>Software Intern</strong>'
        '</span></a><div class="job-location"><span>Austin, Texas</span>'
        "</div></div></li>"
    )

    listings = parsed_listings(payload, synopsys_company())

    assert [(item.posting_id, item.title, item.location) for item in listings] == [
        ("100000000002", "Software Intern", "Austin, Texas")
    ]


def test_unclosed_non_void_element_remains_rejected():
    payload = search_payload(
        '<li><a href="/job/austin/software-intern/44408/100000000003" '
        'data-job-id="100000000003"><span><em><b>Software Intern</a></li>'
    )

    with pytest.raises(SourceSchemaError, match="without valid listing records"):
        TalentBrewSource(request_text=synopsys_detail_request).parse(
            payload,
            synopsys_company(),
        )


def test_existing_self_closing_markup_continues_to_balance():
    payload = search_payload(
        '<li><a href="/job/austin/software-intern/44408/100000000004" '
        'data-job-id="100000000004"><strong>Software Intern</strong><img '
        'src="/arrow.svg" alt="" /></a><span class="job-location">Austin, '
        "Texas</span></li>"
    )

    listings = parsed_listings(payload, synopsys_company())

    assert [(item.posting_id, item.title, item.location) for item in listings] == [
        ("100000000004", "Software Intern", "Austin, Texas")
    ]


def test_synopsys_shaped_fixture_produces_expected_canonical_row():
    rows = TalentBrewSource(request_text=synopsys_detail_request).parse(
        json_fixture("talentbrew_search_synopsys_void_elements.json"),
        synopsys_company(),
    )

    assert len(rows) == 1
    assert rows[0]["company"] == "Synopsys"
    assert rows[0]["title"] == (
        "Digital Mission Engineering Software Development Internship"
    )
    assert rows[0]["location"] == "Exton, Pennsylvania, United States"
    assert rows[0]["date_posted"] == "2026-08-31"
    assert rows[0]["source_url"].endswith("/44408/100128500176")
    assert rows[0]["extra"]["source_id"] == "100128500176"


def test_semantic_job_anchor_accepts_shared_radancy_variants_and_ignores_content():
    arm_source = TalentBrewSource(request_text=variant_detail_request)
    arm_rows = arm_source.parse(
        json_fixture("talentbrew_search_job_card.json"), arm_company()
    )
    premise_source = TalentBrewSource(request_text=variant_detail_request)
    premise_rows = premise_source.parse(
        json_fixture("talentbrew_search_heading_card.json"), premise_company()
    )

    assert [row["title"] for row in arm_rows] == [
        "Graduate Software Engineer",
        "Graduate Hardware Engineer",
    ]
    assert [row["location"] for row in arm_rows] == [
        "Austin, Texas",
        "San Jose, California",
    ]
    assert [row["title"] for row in premise_rows] == [
        "Software Engineer Intern",
        "Data Analyst Intern",
    ]
    assert all(
        row["location"] == "Brentwood, Tennessee, United States"
        for row in premise_rows
    )
    assert [row["extra"]["source_id"] for row in arm_rows] == [
        "98111111111",
        "98111111112",
    ]
    assert [row["extra"]["source_requisition_id"] for row in premise_rows] == [
        "98222222221",
        "98222222222",
    ]
    assert all(
        row["source_url"].endswith(
            ("/33099/98111111111", "/33099/98111111112")
        )
        for row in arm_rows
    )
    assert all(
        row["source_url"].endswith(
            ("/1388/98222222221", "/1388/98222222222")
        )
        for row in premise_rows
    )
    assert arm_source.last_diagnostics.raw_postings_seen == 2


def test_semantic_job_anchor_skips_malformed_neighbor_but_all_malformed_still_fails():
    payload = json_fixture("talentbrew_search_heading_card.json")
    payload["results"] = payload["results"].replace(
        '<a href="/en/job/nashville/data-analyst-intern/1388/98222222222" '
        'data-job-id="98222222222">',
        '<a href="/search-jobs" data-job-id="98222222222">',
    ).replace(
        'data-total-results="2" data-total-job-results="2"',
        'data-total-results="1" data-total-job-results="1"',
    )
    rows = TalentBrewSource(request_text=variant_detail_request).parse(
        payload, premise_company()
    )
    assert [row["extra"]["source_id"] for row in rows] == ["98222222221"]

    payload["results"] = payload["results"].replace(
        "/en/job/brentwood/software-engineer-intern/1388/98222222221",
        "/search-jobs",
    )
    with pytest.raises(SourceSchemaError, match="without valid listing records"):
        TalentBrewSource(request_text=variant_detail_request).parse(
            payload, premise_company()
        )


@pytest.mark.parametrize(
    "href",
    [
        "http://careers.arm.com/en/job/austin/role/33099/98111111111",
        "https://other.example/en/job/austin/role/33099/98111111111",
        "https://user@careers.arm.com/en/job/austin/role/33099/98111111111",
        "https://careers.arm.com:443/en/job/austin/role/33099/98111111111",
        "/en/job/austin/role/33099/98111111111?ref=search",
        "/en/job/austin/role/33099/98111111111#details",
        "/en/job/austin/role/99999/98111111111",
        "/en/job/austin/role/33099/99999999999",
    ],
)
def test_posting_href_rejects_untrusted_tenant_or_identity(href):
    assert _posting_href(href, "careers.arm.com", "33099", "98111111111") is False


def test_live_zero_page_one_variant_is_a_successful_empty_board():
    source = TalentBrewSource(
        request_json=lambda *_: json_fixture("talentbrew_search_live_zero.json")
    )
    assert source.fetch(arm_company()) == []
    assert source.last_diagnostics.detail_pages_requested == 0


def test_heading_card_variant_paginates_to_the_declared_job_total():
    first = json_fixture("talentbrew_search_heading_card.json")
    first["results"] = first["results"].replace(
        'data-total-results="2" data-total-job-results="2" data-total-pages="1"',
        'data-total-results="3" data-total-job-results="3" data-total-pages="2"',
    ).replace('data-records-per-page="16"', 'data-records-per-page="2"')
    payloads = iter(
        (first, json_fixture("talentbrew_search_heading_page_2.json"))
    )
    source = TalentBrewSource(
        request_json=lambda *_: next(payloads),
        request_text=variant_detail_request,
        page_size=2,
    )

    rows = source.fetch(premise_company())

    assert [row["extra"]["source_id"] for row in rows] == [
        "98222222221",
        "98222222222",
        "98222222223",
    ]
    assert source.last_diagnostics.listing_pages_requested == 2
    assert source.last_diagnostics.detail_pages_requested == 3


def test_single_page_maps_official_fields_reference_and_scope():
    source = TalentBrewSource(request_text=detail_request)
    rows = source.parse(json_fixture("talentbrew_search_single.json"), company())

    assert len(rows) == 1
    row = rows[0]
    assert row["title"] == "2027 Technology Developer Summer Internship Programme Singapore"
    assert row["location"] == "Singapore, Central Singapore, Singapore; Whippany, New Jersey, United States"
    assert row["description"] == "Build resilient banking technology. Who we are looking for Currently studying computer science. Strong programming skills."
    assert row["requirements"] == "Currently studying computer science. Strong programming skills."
    assert row["date_posted"] == "2026-07-07"
    assert row["deadline"] == "2026-10-15"
    assert row["compensation"] == "USD 35–45 per HOUR"
    assert row["remote_status"] == "Hybrid"
    assert row["internship_type"] == "Intern; Full time; Internship programmes; Technology Internship Programme"
    assert row["source_url"].endswith("/13015/97463249760")
    assert row["extra"] == {
        "source": "direct",
        "source_adapter": "talentbrew",
        "source_id": "97463249760",
        "source_requisition_id": "JR-0000121763",
        "source_system": "talentbrew",
        "source_scope": "search.jobs.barclays:13015",
        "talentbrew_host": "search.jobs.barclays",
        "talentbrew_site_id": "13015",
        "talentbrew_posting_id": "97463249760",
        "active": True,
        "official_category": "Early Careers",
        "official_programme": "Internship programmes",
        "official_contract": "Intern",
        "official_reference_code": "JR-0000121763",
        "official_work_pattern": "Hybrid",
    }


def test_multi_page_final_partial_page_and_cross_page_duplicate_are_complete():
    payloads = iter((json_fixture("talentbrew_search_page_1.json"), json_fixture("talentbrew_search_page_2.json")))
    urls = []

    def request_json(url, _source_name):
        urls.append(url)
        return next(payloads)

    source = TalentBrewSource(request_json=request_json, request_text=detail_request, page_size=2)
    rows = source.fetch(company())

    assert [row["extra"]["talentbrew_posting_id"] for row in rows] == [
        "97463249760", "97500000001", "97500000002"
    ]
    assert [parse_qs(urlsplit(url).query)["CurrentPage"] for url in urls] == [["1"], ["2"]]
    assert source.last_diagnostics.listing_pages_requested == 2
    assert source.last_diagnostics.detail_pages_requested == 3
    assert source.last_diagnostics.duplicate_postings_skipped == 1
    # Duplicate listings across pages are expected and never degrade the board.
    health = source.last_health_diagnostics
    assert health.duplicate_row_count == 1
    assert health.degraded is False
    assert health.incomplete is False
    assert health.complete is True


def test_reference_falls_back_to_stable_platform_posting_id_and_optional_fields_can_be_missing():
    payload = json_fixture("talentbrew_search_page_1.json")
    payload["results"] = payload["results"].replace('data-total-results="3" data-total-pages="2"', 'data-total-results="2" data-total-pages="1"')
    rows = TalentBrewSource(request_text=detail_request).parse(payload, company())

    assert rows[1]["extra"]["source_requisition_id"] == "97500000001"
    assert rows[1]["date_posted"] == ""
    assert rows[1]["deadline"] == ""
    assert rows[1]["source_url"].endswith("/13015/97500000001")


def test_valid_zero_results_are_a_successful_empty_board():
    source = TalentBrewSource(request_json=lambda *_: json_fixture("talentbrew_search_zero.json"))
    stats = CollectionStats()
    rows, errors = collect_rows(
        WatcherConfig(companies=(company(),)),
        direct_sources={"talentbrew": source},
        stats=stats,
    )
    assert rows == []
    assert errors == []
    assert stats.source_attempts[0].succeeded is True
    assert stats.source_attempts[0].rows_returned == 0
    assert source.last_diagnostics.detail_pages_requested == 0


def test_source_failure_is_reported_differently_from_an_empty_board():
    failure = SourceFetchError("blocked", error_code="html_challenge", retryable=False)
    source = TalentBrewSource(request_json=lambda *_: (_ for _ in ()).throw(failure))
    stats = CollectionStats()
    rows, errors = collect_rows(
        WatcherConfig(companies=(company(),)),
        direct_sources={"talentbrew": source},
        stats=stats,
    )
    assert rows == []
    assert len(errors) == 1
    assert stats.source_attempts[0].succeeded is False
    assert stats.source_attempts[0].error_kind == "fetch_failure/html_challenge"


@pytest.mark.parametrize("payload", [None, [], {}, {"filters": "", "results": "", "hasJobs": True, "hasContent": True}])
def test_malformed_or_materially_changed_search_schema_fails(payload):
    with pytest.raises(SourceSchemaError):
        TalentBrewSource(request_text=detail_request).parse(payload, company())


def test_repeated_page_is_rejected():
    first = json_fixture("talentbrew_search_page_1.json")
    pages = iter((first, first))
    source = TalentBrewSource(request_json=lambda *_: next(pages), request_text=detail_request, page_size=2)
    with pytest.raises(SourceSchemaError, match="repeated|current page"):
        source.fetch(company())


def test_non_advancing_current_page_is_rejected():
    first = json_fixture("talentbrew_search_page_1.json")
    second = json_fixture("talentbrew_search_page_2.json")
    second["results"] = second["results"].replace('data-current-page="2"', 'data-current-page="1"')
    pages = iter((first, second))
    source = TalentBrewSource(request_json=lambda *_: next(pages), request_text=detail_request, page_size=2)
    with pytest.raises(SourceSchemaError, match="current page|advance"):
        source.fetch(company())


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_transient_search_and_detail_failures_use_bounded_retries(status):
    calls = 0
    delays = []

    def request_json(*_):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise SourceFetchError("transient", status_code=status, retryable=True, response_metadata={"retry_after_seconds": 0})
        return json_fixture("talentbrew_search_zero.json")

    source = TalentBrewSource(request_json=request_json, sleeper=delays.append, jitter=lambda *_: 0)
    assert source.fetch(company()) == []
    assert calls == 3
    assert delays == [1.0, 3.0]
    assert source.last_diagnostics.retry_attempts == 2
    health = source.last_health_diagnostics
    assert isinstance(health, DirectSourceDiagnostics)
    assert health.failed_request_count == 2
    assert health.reason_codes == ("request_retry_recovered",)
    assert health.degraded is True
    assert health.incomplete is False
    assert health.complete is True


def test_permanent_4xx_fails_without_retry():
    calls = 0
    def request_json(*_):
        nonlocal calls
        calls += 1
        raise SourceFetchError("not found", status_code=404, retryable=False)
    with pytest.raises(SourceFetchError):
        TalentBrewSource(request_json=request_json, sleeper=lambda _: None).fetch(company())
    assert calls == 1


def test_detail_failure_identifies_posting_and_does_not_emit_incomplete_row():
    def fail_detail(*_):
        raise SourceFetchError("challenge", error_code="html_challenge", retryable=False)
    with pytest.raises(SourceFetchError, match="97463249760"):
        TalentBrewSource(request_text=fail_detail).parse(json_fixture("talentbrew_search_single.json"), company())


def test_access_challenge_html_200_detail_is_a_failure():
    challenge = "<!doctype html><html><body>Security check: verify you are human</body></html>"
    with pytest.raises(SourceFetchError) as raised:
        TalentBrewSource(request_text=lambda *_: challenge).parse(json_fixture("talentbrew_search_single.json"), company())
    assert raised.value.error_code == "html_challenge"


def test_jsonld_with_raw_control_characters_still_parses():
    """UnitedHealth Group embeds literal tabs inside its JSON-LD strings.

    The board serves the page normally at 200 with a complete JobPosting
    block, but a Knockout template in the description carries raw tab
    characters, which RFC 8259 forbids inside a string. Rejecting the whole
    company over that discards a posting the board published correctly, so
    control characters inside strings are tolerated. Structure is still
    parsed strictly: only characters below 0x20 inside a string are allowed.
    """

    detail = text_fixture("talentbrew_detail_reference.html").replace(
        "Build resilient banking technology.",
        "Build resilient banking technology."
        "\t\t$data.name === 'descriptionExt' || $data.name === 'qualificationExt'",
    )

    rows = TalentBrewSource(request_text=lambda *_: detail).parse(
        json_fixture("talentbrew_search_single.json"), company()
    )

    assert len(rows) == 1
    assert rows[0]["title"]


def test_structurally_broken_jsonld_is_still_rejected():
    """Tolerating control characters must not tolerate malformed structure."""

    detail = text_fixture("talentbrew_detail_reference.html")
    broken = detail.replace('"@type": "JobPosting"', '"@type": "JobPosting",,', 1)
    if broken == detail:
        broken = detail.replace('"@type":"JobPosting"', '"@type":"JobPosting",,', 1)
    assert broken != detail

    with pytest.raises(SourceSchemaError):
        TalentBrewSource(request_text=lambda *_: broken).parse(
            json_fixture("talentbrew_search_single.json"), company()
        )


def test_uk_security_check_clearance_copy_is_not_an_access_interstitial():
    """Boeing's UK postings state the role needs a "Security Check" clearance.

    "Security Check" is the name of a real UK clearance level, so it appears
    in ordinary defence and aerospace job copy. Treating it on its own as an
    access interstitial rejected a page the board served normally at 200 with
    its full content, exactly as the word "challenge" once did. A genuine
    interstitial still names a concrete access barrier.
    """

    detail = text_fixture("talentbrew_detail_reference.html").replace(
        "Build resilient banking technology.",
        "This position requires the ability to obtain United Kingdom Security Check.",
    )
    rows = TalentBrewSource(request_text=lambda *_: detail).parse(
        json_fixture("talentbrew_search_single.json"), company()
    )

    assert len(rows) == 1
    assert rows[0]["title"]


@pytest.mark.parametrize(
    "body",
    [
        "<!doctype html><html><body>Access Denied</body></html>",
        "<!doctype html><html><body>Please complete the CAPTCHA</body></html>",
        "<!doctype html><html><body>Checking your browser before you continue</body></html>",
        "<!doctype html><html><body>Verify you are human</body></html>",
    ],
)
def test_concrete_access_interstitials_are_still_rejected(body):
    with pytest.raises(SourceFetchError) as raised:
        TalentBrewSource(request_text=lambda *_: body).parse(
            json_fixture("talentbrew_search_single.json"), company()
        )

    assert raised.value.error_code == "html_challenge"


def test_normal_job_copy_using_the_word_challenge_is_not_an_access_interstitial():
    detail = text_fixture("talentbrew_detail_reference.html").replace(
        "Build resilient banking technology.",
        "Challenge yourself while building resilient banking technology.",
    )
    class Response:
        status = 200
        code = 200
        headers = Message()
        headers["Content-Type"] = "text/html; charset=utf-8"
        def read(self, size=-1):
            body = detail.encode("utf-8")
            return body if size < 0 else body[:size]
        def geturl(self):
            return "https://search.jobs.barclays/job/example/13015/97463249760"
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False

    rows = TalentBrewSource(
        request_text=lambda url, name: get_text_response(
            url, name, opener=lambda *_args, **_kwargs: Response()
        )
    ).parse(
        json_fixture("talentbrew_search_single.json"), company()
    )
    assert len(rows) == 1
    assert rows[0]["extra"]["source_requisition_id"] == "JR-0000121763"


def test_direct_and_github_rows_merge_by_official_url_with_direct_primary():
    direct = TalentBrewSource(request_text=detail_request).parse(json_fixture("talentbrew_search_single.json"), company())[0]
    github = make_row(
        source="github", source_adapter="github_markdown_table", company="Barclays",
        title=direct["title"], location=direct["location"], source_url=direct["source_url"],
        extra={"source_format": "github_markdown_table"},
    )
    merged, report = dedupe([github, direct])
    assert len(merged) == 1
    assert merged[0]["extra"]["source_adapter"] == "talentbrew"
    assert report[0]["cross_source"] is True


def test_distinct_reference_codes_remain_distinct():
    first = TalentBrewSource(request_text=detail_request).parse(json_fixture("talentbrew_search_single.json"), company())[0]
    second = dict(first)
    second["extra"] = dict(first["extra"], source_requisition_id="JR-0000999999", official_reference_code="JR-0000999999")
    second["source_url"] = first["source_url"].replace("97463249760", "99999999999")
    assert stable_requisition_key(first) != stable_requisition_key(second)
    assert len(dedupe([first, second])[0]) == 2


def test_dispatch_origin_and_snapshot_fingerprint_include_talentbrew_config():
    sources = _default_direct_sources()
    assert isinstance(sources["talentbrew"], TalentBrewSource)
    assert direct_origin_key("talentbrew", talentbrew_host="search.jobs.barclays") == "https://search.jobs.barclays"
    config = WatcherConfig(companies=(company(),))
    changed = WatcherConfig(companies=(CompanyCfg(**{**company().__dict__, "talentbrew_category_id": "different"}),))
    assert collection_config_fingerprint(config) != collection_config_fingerprint(changed)


def test_watchlist_registers_barclays_official_early_careers_scope():
    config = load_watchlist(DEFAULT_WATCHLIST_PATH)
    barclays = next(item for item in config.companies if item.name == "Barclays")
    assert barclays.ats == "talentbrew"
    assert barclays.talentbrew_host == "search.jobs.barclays"
    assert barclays.talentbrew_site_id == "13015"
    assert barclays.talentbrew_category_id == "8736272"
    assert barclays.talentbrew_category_name == "Early Careers"
    assert barclays.source_url == "https://search.jobs.barclays/search-jobs"


def test_watchlist_registers_arm_synopsys_and_premise_health_talentbrew_scopes():
    config = load_watchlist(DEFAULT_WATCHLIST_PATH)
    companies = {item.name: item for item in config.companies}

    arm = companies["Arm"]
    assert arm.ats == "talentbrew"
    assert arm.talentbrew_host == "careers.arm.com"
    assert arm.talentbrew_site_id == "33099"
    assert arm.talentbrew_category_id == "8097056"
    assert arm.talentbrew_category_name == "Graduate"
    assert arm.source_url == "https://careers.arm.com/search-jobs"

    synopsys = companies["Synopsys"]
    assert synopsys.ats == "talentbrew"
    assert synopsys.talentbrew_host == "careers.synopsys.com"
    assert synopsys.talentbrew_site_id == "44408"
    assert synopsys.talentbrew_category_id == "8675664"
    assert synopsys.talentbrew_category_name == "Interns/Temp"
    assert synopsys.aliases == ("Synopsys, Inc.",)
    assert synopsys.alumni_match == ("synopsys",)
    assert synopsys.source_url == "https://careers.synopsys.com/search-jobs"

    premise = companies["Premise Health"]
    assert premise.ats == "talentbrew"
    assert premise.talentbrew_host == "jobs.premisehealth.com"
    assert premise.talentbrew_site_id == "1388"
    assert premise.talentbrew_category_id == "8343072"
    assert premise.talentbrew_category_name == "Information Technology Jobs"
    assert premise.source_url == "https://jobs.premisehealth.com/search-jobs"


# Sitemap listing. Several tenants' robots.txt disallows /search-jobs/, the path
# the search listing uses; their sitemap and job pages are allowed.

CITI_EARLY_CAREER_IDS = ["104927164512", "104879536048", "104700000001"]


def sitemap_company():
    return CompanyCfg(
        name="Citi",
        ats="talentbrew",
        talentbrew_host="jobs.citi.com",
        talentbrew_site_id="287",
        talentbrew_listing="sitemap",
        source_url="https://jobs.citi.com/search-jobs",
        terms=("intern", "internship"),
    )


def job_page(title="Software Intern"):
    data = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": title,
        "datePosted": "2026-12-01",
        "description": "<p>Build things.</p>",
    }
    return (
        '<html><head><script type="application/ld+json">'
        f"{json.dumps(data)}</script></head><body></body></html>"
    )


class SitemapSite:
    """Serve the sitemap and job pages, recording every requested URL."""

    def __init__(self, sitemap=None, pages=None):
        self.sitemap = text_fixture("talentbrew_sitemap.xml") if sitemap is None else sitemap
        self.pages = pages or {}
        self.requested = []

    def __call__(self, url, _name):
        self.requested.append(url)
        if url.endswith("/sitemap.xml"):
            return self.sitemap
        outcome = self.pages.get(url.rsplit("/", 1)[1], job_page())
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def source(self, **kwargs):
        def no_search(url, _name):
            raise AssertionError(f"the search endpoint must not be requested: {url}")

        return TalentBrewSource(
            request_text=self, request_json=no_search, sleeper=lambda _s: None, **kwargs
        )


def gone(status=404):
    return SourceFetchError("gone", status_code=status, retryable=False)


def large_sitemap(total):
    entries = "".join(
        f"<url><loc>https://jobs.citi.com/job/x/software-intern-{n}/287/{1000 + n}</loc></url>"
        for n in range(total)
    )
    return f"<urlset>{entries}</urlset>"


def test_sitemap_listing_fetches_only_early_career_job_pages_of_this_site():
    site = SitemapSite()
    source = site.source()

    rows = source.fetch(sitemap_company())

    assert [row["extra"]["talentbrew_posting_id"] for row in rows] == CITI_EARLY_CAREER_IDS
    assert site.requested[0] == "https://jobs.citi.com/sitemap.xml"
    assert all("/job/" in url and "/287/" in url for url in site.requested[1:])
    assert not any("/search-jobs" in url for url in site.requested)
    assert source.last_health_diagnostics.complete
    assert not source.last_health_diagnostics.truncated


def test_sitemap_rows_keep_the_posting_identity_of_the_search_listing():
    row = SitemapSite().source().fetch(sitemap_company())[0]

    assert row["source_url"] == (
        "https://jobs.citi.com/job/mumbai/young-apprentice-c00-mumbai/287/104927164512"
    )
    assert row["extra"]["source_id"] == "104927164512"
    assert row["extra"]["source_requisition_id"] == "104927164512"
    assert row["extra"]["source_scope"] == "jobs.citi.com:287"
    assert row["extra"]["official_category"] == ""
    assert row["date_posted"] == "2026-12-01"


@pytest.mark.parametrize("status", [404, 410])
def test_a_posting_removed_since_the_sitemap_was_built_is_skipped(status):
    site = SitemapSite(pages={"104927164512": gone(status)})
    source = site.source()

    rows = source.fetch(sitemap_company())

    assert len(rows) == 2
    assert source.last_health_diagnostics.complete


def test_most_of_a_small_board_missing_makes_the_list_incomplete():
    site = SitemapSite(pages={posting: gone() for posting in CITI_EARLY_CAREER_IDS[:2]})
    source = site.source()

    assert len(source.fetch(sitemap_company())) == 1
    health = source.last_health_diagnostics
    assert health.incomplete and not health.complete
    assert "job_pages_missing" in health.reason_codes


def test_many_missing_job_pages_make_the_list_incomplete():
    site = SitemapSite(large_sitemap(20), pages={str(1000 + n): gone() for n in range(5)})
    source = site.source()

    assert len(source.fetch(sitemap_company())) == 15
    health = source.last_health_diagnostics
    assert health.incomplete and not health.complete
    assert "job_pages_missing" in health.reason_codes


def test_an_unparseable_job_page_is_skipped_and_the_list_is_incomplete():
    site = SitemapSite(pages={"104927164512": "<html><body>Moved</body></html>"})
    source = site.source()

    assert len(source.fetch(sitemap_company())) == 2
    health = source.last_health_diagnostics
    assert health.incomplete and not health.complete
    assert health.schema_error_row_count == 1


@pytest.mark.parametrize(
    "outcome", [gone(), "<html><body>Moved</body></html>"], ids=["all-missing", "all-unparseable"]
)
def test_no_readable_job_page_at_all_is_a_failure_not_an_empty_board(outcome):
    site = SitemapSite(pages={posting: outcome for posting in CITI_EARLY_CAREER_IDS})

    with pytest.raises(SourceSchemaError):
        site.source().fetch(sitemap_company())


@pytest.mark.parametrize(
    "outcome",
    [gone(403), "<html><body>verify you are human</body></html>"],
    ids=["403", "challenge"],
)
def test_an_access_refusal_stops_the_source_at_once(outcome):
    site = SitemapSite(pages={"104927164512": outcome})

    with pytest.raises(SourceFetchError):
        site.source().fetch(sitemap_company())

    assert len(site.requested) == 2


@pytest.mark.parametrize(
    "sitemap",
    ["", "<html><body>Not found</body></html>", "<urlset></urlset>",
     "<sitemapindex><sitemap><loc>https://jobs.citi.com/sitemap-1.xml</loc></sitemap></sitemapindex>"],
    ids=["blank", "html", "no-entries", "index"],
)
def test_a_sitemap_without_job_pages_is_not_an_empty_board(sitemap):
    source = SitemapSite(sitemap).source()

    with pytest.raises(SourceSchemaError):
        source.fetch(sitemap_company())
    assert not source.last_health_diagnostics.complete


def test_a_sitemap_with_no_early_career_titles_is_a_complete_empty_result():
    sitemap = "<urlset><url><loc>https://jobs.citi.com/job/x/senior-engineer/287/1</loc></url></urlset>"
    source = SitemapSite(sitemap).source()

    assert source.fetch(sitemap_company()) == []
    assert source.last_health_diagnostics.complete


def test_sitemap_job_pages_are_bounded_and_the_overflow_is_reported():
    site = SitemapSite(large_sitemap(7))
    source = site.source(max_job_pages=5)

    assert len(source.fetch(sitemap_company())) == 5
    assert len(site.requested) == 6
    health = source.last_health_diagnostics
    assert health.truncated and not health.complete


def test_employers_that_currently_collect_nothing_use_the_sitemap_listing():
    companies = {c.name: c for c in load_watchlist(DEFAULT_WATCHLIST_PATH).companies}

    for name in ("Citi", "Moody's", "Boeing"):
        assert companies[name].talentbrew_listing == "sitemap", name
    assert companies["Barclays"].talentbrew_listing == ""


@pytest.mark.parametrize("mode", ["", "feed"], ids=["search-needs-category", "unknown-mode"])
def test_listing_mode_is_validated(tmp_path, mode):
    path = tmp_path / "watchlist.yml"
    path.write_text(
        "companies:\n"
        "  - name: Example\n"
        "    ats: talentbrew\n"
        "    talentbrew_host: jobs.example.com\n"
        "    talentbrew_site_id: '1'\n"
        f"    talentbrew_listing: '{mode}'\n"
        "    source_url: https://jobs.example.com/search-jobs\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError):
        load_watchlist(path)


def unavailable(status=500):
    return SourceFetchError("unavailable", status_code=status, retryable=True)


@pytest.mark.parametrize("status", [500, None], ids=["server-error", "timeout"])
def test_a_few_job_pages_that_keep_failing_do_not_lose_the_rest(status):
    site = SitemapSite(large_sitemap(20), pages={"1000": unavailable(status)})
    source = site.source()

    assert len(source.fetch(sitemap_company())) == 19
    health = source.last_health_diagnostics
    assert health.incomplete and not health.complete
    assert "job_pages_unavailable" in health.reason_codes


def test_many_failing_job_pages_fail_the_source_without_visiting_them_all():
    site = SitemapSite(large_sitemap(100), pages={str(1000 + n): unavailable() for n in range(100)})

    with pytest.raises(SourceFetchError):
        site.source(max_attempts=1).fetch(sitemap_company())

    assert len(site.requested) < 20


def test_a_rate_limit_stops_the_source_at_once():
    site = SitemapSite(large_sitemap(20), pages={"1000": unavailable(429)})

    with pytest.raises(SourceFetchError):
        site.source(max_attempts=1).fetch(sitemap_company())

    assert len(site.requested) == 2


# Some tenant templates publish no structured data, only the rendered job page.


def rendered_rows(page, posting="104937377424"):
    sitemap = (
        "<urlset><url><loc>https://jobs.citi.com/job/glendale/software-intern/287/"
        f"{posting}</loc></url></urlset>"
    )
    source = SitemapSite(sitemap, pages={posting: page}).source()
    return source, source.fetch(sitemap_company())


def test_a_job_page_without_structured_data_is_read_from_the_job_block():
    source, [row] = rendered_rows(text_fixture("talentbrew_detail_rendered.html"))

    assert row["title"] == "Software Engineering Intern, Glendale, CA, Summer 2027"
    assert row["location"] == "Glendale, California, United States"
    assert row["date_posted"] == "2026-12-22"
    assert "Currently enrolled in a degree program" in row["description"]
    assert "Unrelated boilerplate" not in row["description"]
    assert "Technology" in row["internship_type"]
    assert row["extra"]["source_requisition_id"] == "104937377424"
    assert source.last_health_diagnostics.complete


@pytest.mark.parametrize(
    "spoil",
    [
        lambda page: page.replace('data-job-id="104937377424"', 'data-job-id="1"'),
        lambda page: page.replace('class="ats-description"', 'class="other"'),
        lambda page: page.replace("data-tm-job-name=", "data-other="),
        lambda page: page.replace(
            "<body>", '<body><script type="application/ld+json">{"@type": "JobPosting",,}</script>'
        ),
    ],
    ids=["another-posting", "no-description", "no-title", "broken-structured-data"],
)
def test_an_unreliable_rendered_page_is_not_read(spoil):
    page = spoil(text_fixture("talentbrew_detail_rendered.html"))

    with pytest.raises(SourceSchemaError):
        rendered_rows(page)


# --- review corrections: URL forms, sitemap completeness, identity conflicts ---

CITI_JOB_PATHS = [
    "job/mumbai/young-apprentice-c00-mumbai/287/104927164512",
    "job/penang/internship-penang-malaysia-apac-2027/287/104879536048",
    "job/london/banking-summer-analyst-london-2027/287/104700000001",
]


def urlset(*locations):
    entries = "".join(f"<url><loc>{location}</loc></url>" for location in locations)
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'
    )


@pytest.mark.parametrize(
    "form",
    [
        "https://jobs.citi.com/{path}/",
        "https://jobs.citi.com//{path}",
        "https://jobs.citi.com/es/{path}",
        "https://jobs.citi.com/pt-br/{path}/",
        "https://jobs.citi.com/zh-TW/{path}",
        "https://JOBS.CITI.COM/{path}",
        "https://jobs.citi.com:443/{path}",
        "http://jobs.citi.com/{path}",
    ],
    ids=[
        "trailing-slash",
        "double-slash",
        "language",
        "region-and-slash",
        "region-uppercase",
        "host-case",
        "default-port",
        "http",
    ],
)
def test_equivalent_sitemap_urls_collect_the_same_postings(form):
    site = SitemapSite(urlset(*(form.format(path=path) for path in CITI_JOB_PATHS)))
    source = site.source()

    rows = source.fetch(sitemap_company())

    assert [row["extra"]["talentbrew_posting_id"] for row in rows] == CITI_EARLY_CAREER_IDS
    assert not any(url.endswith("/") for url in site.requested)
    assert all(url.startswith("https://jobs.citi.com/") for url in site.requested)
    assert source.last_health_diagnostics.complete


@pytest.mark.parametrize("order", [1, -1], ids=["translation-first", "translation-last"])
def test_a_posting_listed_in_two_languages_is_read_once_from_the_unprefixed_page(order):
    variants = [
        "https://jobs.citi.com/es/job/madrid/programa-de-verano/287/104927164512",
        "https://jobs.citi.com/job/madrid/summer-intern-programme/287/104927164512",
    ][::order]
    site = SitemapSite(urlset(*variants))

    rows = site.source().fetch(sitemap_company())

    assert len(rows) == 1
    assert site.requested[1:] == [variants[0 if order == -1 else 1]]


def whole(entries=3):
    return urlset(*(f"https://jobs.citi.com/{path}" for path in CITI_JOB_PATHS[:entries]))


@pytest.mark.parametrize(
    "sitemap",
    [
        whole(1).removesuffix("</urlset>") + "<url><loc>https://jobs.citi.com/job/x/softw",
        whole(2).removesuffix("</urlset>"),
        whole(1).removesuffix("</url></urlset>"),
        "<urlset><url><loc>https://jobs.citi.com/job/x/intern/287/1</loc></url></urlset>junk<",
        '<!DOCTYPE urlset [<!ENTITY a "intern">]>' + whole().split("?>", 1)[1],
        "<html><body><loc>https://jobs.citi.com/job/x/intern/287/1</loc></body></html>",
        "<sitemapindex><sitemap><loc>https://jobs.citi.com/job/x/intern/287/1</loc>"
        "</sitemap></sitemapindex>",
    ],
    ids=[
        "cut-inside-a-url",
        "root-never-closed",
        "url-never-closed",
        "trailing-garbage",
        "document-type",
        "html-page",
        "sitemap-index",
    ],
)
def test_an_incomplete_or_malformed_sitemap_is_a_failure(sitemap):
    site = SitemapSite(sitemap)
    source = site.source()

    with pytest.raises(SourceSchemaError):
        source.fetch(sitemap_company())

    assert len(site.requested) == 1
    assert not source.last_health_diagnostics.complete


def test_an_oversized_sitemap_is_refused(monkeypatch):
    import watcher.sources.sitemap as module

    monkeypatch.setattr(module, "MAX_SITEMAP_URLS", 2)

    with pytest.raises(SourceSchemaError):
        SitemapSite(whole(3)).source().fetch(sitemap_company())


def test_valid_sitemap_variations_still_parse():
    first, second = (f"https://jobs.citi.com/{path}" for path in CITI_JOB_PATHS[:2])
    sitemap = (
        '﻿\n  <?xml version="1.0" encoding="UTF-8"?>\n'
        '<?xml-stylesheet type="text/xsl" href="/sitemap.xsl"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"\n'
        ' xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">\n'
        f"<!-- comment --><url>\n <loc>\n  {first}\n </loc><lastmod>2026-12-01</lastmod>\n"
        "<image:image><image:loc>https://jobs.citi.com/job/x/intern-photo/287/5</image:loc>"
        "</image:image></url>\n"
        f"<url><loc><![CDATA[{second}]]></loc></url>\n</urlset>\n"
    )
    site = SitemapSite(sitemap)

    rows = site.source().fetch(sitemap_company())

    assert [row["extra"]["talentbrew_posting_id"] for row in rows] == CITI_EARLY_CAREER_IDS[:2]


def described_page(**fields):
    data = {
        "@type": "JobPosting",
        "title": "Software Intern",
        "description": "<p>Build things.</p>",
        **fields,
    }
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def block_page(posting_id, **fields):
    return (
        described_page(**fields)
        + '<div data-selector-name="jobdetails" data-tm-job-name="Other" '
        + f'data-job-id="{posting_id}"></div>'
    )


OTHER_POSTING = "https://jobs.citi.com/job/london/another-role/287/999999999999"
FIRST, SECOND, THIRD = CITI_EARLY_CAREER_IDS


@pytest.mark.parametrize(
    "page",
    [
        described_page(url=OTHER_POSTING),
        described_page(url=OTHER_POSTING + "/?src=share#apply"),
        described_page(url="/es/job/london/another-role/287/999999999999"),
        described_page(url="https://www.jobs.citi.com/job/x/y/287/999999999999"),
        described_page(url="https://jobs.citi.com/job/x/y/999/999999999999"),
        described_page(**{"@id": OTHER_POSTING}),
        described_page(mainEntityOfPage={"@type": "WebPage", "@id": OTHER_POSTING}),
        block_page("999999999999"),
    ],
    ids=["url", "url-decorated", "relative", "www", "other-site", "id", "main-entity", "block"],
)
def test_a_detail_page_describing_another_posting_is_not_published(page):
    site = SitemapSite(pages={FIRST: page})
    source = site.source()

    rows = source.fetch(sitemap_company())

    assert [row["extra"]["talentbrew_posting_id"] for row in rows] == [SECOND, THIRD]
    health = source.last_health_diagnostics
    assert health.incomplete and not health.complete
    assert "job_identity_conflict" in health.reason_codes


@pytest.mark.parametrize(
    "url",
    [
        f"https://jobs.citi.com/job/mumbai/renamed-title/287/{FIRST}",
        f"https://jobs.citi.com/es/job/mumbai/aprendiz/287/{FIRST}/",
        f"https://www.jobs.citi.com/job/mumbai/x/287/{FIRST}?utm_source=feed",
        f"/job/mumbai/x/287/{FIRST}",
        f"https://citi.wd5.myworkdayjobs.com/en-US/2/job/Mumbai/Apprentice_{SECOND}",
        "https://jobs.citi.com/search-jobs",
        "",
    ],
    ids=["renamed", "translated", "www-query", "relative", "apply-host", "listing", "absent"],
)
def test_equivalent_detail_urls_are_not_a_conflict(url):
    site = SitemapSite(pages={FIRST: block_page(FIRST, url=url)})
    source = site.source()

    rows = source.fetch(sitemap_company())

    assert [row["extra"]["talentbrew_posting_id"] for row in rows] == CITI_EARLY_CAREER_IDS
    assert source.last_health_diagnostics.complete


def test_a_sitemap_where_every_page_describes_another_posting_is_a_failure():
    pages = {posting: described_page(url=OTHER_POSTING) for posting in CITI_EARLY_CAREER_IDS}

    with pytest.raises(SourceSchemaError):
        SitemapSite(pages=pages).source().fetch(sitemap_company())


def test_a_search_listing_skips_a_detail_that_describes_another_posting():
    payloads = iter(
        (json_fixture("talentbrew_search_page_1.json"), json_fixture("talentbrew_search_page_2.json"))
    )

    def one_conflict(url, source_name):
        if url.endswith("/97500000001"):
            return described_page(url="https://search.jobs.barclays/job/x/y/13015/111")
        return detail_request(url, source_name)

    source = TalentBrewSource(
        request_json=lambda _url, _name: next(payloads), request_text=one_conflict, page_size=2
    )

    rows = source.fetch(company())

    assert [row["extra"]["talentbrew_posting_id"] for row in rows] == ["97463249760", "97500000002"]
    health = source.last_health_diagnostics
    assert health.incomplete and not health.complete
    assert "job_identity_conflict" in health.reason_codes
