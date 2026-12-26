"""One employer posting under two addresses must stay one posting.

A public list links IBM and Siemens postings differently from the employers' own career sites. Stored again under the
second address, a posting would be alerted a second time. The second address counts only for a link that names one
posting; any other link compares as before, so two openings never become one.
"""

import re
from pathlib import Path

import pytest

from app import dedupe as dedupe_module
from app.dedupe import analyzed_job_ids, comparison_url, dedupe

IBM_OWN = "https://careers.ibm.com/careers/JobDetail?jobId=123456"
IBM_LISTED = "https://careers.ibm.com/en_US/careers/JobDetail?jobId=123456"
SIEMENS_OWN = "https://jobs.siemens.com/en_US/externaljobs/JobDetail/526187"
SIEMENS_LISTED = "https://siemens.avature.net/en_US/externaljobs/JobDetail/526187"
PAIRS = [("IBM", "ibm", IBM_OWN, IBM_LISTED, "ibm:123456"), ("Siemens", "siemens", SIEMENS_OWN, SIEMENS_LISTED, "526187")]


def _own(company, adapter, url, requisition, title, location):
    return {"company": company, "title": title, "location": location, "source_url": url, "_row_number": 1,
            "extra": {"source": "direct", "source_adapter": adapter, "source_requisition_id": requisition}}


def _listed(company, url, title, location):
    return {"company": company, "title": title, "location": location, "source_url": url, "_row_number": 2,
            "extra": {"source": "backstop", "source_adapter": "github_listings"}}


@pytest.mark.parametrize("company, adapter, own, listed, requisition", PAIRS)
def test_listed_link_and_own_link_are_one_posting(company, adapter, own, listed, requisition):
    rows = [_own(company, adapter, own, requisition, "Software Intern (Summer 2027)", "Mason, Ohio"),
            _listed(company, listed, "Software Developer Intern", "Mason, OH")]

    unique, report = dedupe(rows)

    assert len(unique) == 1
    assert unique[0]["source_url"] == own
    assert report[0]["matched_on"] == "source_url"


@pytest.mark.parametrize("company, adapter, own, listed, requisition", PAIRS)
def test_same_title_and_place_keeps_the_plain_id(company, adapter, own, listed, requisition):
    rows = [_own(company, adapter, own, requisition, "Software Intern", "Mason, OH"),
            _listed(company, listed, "Software Intern", "Mason, OH")]

    unique, _ = dedupe(rows)

    assert analyzed_job_ids(unique) == analyzed_job_ids([rows[0]])


@pytest.mark.parametrize("company, adapter, own, listed, requisition", PAIRS)
def test_another_posting_number_stays_a_second_posting(company, adapter, own, listed, requisition):
    other = listed.replace("123456", "123457").replace("526187", "526188")
    rows = [_own(company, adapter, own, requisition, "Software Intern", "Mason, OH"),
            _listed(company, other, "Software Intern", "Mason, OH")]

    assert len(dedupe(rows)[0]) == 2


def test_both_addresses_compare_as_one_page():
    assert comparison_url(IBM_LISTED) == comparison_url(IBM_OWN)
    assert comparison_url(SIEMENS_LISTED) == comparison_url(SIEMENS_OWN)


@pytest.mark.parametrize("url", [
    "https://careers.example.com/en_US/careers/JobDetail?jobId=123456",
    "https://acme.avature.net/en_US/externaljobs/JobDetail/526187",
    "https://siemens.avature.net/en_US/campus/JobDetail/526187",
    "https://careers.ibm.com/en_US/careers/SearchJobs?jobId=123456",
])
def test_other_sites_and_pages_are_compared_as_before(url):
    other = url.replace("/en_US", "") if "avature" not in url else url.replace("acme.avature.net", "jobs.acme.com").replace(
        "siemens.avature.net", "jobs.siemens.com")

    assert comparison_url(url) != comparison_url(other)


@pytest.mark.parametrize("company, adapter, own, listed, requisition", PAIRS)
def test_a_listed_copy_naming_another_place_is_one_posting_at_the_employers(company, adapter, own, listed, requisition):
    # One posting page is one opening, as for an identical link; the employer's own place is the one kept.
    rows = [_own(company, adapter, own, requisition, "Software Intern", "Austin, TX"),
            {**_listed(company, listed, "Software Intern", "London, United Kingdom"), "_row_number": 3}]
    for order in (rows, rows[::-1]):
        kept, _report = dedupe([dict(r) for r in order])
        assert [r["location"] for r in kept] == ["Austin, TX"]


@pytest.mark.parametrize("company, adapter, own, listed, requisition", PAIRS)
def test_a_listed_copy_never_changes_the_own_rows_identity(company, adapter, own, listed, requisition):
    """Siemens rows carry no location: taking the list's one would give the stored posting a new ID."""
    rows = [_own(company, adapter, own, requisition, "Software Intern (Summer 2027)", ""),
            {**_listed(company, listed, "Software Developer Intern", "Mason, OH"), "description": "Listed text"}]
    alone = analyzed_job_ids(dedupe([_own(company, adapter, own, requisition, "Software Intern (Summer 2027)", "")])[0])

    unique, _ = dedupe(rows)

    assert analyzed_job_ids(unique) == alone
    assert (unique[0]["location"], unique[0]["title"]) == ("", "Software Intern (Summer 2027)")
    assert unique[0]["description"] == "Listed text"


def test_copies_under_one_address_still_fill_a_blank_location():
    """Unchanged behaviour: stored IDs of rows merged this way already include the filled location."""
    rows = [_own("IBM", "ibm", IBM_OWN, "ibm:123456", "Software Intern", ""),
            _listed("IBM", IBM_OWN, "Software Intern", "Mason, OH")]

    assert dedupe(rows)[0][0]["location"] == "Mason, OH"


# --- The second address counts only for a link that names one posting, as the employer's own adapter writes it ----

IBM = ("https://careers.ibm.com/careers/JobDetail", "https://careers.ibm.com/en_US/careers/JobDetail")
SIEMENS = ("https://jobs.siemens.com/en_US/externaljobs/JobDetail",
           "https://siemens.avature.net/en_US/externaljobs/JobDetail")


def _two_listed(company, first_url, second_url, *, same_title=False):
    second_title = "Software Intern" if same_title else "Hardware Intern"
    return [_listed(company, first_url, "Software Intern", "Austin, TX"),
            {**_listed(company, second_url, second_title, "Boston, MA"), "_row_number": 3}]


@pytest.mark.parametrize("query", [
    "", "?jobId=", "?jobId", "?jobId=abc", "?jobId=12a", "?jobId=0", "?jobId=012345", "?jobId=-5", "?jobId=+5",
    "?jobId=%205", "?jobId=%D9%A1%D9%A2", "?jobId=1&jobId=2", "?jobId=1&jobId=1", "?jobId=1&jobId=",
    "?jobid=123456", "?jobId=123456&JobID=999", "?jobId=123456&id=999", "?id=123456", "?jobId=123456#jobId=999",
])
def test_ibm_links_without_one_clear_posting_number_stay_apart(query):
    rows = _two_listed("IBM", IBM[0] + query, IBM[1] + query)

    assert len(dedupe(rows)[0]) == 2
    assert len(dedupe(rows[::-1])[0]) == 2


@pytest.mark.parametrize("tail", [
    "", "/", "/0", "/012345", "/abc", "/12a", "/%D9%A1%D9%A2", "/111/526187", "/Software-Intern/526187",
    "/526187/apply-now", "/526187?jobId=999", "/526187?folderId=3", "/526187#/job/999",
])
def test_siemens_links_without_one_clear_posting_number_stay_apart(tail):
    rows = _two_listed("Siemens", SIEMENS[0] + tail, SIEMENS[1] + tail)

    assert len(dedupe(rows)[0]) == 2
    assert len(dedupe(rows[::-1])[0]) == 2


@pytest.mark.parametrize("own, listed", [
    (IBM[0].replace("https:", "http:") + "?jobId=123456", IBM[1].replace("https:", "http:") + "?jobId=123456"),
    ("https://careers.ibm.com:8443/careers/JobDetail?jobId=123456",
     "https://careers.ibm.com:8443/en_US/careers/JobDetail?jobId=123456"),
    ("https://someone@careers.ibm.com/careers/JobDetail?jobId=123456",
     "https://someone@careers.ibm.com/en_US/careers/JobDetail?jobId=123456"),
    ("https://careers.ibm.com/careers/JobDetail?jobId=123456",
     "https://careers.ibm.com/fr_FR/careers/JobDetail?jobId=123456"),
    ("https://careers.ibm.com.example.com/careers/JobDetail?jobId=123456",
     "https://careers.ibm.com.example.com/en_US/careers/JobDetail?jobId=123456"),
])
def test_only_the_observed_address_on_the_employers_own_host_is_a_second_address(own, listed):
    assert comparison_url(own) != comparison_url(listed)


@pytest.mark.parametrize("company, first, second", [
    ("IBM", IBM[0] + "?jobId=123456", IBM[1] + "?jobId=123457"),
    ("Siemens", SIEMENS[0] + "/526187", SIEMENS[1] + "/526188"),
])
def test_different_posting_numbers_with_one_title_stay_two(company, first, second):
    assert len(dedupe(_two_listed(company, first, second, same_title=True))[0]) == 2


@pytest.mark.parametrize("extra", ["", "&utm_source=list", "&ref=list", "&lang=en"])
def test_tracking_and_presentation_parameters_do_not_hide_the_posting_number(extra):
    rows = _two_listed("IBM", IBM[0] + "?jobId=123456", IBM[1] + "?jobId=123456" + extra)

    assert len(dedupe(rows)[0]) == 1


@pytest.mark.parametrize("company, adapter, own, listed, requisition", PAIRS)
def test_feed_only_pair_merges_in_either_order_without_titles_or_places(company, adapter, own, listed, requisition):
    rows = [_listed(company, own, "", ""), {**_listed(company, listed, "", ""), "_row_number": 3}]

    assert len(dedupe(rows)[0]) == 1
    assert len(dedupe(rows[::-1])[0]) == 1


@pytest.mark.parametrize("company, adapter, own, listed, requisition", PAIRS)
def test_input_order_does_not_change_the_kept_posting(company, adapter, own, listed, requisition):
    rows = [_own(company, adapter, own, requisition, "Software Intern", "Mason, OH"),
            _listed(company, listed, "Developer Intern", "Mason, Ohio")]

    forward, backward = dedupe([dict(r) for r in rows])[0], dedupe([dict(r) for r in rows[::-1]])[0]

    assert [r["source_url"] for r in forward] == [r["source_url"] for r in backward] == [own]
    assert analyzed_job_ids(forward) == analyzed_job_ids(backward)


def test_openings_that_share_a_title_and_place_keep_their_suffixed_ids():
    """Two openings with one company, title and place are told apart by a suffixed ID; a listed copy changes neither."""
    own = [_own("IBM", "ibm", IBM[0] + "?jobId=123456", "ibm:123456", "Software Intern", "Austin, TX"),
           _own("IBM", "ibm", IBM[0] + "?jobId=123457", "ibm:123457", "Software Intern", "Austin, TX")]
    alone = sorted(analyzed_job_ids(dedupe([dict(r) for r in own])[0]))

    unique, _ = dedupe([*(dict(r) for r in own), _listed("IBM", IBM[1] + "?jobId=123457", "Intern", "Austin, TX")])

    assert len(alone) == len(set(alone)) == 2
    assert sorted(analyzed_job_ids(unique)) == alone


def test_the_same_number_at_two_employers_stays_two():
    rows = [_listed("IBM", IBM[1] + "?jobId=526187", "Software Intern", "Austin, TX"),
            {**_listed("Siemens", SIEMENS[1] + "/526187", "Software Intern", "Austin, TX"), "_row_number": 3}]

    assert len(dedupe(rows)[0]) == 2


# --- Addresses a job list uses for employers whose own postings were stored twice in production --------------------

TIKTOK_ID, BYTEDANCE_ID = "7713951290480806197", "7642450978503641397"
ICIMS_FLAGS = "?mobile=true&needsRedirect=false"
SECOND_ADDRESSES = {
    "tiktok-search": ("TikTok", "bytedance_careers", f"https://lifeattiktok.com/position/{TIKTOK_ID}/detail",
                      f"https://lifeattiktok.com/search/{TIKTOK_ID}", f"bytedance_careers:tiktok:{TIKTOK_ID}"),
    "bytedance-second-site": ("ByteDance", "bytedance_careers",
                              f"https://joinbytedance.com/position/{BYTEDANCE_ID}/detail",
                              f"https://jobs.bytedance.com/en/position/{BYTEDANCE_ID}/detail",
                              f"bytedance_careers:en:{BYTEDANCE_ID}"),
    "amd-front-end-flag": ("AMD", "icims", "https://careers.amd.com/jobs/90305?lang=en-us",
                           "https://careers.amd.com/jobs/90305?icims=1", "careers.amd.com:90305"),
    "garmin-front-end-flag": ("Garmin", "icims", "https://careers.garmin.com/jobs/20129?lang=en-us",
                              "https://careers.garmin.com/jobs/20129?icims=1", "careers.garmin.com:20129"),
    "sig-portal": ("SIG", "icims", "https://careers.sig.com/jobs/10837?lang=en-us",
                   "https://careers-sig.icims.com/jobs/10837/job" + ICIMS_FLAGS, "careers.sig.com:10837"),
    "ice-portal": ("ICE", "icims", "https://careers.ice.com/jobs/14055",
                   "https://careers-ice.icims.com/jobs/14055/software-intern/job" + ICIMS_FLAGS, "careers.ice.com:14055"),
    "ice-jibe-host": ("ICE", "icims", "https://careers.ice.com/jobs/14057",
                      "https://ice.jibeapply.com/jobs/14057?icims=1", "careers.ice.com:14057"),
    "schneider-jibe-host": ("Schneider Electric", "icims", "https://careers.se.com/jobs/145215?lang=en-us",
                            "https://se.jibeapply.com/jobs/145215?icims=1&lang=en-us", "careers.se.com:145215"),
    "workday-site-case": ("Amgen", "workday",
                          "https://amgen.wd1.myworkdayjobs.com/Careers/job/United-States---Remote/ML-Intern_R-255709",
                          "https://amgen.wd1.myworkdayjobs.com/careers/job/United-States---Remote/ML-Intern_R-255709",
                          "R-255709"),
}
SECOND = list(SECOND_ADDRESSES.values())
NAMES = list(SECOND_ADDRESSES)


@pytest.mark.parametrize("company, adapter, own, listed, requisition", SECOND, ids=NAMES)
def test_a_second_address_and_the_own_link_are_one_posting(company, adapter, own, listed, requisition):
    direct = _own(company, adapter, own, requisition, "Software Intern (Summer 2027)", "Austin, Texas")
    listed_copy = _listed(company, listed, "Software Developer Intern", "Austin, TX")
    alone = analyzed_job_ids(dedupe([_own(company, adapter, own, requisition, "Software Intern (Summer 2027)",
                                          "Austin, Texas")])[0])

    for rows in ([direct, listed_copy], [dict(listed_copy), dict(direct)]):
        unique, _ = dedupe([{**row, "extra": dict(row["extra"])} for row in rows])

        assert len(unique) == 1
        assert unique[0]["source_url"] == own
        assert analyzed_job_ids(unique) == alone


@pytest.mark.parametrize("company, adapter, own, listed, requisition", SECOND, ids=NAMES)
def test_a_second_address_with_another_number_stays_a_second_posting(company, adapter, own, listed, requisition):
    other = listed
    for number in (TIKTOK_ID, BYTEDANCE_ID, "90305", "20129", "10837", "14055", "14057", "145215", "255709"):
        other = other.replace(number, str(int(number) + 1))
    assert other != listed
    rows = [_own(company, adapter, own, requisition, "Software Intern", "Austin, TX"),
            _listed(company, other, "Software Intern", "Austin, TX")]

    assert len(dedupe(rows)[0]) == 2


@pytest.mark.parametrize("own, listed", [
    # A search page, not one posting's address.
    (f"https://lifeattiktok.com/position/{TIKTOK_ID}/detail", f"https://lifeattiktok.com/search/{TIKTOK_ID}?keyword=x"),
    (f"https://joinbytedance.com/position/{BYTEDANCE_ID}/detail",
     f"https://jobs.bytedance.com/zh/position/{BYTEDANCE_ID}/detail"),
    ("https://careers.amd.com/jobs/90305", "https://careers.amd.com/jobs/90305?icims=2"),
    ("https://careers.amd.com/jobs/90305", "https://careers.amd.com/jobs/90305?icims=1&folderId=7"),
    ("https://careers.other.com/jobs/10837", "https://careers-other.icims.com/jobs/10837/job"),
    ("https://careers.sig.com/jobs/10837", "http://careers-sig.icims.com/jobs/10837/job"),
    ("https://careers.sig.com/jobs/10837", "https://careers-sig.icims.com.example.com/jobs/10837/job"),
    ("https://acme.wd1.myworkdayjobs.com/Careers/job/Austin/Intern_R-1",
     "https://acme.wd1.myworkdayjobs.com/Openings/job/Austin/Intern_R-1"),
    ("https://jobs.example.com/Careers/job/1", "https://jobs.example.com/careers/job/1"),
])
def test_links_outside_the_observed_forms_compare_as_before(own, listed):
    assert comparison_url(own) != comparison_url(listed)


def test_a_google_requisition_and_the_number_in_its_link_are_one_posting():
    url = "https://www.google.com/about/careers/applications/jobs/results/88570332985598662"
    direct = _own("Google", "google_careers", url, "google:88570332985598662", "Silicon Intern, Summer 2027",
                  "Sunnyvale, CA")
    direct["extra"]["source_system"] = "google"

    unique, _ = dedupe([direct, _listed("Google", url, "Silicon Engineering Intern", "Sunnyvale, CA")])

    assert len(unique) == 1
    assert unique[0]["title"] == "Silicon Intern, Summer 2027"


def test_two_google_numbers_stay_two_postings():
    base = "https://www.google.com/about/careers/applications/jobs/results/"
    direct = _own("Google", "google_careers", base + "111111111111111111", "google:111111111111111111",
                  "Silicon Intern", "Sunnyvale, CA")
    direct["extra"]["source_system"] = "google"

    assert len(dedupe([direct, _listed("Google", base + "222222222222222222", "Silicon Intern",
                                       "Sunnyvale, CA")])[0]) == 2


# --- The front-end flag belongs to iCIMS career sites: it counts only on an employer's own known one -------------

def _apart(first_url, second_url, company="Acme"):
    """Two openings that only their links could join: different titles and places, from a job list."""
    rows = [_listed(company, first_url, "Software Intern", "Austin, TX"),
            {**_listed(company, second_url, "Data Scientist Intern", "Boston, MA"), "_row_number": 3}]
    return len(dedupe([dict(r) for r in rows])[0]) == len(dedupe([dict(r) for r in rows[::-1]])[0]) == 2


@pytest.mark.parametrize("url", [
    "https://jobs.example.com/jobs/123456", "https://boards.greenhouse.io/jobs/123456",
    "https://careers.na.panasonic.com/jobs/123456", "https://careers.amd.com.example.com/jobs/123456",
    "https://acme.jibeapply.com/jobs/123456", "https://careers-acme.icims.com/jobs/123456",
])
def test_the_icims_flag_is_kept_on_unrecognized_hosts(url):
    assert comparison_url(url) != comparison_url(url + "?icims=1")
    assert _apart(url, url + "?icims=1")


@pytest.mark.parametrize("host", [
    "careers.amd.com", "careers.se.com", "careers.rivian.com", "careers.ice.com", "careers.jhuapl.edu",
    "careers.garmin.com", "jobs.aon.com", "careers.docusign.com", "careers.sig.com", "jobs.zs.com",
    "githubinc.jibeapply.com",
])
def test_the_icims_flag_is_dropped_on_an_employers_icims_career_site(host):
    url = f"https://{host}/jobs/90305"

    assert comparison_url(url + "?icims=1") == comparison_url(url + "?lang=en-us")


def test_every_listed_icims_career_site_is_a_configured_one():
    watchlist = (Path(__file__).resolve().parents[2] / "watcher" / "watchlist.yml").read_text(encoding="utf-8")
    configured = set(re.findall(r'icims_host:\s*"([^"]+)"', watchlist))

    assert dedupe_module._ICIMS_CAREER_SITES == {host for host in configured if not host.endswith(".icims.com")}


@pytest.mark.parametrize("first, second", [
    ("/jobs/90305", "/jobs/90306?icims=1"),
    ("/jobs/90305", "/jobs/90305?icims=1&jobId=90306"),
    ("/jobs/90305", "/jobs/90305?icims=1&icims=2"),
    ("/jobs/90305", "/jobs/90305?icims=01"),
    ("/jobs/90305", "/jobs/90305?ICIMS=1"),
    ("/jobs/90305", "/jobs/090305?icims=1"),
    ("/jobs/90305", "/jobs/90305/other?icims=1"),
    ("/jobs/90305", "/jobs/90305?icims=1#/jobs/90306"),
    ("/jobs", "/jobs?icims=1"),
    ("/jobs/", "/jobs/?icims=1"),
    ("/jobs/abc", "/jobs/abc?icims=1"),
    ("/search?q=90305", "/search?q=90305&icims=1"),
])
def test_on_a_career_site_only_one_clear_posting_address_takes_the_flag(first, second):
    assert _apart("https://careers.amd.com" + first, "https://careers.amd.com" + second, "AMD")


@pytest.mark.parametrize("url", [
    "http://careers.amd.com/jobs/90305", "https://careers.amd.com:8443/jobs/90305",
    "https://someone@careers.amd.com/jobs/90305",
])
def test_only_the_plain_https_address_of_the_site_takes_the_flag(url):
    assert _apart(url, url + "?icims=1", "AMD")


def test_two_employers_using_one_posting_number_stay_two():
    rows = [_listed("AMD", "https://careers.amd.com/jobs/90305?icims=1", "Software Intern", "Austin, TX"),
            {**_listed("Garmin", "https://careers.garmin.com/jobs/90305", "Software Intern", "Austin, TX"),
             "_row_number": 3}]

    assert len(dedupe(rows)[0]) == 2


def test_only_googles_own_numbers_are_read_as_google_numbers():
    assert dedupe_module._comparable_requisition("google|google|google:5") == "google_careers|5"
    assert dedupe_module._comparable_requisition("google_careers|google|5") == "google_careers|5"
    assert dedupe_module._comparable_requisition("workday|acme|google:5") == "workday|acme|google:5"
