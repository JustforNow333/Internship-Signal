"""Explicit request and response schemas for hosted endpoints."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from internship_signal.domain.roles import taxonomy

from .career_level import DEFAULT_CAREER_LEVELS, SELECTABLE_CAREER_LEVELS
from .models import CLASS_STANDINGS, EDUCATION_LEVELS, EDUCATION_NOT_SPECIFIED
from .security import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH, normalized_email

# The legacy categories, and the tracks beyond them; both from the taxonomy.
ROLE_IDS = taxonomy().legacy_ids
ROLE_TRACK_IDS = taxonomy().track_ids
ALERT_FREQUENCIES = {"as_detected", "three_hour", "daily", "paused"}
EDUCATION_UNDERGRADUATE = "undergraduate"

TrimmedEmail = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=3, max_length=320)
]
Password = Annotated[
    str,
    StringConstraints(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH),
]
Token = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=32, max_length=512)
]


class AuthCredentials(BaseModel):
    email: TrimmedEmail
    password: Password

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        return normalized_email(value)[0]


class EmailRequest(BaseModel):
    email: TrimmedEmail

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        return normalized_email(value)[0]


class TokenRequest(BaseModel):
    token: Token


class ResetPasswordRequest(TokenRequest):
    password: Password


class AccountDeletionRequest(BaseModel):
    """Re-authentication for permanent account deletion.

    The account is always the authenticated session's; no identifier is read
    from the request body.
    """

    model_config = ConfigDict(extra="forbid")

    password: Password


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    email_verified: bool
    created_at: datetime
    last_successful_scan_at: datetime | None = None
    # Whether the page should report usage (HOSTED_ANALYTICS); set by /api/me.
    activity_tracking: bool = False


class AuthResponse(BaseModel):
    user: UserResponse
    verification_email_sent: bool | None = None


class AcceptedResponse(BaseModel):
    accepted: bool = True


class TrackResponse(BaseModel):
    id: str
    label: str
    description: str
    # Stored in ``role_ids`` when true, in ``role_tracks`` otherwise.
    legacy: bool


class RoleFamilyResponse(BaseModel):
    id: str
    label: str
    tracks: list[TrackResponse]


class TaxonomyResponse(BaseModel):
    # False: only the legacy categories are offered and ``role_tracks`` is off.
    expanded: bool
    # False: a match only a new track made is shown in the app, never emailed.
    track_emails: bool = False
    families: list[RoleFamilyResponse]
    # How old an opening the employer still lists may be and still be shown; null: 90 days only.
    listed_window_days: int | None = None


class CompanyResponse(BaseModel):
    id: str
    name: str
    aliases: list[str]
    coverage: Literal[
        "direct", "direct_practical_partial", "backstop", "delayed", "partial"
    ]
    selectable: bool
    industry: str = ""
    industry_label: str = ""
    # Role families among this employer's open early-career postings.
    hiring_families: list[str] = Field(default_factory=list)


class PreferencesBase(BaseModel):
    # The router requires at least one role across both lists.
    role_ids: list[str]
    # Defaulted so older clients keep working; omitted on PUT keeps the value.
    role_tracks: list[str] = Field(default_factory=list)
    # Defaulted rather than required so a client that predates career stages
    # keeps its internship-only behavior.
    career_levels: list[str] = Field(
        default_factory=lambda: list(DEFAULT_CAREER_LEVELS)
    )
    preferred_locations: list[str]
    include_remote: bool
    internship_season: str
    alert_frequency: str
    globally_paused: bool
    # Defaulted rather than required so a client that predates this field keeps
    # working; the product default is on.
    include_recent_openings: bool = True
    # Stage 3 education profile. Defaulted so older clients and rows keep the
    # permissive ``not_specified`` behavior; on PUT the router distinguishes an
    # omitted field (keep the stored value) from an explicit one through
    # ``model_fields_set``. Education is never inferred from other fields.
    education_level: str = EDUCATION_NOT_SPECIFIED
    class_standing: str = EDUCATION_NOT_SPECIFIED

    @field_validator("role_ids")
    @classmethod
    def valid_roles(cls, values: list[str]) -> list[str]:
        if len(values) > len(ROLE_IDS):
            raise ValueError(f"Select at most {len(ROLE_IDS)} role categories.")
        if len(values) != len(set(values)):
            raise ValueError("role_ids must not contain duplicates.")
        unsupported = sorted(set(values) - ROLE_IDS)
        if unsupported:
            raise ValueError("Unsupported role ID.")
        return values

    @field_validator("role_tracks")
    @classmethod
    def valid_role_tracks(cls, values: list[str]) -> list[str]:
        if len(values) > len(ROLE_TRACK_IDS):
            raise ValueError(f"Select at most {len(ROLE_TRACK_IDS)} role tracks.")
        if len(values) != len(set(values)):
            raise ValueError("role_tracks must not contain duplicates.")
        if set(values) - ROLE_TRACK_IDS:
            raise ValueError("Unsupported role track.")
        return values

    @field_validator("career_levels")
    @classmethod
    def valid_career_levels(cls, values: list[str]) -> list[str]:
        if not 1 <= len(values) <= len(SELECTABLE_CAREER_LEVELS):
            raise ValueError(
                f"Select between 1 and {len(SELECTABLE_CAREER_LEVELS)} career stages."
            )
        if len(values) != len(set(values)):
            raise ValueError("career_levels must not contain duplicates.")
        if set(values) - set(SELECTABLE_CAREER_LEVELS):
            raise ValueError("Unsupported career stage.")
        return values

    @field_validator("preferred_locations")
    @classmethod
    def valid_locations(cls, values: list[str]) -> list[str]:
        if len(values) > 20:
            raise ValueError("At most 20 preferred locations are allowed.")
        cleaned = [value.strip() for value in values]
        if any(not value or len(value) > 120 for value in cleaned):
            raise ValueError("Locations must contain between 1 and 120 characters.")
        if len({value.casefold() for value in cleaned}) != len(cleaned):
            raise ValueError("preferred_locations must not contain duplicates.")
        return cleaned

    @field_validator("internship_season")
    @classmethod
    def valid_season(cls, value: str) -> str:
        cleaned = value.strip()
        if not 1 <= len(cleaned) <= 80:
            raise ValueError(
                "internship_season must contain between 1 and 80 characters."
            )
        return cleaned

    @field_validator("alert_frequency")
    @classmethod
    def valid_frequency(cls, value: str) -> str:
        if value not in ALERT_FREQUENCIES:
            raise ValueError("Unsupported alert frequency.")
        return value

    # ``mode="before"`` so null, numbers, booleans and containers are rejected
    # outright instead of being coerced.
    @field_validator("education_level", mode="before")
    @classmethod
    def valid_education_level(cls, value: object) -> str:
        if not isinstance(value, str) or value not in EDUCATION_LEVELS:
            raise ValueError("Unsupported education level.")
        return value

    @field_validator("class_standing", mode="before")
    @classmethod
    def valid_class_standing(cls, value: object) -> str:
        if not isinstance(value, str) or value not in CLASS_STANDINGS:
            raise ValueError("Unsupported class standing.")
        return value


def education_standing_conflict(level: str, standing: str) -> bool:
    """Class standing is only meaningful for undergraduates."""

    return level != EDUCATION_UNDERGRADUATE and standing != EDUCATION_NOT_SPECIFIED


class PreferencesUpdate(PreferencesBase):
    @model_validator(mode="after")
    def consistent_education(self) -> PreferencesUpdate:
        # Only checkable when both fields are explicit; a standing-only update
        # is validated by the router against the stored level before any write.
        explicit = {"education_level", "class_standing"} <= self.model_fields_set
        if explicit and education_standing_conflict(
            self.education_level, self.class_standing
        ):
            raise ValueError(
                "class_standing requires education_level undergraduate."
            )
        return self


class PreferencesResponse(PreferencesBase):
    # Names for the stored tracks, also while the taxonomy no longer offers them.
    role_track_labels: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class CompanyWatchInput(BaseModel):
    company_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
    ]
    paused: bool = False


class WatchlistUpdate(BaseModel):
    companies: list[CompanyWatchInput] = Field(max_length=200)

    @field_validator("companies")
    @classmethod
    def unique_companies(
        cls, values: list[CompanyWatchInput]
    ) -> list[CompanyWatchInput]:
        ids = [value.company_id for value in values]
        if len(ids) != len(set(ids)):
            raise ValueError("companies must not contain duplicate company IDs.")
        return values


class CompanyWatchResponse(BaseModel):
    company_id: str
    paused: bool
    created_at: datetime
    updated_at: datetime


class CompanyRequestInput(BaseModel):
    company_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ]
    career_url: AnyHttpUrl | None = None

    @field_validator("career_url")
    @classmethod
    def safe_career_url(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if value is None:
            return None
        parsed = urlsplit(str(value))
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("career_url must not contain credentials.")
        if len(str(value)) > 2048:
            raise ValueError("career_url is too long.")
        return value


class CompanyRequestResponse(BaseModel):
    id: uuid.UUID
    company_name: str
    career_url: str | None
    status: Literal["received"]
    created_at: datetime


MATCH_VIEWS = ("active", "saved", "dismissed", "historical", "applied", "all")
class ElsewhereResponse(BaseModel):
    """Recent openings for a role at companies the user does not watch."""

    postings: int
    companies: list[str]


class MatchExplanationResponse(BaseModel):
    """Why a watched company or chosen role has no match."""

    scope: Literal["company", "role"]
    watched: bool | None = None
    paused: bool | None = None
    recent_openings_enabled: bool
    listed_window_days: int | None = None
    open_postings: int
    matched: int
    dismissed: int
    # Open postings counted by the first rule that keeps each out.
    blocked: dict[str, int]
    elsewhere: ElsewhereResponse | None = None


MATCH_PAGE_LIMIT = 50
MATCH_PAGE_MAX_LIMIT = 100
MATCH_MAX_OFFSET = 10_000


class MatchReason(BaseModel):
    code: str
    value: str | None = None


class ListingFreshnessResponse(BaseModel):
    """Display-only evidence of how recently an open listing was observed."""

    state: Literal["recent", "stale", "unknown"]
    seen_at: datetime | None = None
    seen_via: Literal["employer", "job_list"] | None = None
    employer_check_degraded: bool = False


class MatchResponse(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    company_id: str
    company: str
    title: str
    location: str
    remote: bool
    remote_status: str
    role_id: str
    # The label of the role that matched; the client need not know the ID.
    role_label: str = ""
    role_tracks: list[str] = Field(default_factory=list)
    role_track_labels: list[str] = Field(default_factory=list)
    career_level: str
    application_url: str | None
    posting_date: date | None
    deadline: date | None
    is_open: bool
    match_reasons: list[MatchReason]
    matched_at: datetime
    last_matched_at: datetime
    no_longer_matches_at: datetime | None
    saved_at: datetime | None
    dismissed_at: datetime | None
    applied_at: datetime | None
    # Additive; null for a closed listing.
    listing_freshness: ListingFreshnessResponse | None = None
    # Additive: the listing's own source has since returned a complete list
    # without it. It stays open in storage; only an explicit report closes it.
    no_longer_listed: bool = False


class CompanySuggestion(BaseModel):
    company_id: str
    company: str
    industry_label: str = ""
    # Openings the user's choices match that the source still lists.
    open_now: int
    new_last_30_days: int
    collection_delayed: bool


class EarlierHiring(BaseModel):
    """An employer that listed such openings recently, none confirmed now."""

    company_id: str
    company: str
    postings_last_90_days: int
    collection_delayed: bool


class RoleSuggestionGroup(BaseModel):
    role_id: str
    role_label: str
    companies: list[CompanySuggestion]
    earlier: list[EarlierHiring]


class CompanyRecommendationsResponse(BaseModel):
    groups: list[RoleSuggestionGroup]


class MatchListResponse(BaseModel):
    items: list[MatchResponse]
    limit: int
    offset: int
    total: int
    has_more: bool


class MatchUpdate(BaseModel):
    """Only user-owned save/dismiss/applied state may be changed by a client."""

    model_config = ConfigDict(extra="forbid")

    # StrictBool keeps "yes"/1 from being coerced into a save, dismiss or apply.
    saved: StrictBool | None = None
    dismissed: StrictBool | None = None
    applied: StrictBool | None = None
    # Only with applied=true (Undo restores the original date). The router
    # rejects values later than server now, which this model cannot know.
    applied_at: datetime | None = None

    @field_validator("applied_at", mode="before")
    @classmethod
    def applied_at_is_aware_iso_text(cls, value: object) -> datetime:
        # Pydantic's lax datetime parsing accepts epoch numbers and naive or
        # date-only text; require an explicit, timezone-aware ISO datetime.
        if not isinstance(value, str):
            raise ValueError("applied_at must be an ISO 8601 datetime string.")
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError("applied_at must be an ISO 8601 datetime.") from None
        if parsed.utcoffset() is None:
            raise ValueError("applied_at must include a UTC offset.")
        try:
            return parsed.astimezone(UTC)
        except OverflowError:
            raise ValueError("applied_at is out of range.") from None

    @model_validator(mode="after")
    def at_least_one_change(self) -> MatchUpdate:
        if self.saved is None and self.dismissed is None and self.applied is None:
            raise ValueError("Provide saved, dismissed or applied.")
        if "applied_at" in self.model_fields_set and self.applied is not True:
            raise ValueError("applied_at is only accepted with applied=true.")
        return self
