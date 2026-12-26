"""Atlassian's atomic first-party careers inventory.

The official all-jobs Careers component GETs /endpoint/careers/listings once;
all search, filters and result counts are computed locally from that array.
There is no offset, cursor, or server-side result limit in this contract. The
complete array is the inventory bound; [] is an empty board only when an
immediate second request also returns []. The sampled native
iCIMS listing portal redirects to this frontend. Fail on malformed or
conflicting records. A posting whose URL is not on a known portal is never
published: a few are skipped and the list reported incomplete, more than a tenth
fails the inventory. No detail requests or updatedDate-as-posted-date mapping.
"""
from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

from watcher.config.models import CompanyCfg
from watcher.sources.contracts import SourceSchemaError
from watcher.sources.diagnostics import DirectDiagnosticsMixin
from watcher.sources.rows import make_row
from watcher.sources.sanitize import html_to_text
from watcher.sources.transport import get_json_response

LOGGER = logging.getLogger(__name__)
MAX_POSTINGS = 10_000
MAX_UNPUBLISHABLE_SHARE = 0.1
# Official Atlassian iCIMS portals, as published by the first-party all-jobs
# endpoint itself. One unlisted portal fails the whole atomic inventory, so a
# portal Atlassian starts serving must be added here or every posting is lost.
PORTALS = frozenset({
    'globalcareers-atlassian.icims.com',
    'campus-globalcareers-atlassian.icims.com',
    'campus-americas.icims.com',
    'careers-americas.icims.com',
    'careers-apac-atlassian.icims.com',
    'careers-australia-atlassian.icims.com',
    'globalmobility-careers-atlassian.icims.com',
})


class _UnpublishableURL(SourceSchemaError):
    """A sound posting whose URL is not one this adapter will publish."""

    def __init__(self, host: str) -> None:
        super().__init__('atlassian invalid posting URL')
        self.host = host


class AtlassianSource(DirectDiagnosticsMixin):
    name = 'atlassian'

    def __init__(self, *, request_json=None):
        self._request_json = request_json
        self.request_count = 0
        self._begin_direct_diagnostics()

    @staticmethod
    def endpoint():
        return 'https://www.atlassian.com/endpoint/careers/listings'

    def fetch(self, company: CompanyCfg) -> list[dict]:
        self._begin_direct_diagnostics()
        self.request_count = 0
        # One request, plus one confirmation only for []. Transport/schema
        # failures propagate; no partial inventory is published and no retry
        # can mix two inventories.
        records = self._inventory()
        if not records and self._inventory():
            # The board once answered [] while holding hundreds of postings.
            # An empty board is complete only when one immediate second
            # request is also empty; a contradiction publishes nothing.
            raise SourceSchemaError('atlassian empty inventory was not confirmed')
        rows, ids, urls = [], {}, set()
        duplicates = 0
        skipped: list[str] = []
        for record in records:
            try:
                row = _posting(record, company)
            except _UnpublishableURL as exc:
                skipped.append(exc.host)
                continue
            identity = row['extra']['source_requisition_id']
            if identity in ids:
                if ids[identity] != record:
                    raise SourceSchemaError('atlassian conflicting posting identity')
                duplicates += 1
                continue
            if row['source_url'] in urls:
                raise SourceSchemaError('atlassian conflicting posting URL')
            ids[identity] = record
            urls.add(row['source_url'])
            rows.append(row)
        if skipped:
            if len(skipped) > MAX_UNPUBLISHABLE_SHARE * len(records):
                raise SourceSchemaError('atlassian invalid posting URL')
            # Name the hosts: an unrecognised one is usually a new portal.
            LOGGER.warning(
                'Skipped %d atlassian record(s) with an unrecognised posting URL (%s); '
                '%d valid record(s) retained.',
                len(skipped), ', '.join(sorted(set(skipped))[:3]), len(rows),
            )
            self._record_parse_diagnostics(0, len(skipped), ('unrecognised_posting_url',))
        self._finish_direct_diagnostics(
            rows, duplicate_row_count=duplicates, incomplete=bool(skipped)
        )
        return rows

    def _inventory(self):
        request = self._request_json or get_json_response
        self.request_count += 1
        response = request(self.endpoint(), self.name)
        records = getattr(response, 'payload', response)
        if not isinstance(records, list) or len(records) > MAX_POSTINGS:
            raise SourceSchemaError('atlassian invalid inventory array')
        return records


def _posting(record, company):
    if not isinstance(record, dict):
        raise SourceSchemaError('atlassian invalid posting')
    posting_id = record.get('id')
    portal_id = record.get('portalId')
    post = record.get('portalJobPost')
    if (type(posting_id) is not int or posting_id <= 0
            or type(portal_id) is not int or portal_id <= 0
            or not isinstance(post, dict)
            or type(post.get('id')) is not int or post['id'] != posting_id
            or type(post.get('portalId')) is not int or post['portalId'] != portal_id):
        raise SourceSchemaError('atlassian conflicting posting or portal identity')
    title = record.get('title')
    locations = record.get('locations')
    if not isinstance(title, str) or not title.strip():
        raise SourceSchemaError('atlassian missing title')
    if not isinstance(locations, list) or any(
        not isinstance(x, str) or not x.strip() for x in locations
    ):
        raise SourceSchemaError('atlassian invalid locations')
    url = post.get('portalUrl')
    texts = []
    for field in ('overview', 'responsibilities', 'qualifications'):
        # The official board omits all three text fields on some live
        # postings; absent or null text is empty, any other non-string fails.
        value = record.get(field)
        if value is None:
            value = ''
        elif not isinstance(value, str):
            raise SourceSchemaError('atlassian invalid posting text')
        texts.append(html_to_text(value))
    # Checked last: only a posting that is otherwise sound may be skipped.
    host = 'missing'
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        valid = bool(parsed and parsed.scheme == 'https' and parsed.netloc in PORTALS
                     and not parsed.query and not parsed.fragment
                     and re.fullmatch(r'/jobs/' + str(posting_id) + r'/[^/]+/job', parsed.path))
        if parsed and parsed.netloc:
            host = parsed.netloc if re.fullmatch(r'[a-z0-9.-]{1,100}', parsed.netloc) else 'unsafe'
    except ValueError:
        valid = False
    if not valid:
        raise _UnpublishableURL(host)
    return make_row(
        company=company.name, title=title.strip(), location='; '.join(locations),
        description='\n\n'.join(t for t in texts[:2] if t),
        requirements=texts[2], source_url=url,
        source='direct', source_adapter='atlassian',
        extra={'source_requisition_id': f'atlassian:{posting_id}'},
    )
