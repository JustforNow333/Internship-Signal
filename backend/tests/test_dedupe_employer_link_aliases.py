"""One employer posting under two addresses must stay one posting.

A public list links IBM and Siemens postings differently from the employers' own career sites. Stored again under the
second address, a posting would be alerted a second time. The second address counts only for a link that names one
posting; any other link compares as before, so two openings never become one.
"""

import pytest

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
