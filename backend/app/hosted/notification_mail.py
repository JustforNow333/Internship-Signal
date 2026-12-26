"""Typed hosted notification transports and privacy-safe digest rendering.

Job-alert delivery uses the same provider precedence as hosted account mail -
Resend HTTPS first, then SMTP - because Railway Free/Trial/Hobby block outbound
SMTP. Neither transport lets an API key, a recipient address, a message body, or
a provider response body reach a log or a persisted error string: callers only
ever see a bounded, provider-neutral error code.
"""

from __future__ import annotations

import html
import smtplib
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from typing import Literal, Protocol

import httpx

from .match_service import RECENT_OPENING_WINDOW_DAYS
from .matching import bounded_reasons
from .settings import HostedSettings

RESEND_ENDPOINT = "https://api.resend.com/emails"
# Resend answers 429 both to a burst and to a used-up sending quota; only the
# error type tells them apart, and a quota does not come back within minutes.
RESEND_QUOTA_ERRORS = {
    "daily_quota_exceeded": "resend_daily_quota_exceeded",
    "monthly_quota_exceeded": "resend_monthly_quota_exceeded",
}

DeliveryOutcome = Literal[
    "sent", "retryable_failure", "permanent_failure", "uncertain"
]


@dataclass(frozen=True)
class DeliveryResult:
    outcome: DeliveryOutcome
    error_code: str | None = None


@dataclass(frozen=True)
class NotificationEmail:
    recipient: str
    subject: str
    text: str
    html: str
    message_id: str


class NotificationTransport(Protocol):
    def send(self, message: NotificationEmail) -> DeliveryResult: ...


@dataclass(frozen=True)
class DigestJob:
    company_name: str
    title: str
    location: str
    remote_status: str
    posting_date: date | None
    deadline: date | None
    application_url: str | None
    match_reasons: object
    # Presentation only; None or an unlabeled value simply omits the line.
    career_level: str | None = None


# Matches the hosted frontend's career-stage labels. mid_level and unknown are
# never persisted into user-facing jobs, so they have no label.
CAREER_LEVEL_LABELS = {
    "internship": "Internship",
    "new_grad_junior": "New grad / junior",
    "senior_plus": "Senior+",
}
REASON_LABELS = {
    "company_watched": "Company is on your watchlist",
    "role_selected": "Role matches your selected categories",
    "career_level_selected": "Career stage matches your selection",
    "location_any": "Location matches your open location preference",
    "location_preferred": "Location matches your preferred locations",
    "location_united_states": "Location is compatible with your U.S. preference",
    "remote_included": "Remote work is included in your preferences",
    "season_any": "Any internship season is included",
    "season_match": "Internship season matches your preference",
    "season_unspecified": "No conflicting internship season was listed",
}
DISPLAY_LIMIT = 25


class SMTPNotificationTransport:
    """Hosted SMTP transport with conservative, phase-aware outcomes."""

    def __init__(self, settings: HostedSettings) -> None:
        self.settings = settings

    def send(self, message: NotificationEmail) -> DeliveryResult:
        if not self.settings.smtp_configured:
            return DeliveryResult("permanent_failure", "smtp_not_configured")

        accepted: list[bool] = []
        result = self._exchange(message, accepted)
        # Once the server has accepted the message, how the connection was
        # closed afterwards does not change that: a retry would send it twice.
        return DeliveryResult("sent") if accepted else result

    def _exchange(
        self, message: NotificationEmail, accepted: list[bool]
    ) -> DeliveryResult:
        email = EmailMessage()
        email["From"] = self.settings.smtp_from_email
        email["To"] = message.recipient
        email["Subject"] = message.subject
        email["Message-ID"] = message.message_id
        email.set_content(message.text)
        email.add_alternative(message.html, subtype="html")
        submission_started = False
        try:
            with smtplib.SMTP(
                self.settings.smtp_host,
                self.settings.smtp_port,
                timeout=self.settings.smtp_timeout_seconds,
            ) as smtp:
                if self.settings.smtp_starttls:
                    smtp.starttls()
                if self.settings.smtp_username:
                    smtp.login(
                        self.settings.smtp_username,
                        self.settings.smtp_password,
                    )
                submission_started = True
                rejected = smtp.send_message(email)
                if rejected:
                    return DeliveryResult("permanent_failure", "recipient_rejected")
                accepted.append(True)
            return DeliveryResult("sent")
        except smtplib.SMTPAuthenticationError:
            return DeliveryResult("permanent_failure", "smtp_authentication_failed")
        except smtplib.SMTPSenderRefused:
            return DeliveryResult("permanent_failure", "sender_rejected")
        except smtplib.SMTPRecipientsRefused:
            return DeliveryResult("permanent_failure", "recipient_rejected")
        except smtplib.SMTPConnectError:
            return DeliveryResult(
                "retryable_failure", "connection_failed_before_submission"
            )
        except smtplib.SMTPDataError as exc:
            if 400 <= exc.smtp_code < 500:
                return DeliveryResult("retryable_failure", "smtp_data_4xx")
            if 500 <= exc.smtp_code < 600:
                return DeliveryResult("permanent_failure", "smtp_data_5xx")
            return DeliveryResult("uncertain", "smtp_data_unknown")
        except smtplib.SMTPResponseException as exc:
            if 400 <= exc.smtp_code < 500:
                return DeliveryResult("retryable_failure", "smtp_4xx")
            if 500 <= exc.smtp_code < 600:
                return DeliveryResult("permanent_failure", "smtp_5xx")
            return DeliveryResult(
                "uncertain" if submission_started else "retryable_failure",
                "smtp_response_unknown",
            )
        except (smtplib.SMTPServerDisconnected, TimeoutError, OSError):
            return DeliveryResult(
                "uncertain" if submission_started else "retryable_failure",
                "connection_lost_after_submission"
                if submission_started
                else "connection_failed_before_submission",
            )
        except smtplib.SMTPException:
            return DeliveryResult(
                "uncertain" if submission_started else "retryable_failure",
                "smtp_unexpected_after_submission"
                if submission_started
                else "smtp_setup_failed",
            )
        except Exception:  # noqa: BLE001 - transport boundary must classify safely
            return DeliveryResult(
                "uncertain" if submission_started else "retryable_failure",
                "unexpected_after_submission"
                if submission_started
                else "unexpected_before_submission",
            )


class ResendNotificationTransport:
    """Hosted job-alert delivery over the Resend HTTPS API.

    Outcomes are classified conservatively and by phase, exactly like the SMTP
    transport, so the worker's retry and uncertainty guarantees are unchanged.
    A failure never returns "sent", and an ambiguous failure never returns a
    retryable outcome that could duplicate a message.
    """

    def __init__(
        self,
        settings: HostedSettings,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._transport = transport

    def send(self, message: NotificationEmail) -> DeliveryResult:
        if not self.settings.resend_configured:
            return DeliveryResult("permanent_failure", "mail_not_configured")

        payload = {
            "from": self.settings.resend_from_email,
            "to": [message.recipient],
            "subject": message.subject,
            "text": message.text,
            "html": message.html,
            # Resend forwards custom headers, so the batch's deterministic
            # Message-ID survives every attempt just as it does over SMTP.
            "headers": {"Message-ID": message.message_id},
        }
        submission_started = False
        try:
            with httpx.Client(
                timeout=self.settings.smtp_timeout_seconds,
                transport=self._transport,
            ) as client:
                submission_started = True
                response = client.post(
                    RESEND_ENDPOINT,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {self.settings.resend_api_key}",
                        "Content-Type": "application/json",
                        # A response lost after acceptance is retried. Resend
                        # answers a repeated key from the first request for 24
                        # hours instead of sending again.
                        "Idempotency-Key": message.message_id.strip("<>")[:256],
                    },
                )
        except (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.PoolTimeout,
            httpx.ProxyError,
        ):
            # Definitively before the request reached the provider.
            return DeliveryResult(
                "retryable_failure", "resend_connection_failed_before_submission"
            )
        except Exception:  # noqa: BLE001 - transport boundary must classify safely
            # Anything else may have been written to the wire already. Only the
            # exception type is ever considered; httpx messages can quote the
            # request, and would therefore quote the Authorization header.
            return DeliveryResult(
                "uncertain" if submission_started else "retryable_failure",
                "resend_uncertain_after_submission"
                if submission_started
                else "resend_connection_failed_before_submission",
            )
        if response.status_code == 429:
            quota_code = _resend_quota_code(response)
            if quota_code is not None:
                return DeliveryResult("retryable_failure", quota_code)
        if response.status_code == 409:
            conflict = _resend_error_name(response)
            if conflict == "concurrent_idempotent_requests":
                return DeliveryResult(
                    "retryable_failure", "resend_idempotency_in_progress"
                )
            if conflict == "invalid_idempotent_request":
                # The key was used for a different body: an earlier request
                # may well have been delivered, so nothing more is sent.
                return DeliveryResult("uncertain", "resend_idempotency_conflict")
        return _resend_outcome(response.status_code)


class UnavailableNotificationTransport:
    """The explicit no-provider transport.

    Reporting a bounded permanent failure keeps an unconfigured deployment
    visible in batch state instead of pretending a message was delivered.
    """

    def send(self, message: NotificationEmail) -> DeliveryResult:
        return DeliveryResult("permanent_failure", "mail_not_configured")


def configured_notification_transport(
    settings: HostedSettings,
) -> NotificationTransport:
    """Explicit precedence: Resend HTTPS, then SMTP, then no delivery.

    This mirrors ``mailer.configured_mailer`` and reads the same
    ``HOSTED_RESEND_*`` settings, so account mail and job-alert mail cannot
    drift onto different providers. A half-configured Resend pair is already
    rejected when settings are loaded.
    """

    if settings.resend_configured:
        return ResendNotificationTransport(settings)
    if settings.smtp_configured:
        return SMTPNotificationTransport(settings)
    return UnavailableNotificationTransport()


def _resend_quota_code(response: httpx.Response) -> str | None:
    """The quota a 429 names, or ``None``."""

    return RESEND_QUOTA_ERRORS.get(_resend_error_name(response, RESEND_QUOTA_ERRORS))


def _resend_error_name(
    response: httpx.Response, known: Collection[str] | None = None
) -> str:
    """The provider's name for an error, or ``""``. Nothing else is kept."""

    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    for key in ("name", "type"):
        value = body.get(key)
        if isinstance(value, str) and (known is None or value in known):
            return value
    return ""


def _resend_outcome(status_code: int) -> DeliveryResult:
    if 200 <= status_code < 300:
        return DeliveryResult("sent")
    if status_code in {401, 403}:
        return DeliveryResult("permanent_failure", "resend_authentication_failed")
    if status_code == 408:
        return DeliveryResult("retryable_failure", "resend_request_timeout")
    if status_code == 429:
        return DeliveryResult("retryable_failure", "resend_rate_limited")
    if 500 <= status_code < 600:
        return DeliveryResult("retryable_failure", "resend_server_error")
    if 400 <= status_code < 500:
        return DeliveryResult("permanent_failure", "resend_request_rejected")
    return DeliveryResult("uncertain", "resend_response_unknown")


def build_digest_email(
    *,
    recipient: str,
    frequency: str,
    jobs: list[DigestJob],
    message_id: str,
    public_frontend_url: str,
    kind: str = "import",
) -> NotificationEmail:
    count = len(jobs)
    intro: str | None = None
    if kind == "catch_up":
        subject = f"Your recent job matches ({count})"
        intro = (
            f"{count} open role{'s' if count != 1 else ''} from the last "
            f"{RECENT_OPENING_WINDOW_DAYS} days match{'es' if count == 1 else ''} "
            "the companies you just started watching. Some were posted before "
            "you started watching; from now on, alerts cover only newly "
            "detected openings."
        )
    elif frequency == "as_detected":
        subject = f"New job matches ({count})"
    else:
        subject = f"Your FindSooner digest ({count})"
    dashboard_url = f"{public_frontend_url.rstrip('/')}/app/matches"
    settings_url = f"{public_frontend_url.rstrip('/')}/app/settings"
    displayed = jobs[:DISPLAY_LIMIT]
    remaining = max(0, count - len(displayed))

    text_parts = [subject, ""]
    html_parts = [
        "<!doctype html><html><body>",
        f"<h1>{html.escape(subject)}</h1>",
    ]
    if intro:
        text_parts.extend([intro, ""])
        html_parts.append(f"<p>{html.escape(intro)}</p>")
    for job in displayed:
        reasons = _reason_labels(job.match_reasons)
        text_parts.extend(_plain_job(job, reasons))
        html_parts.extend(_html_job(job, reasons))
    if remaining:
        notice = (
            f"{remaining} additional match{'es' if remaining != 1 else ''} "
            "is available on your dashboard."
        )
        text_parts.extend([notice, ""])
        html_parts.append(f"<p>{html.escape(notice)}</p>")
    text_parts.extend(
        [f"View all matches: {dashboard_url}", f"Notification settings: {settings_url}"]
    )
    html_parts.extend(
        [
            f'<p><a href="{html.escape(dashboard_url, quote=True)}">View all matches</a></p>',
            f'<p><a href="{html.escape(settings_url, quote=True)}">Notification settings</a></p>',
            "</body></html>",
        ]
    )
    return NotificationEmail(
        recipient=recipient,
        subject=subject,
        text="\n".join(text_parts),
        html="".join(html_parts),
        message_id=message_id,
    )


def _reason_labels(value: object) -> list[str]:
    return [
        REASON_LABELS[reason["code"]]
        for reason in bounded_reasons(value)
        if reason["code"] in REASON_LABELS
    ]


def _plain_job(job: DigestJob, reasons: list[str]) -> list[str]:
    lines = [f"{job.company_name} — {job.title}"]
    stage = CAREER_LEVEL_LABELS.get(job.career_level or "")
    if stage:
        lines.append(f"Career stage: {stage}")
    lines.append(f"Location: {job.location or 'Not specified'}")
    lines.append(f"Remote status: {job.remote_status or 'Not specified'}")
    if job.posting_date:
        lines.append(f"Posted: {job.posting_date.isoformat()}")
    if job.deadline:
        lines.append(f"Deadline: {job.deadline.isoformat()}")
    if reasons:
        lines.append("Why it matched: " + "; ".join(reasons))
    if job.application_url:
        lines.append(f"Apply: {job.application_url}")
    lines.append("")
    return lines


def _html_job(job: DigestJob, reasons: list[str]) -> list[str]:
    parts = [
        "<section>",
        f"<h2>{html.escape(job.company_name)} — {html.escape(job.title)}</h2>",
        "<p>",
    ]
    stage = CAREER_LEVEL_LABELS.get(job.career_level or "")
    if stage:
        parts.append(f"<strong>Career stage:</strong> {html.escape(stage)}<br>")
    parts.extend(
        [
            f"<strong>Location:</strong> {html.escape(job.location or 'Not specified')}<br>",
            f"<strong>Remote status:</strong> {html.escape(job.remote_status or 'Not specified')}",
        ]
    )
    if job.posting_date:
        parts.append(f"<br><strong>Posted:</strong> {job.posting_date.isoformat()}")
    if job.deadline:
        parts.append(f"<br><strong>Deadline:</strong> {job.deadline.isoformat()}")
    parts.append("</p>")
    if reasons:
        parts.append(
            f"<p><strong>Why it matched:</strong> {html.escape('; '.join(reasons))}</p>"
        )
    if job.application_url:
        parts.append(
            f'<p><a href="{html.escape(job.application_url, quote=True)}">Apply</a></p>'
        )
    parts.append("</section>")
    return parts
