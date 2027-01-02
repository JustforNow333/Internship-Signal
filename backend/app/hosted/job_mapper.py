"""Convert final watcher jobs into bounded hosted persistence values."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import NamedTuple
from urllib.parse import urlsplit

from backend.app.eligibility import analyze_student_eligibility
from backend.app.normalize import parse_date
from internship_signal.domain.eligibility import (
    CATEGORICAL_EXCLUSION_REASONS,
    GRADUATE_ONLY,
    PHD_ONLY,
)
from internship_signal.domain.jobs import CANONICAL_COLUMNS
from internship_signal.domain.roles import EXPANDED_ROLE_ID, classify_tracks, normalize_role_title, taxonomy
from watcher.company_matching import company_matching_key
from watcher.filters import is_open
from watcher.sources.registry import DIRECT_ATS

from .career_level import (
    INTERNSHIP,
    MID_LEVEL,
    NEW_GRAD_JUNIOR,
    PERSISTED_CAREER_LEVELS,
    UNKNOWN,
    classify_career_level,
    classify_expanded_career_level,
)
from .catalog import CompanyCatalog
from .degree_requirements import first_job_degree_verdict
from .settings import role_title_check_enabled

MAX_POSTING_TEXT_LENGTH = 500_000
MAX_SOURCE_METADATA_BYTES = 4_096
MAX_ELIGIBILITY_EVIDENCE_LENGTH = 300
_MAX_ELIGIBILITY_ID_LENGTH = 64
_ELIGIBILITY_TEXT_FIELDS = ("degree_level", "evidence_source", "evidence")
# The classifier reads a bare "MS" as a Master's degree, so "MS SQL Server" or
# "MS Office" can yield a false graduate_only verdict. Only these technology
# product words are rewritten, and only on a copy of the classifier input.
_TECHNOLOGY_MS_RE = re.compile(
    r"\bMS(?=[\s-]+(?:SQL|Server|Office|Excel|Azure|Teams|Dynamics|Windows|"
    r"Access|Exchange|SharePoint|Outlook|365)\b)",
    re.IGNORECASE,
)
_ELIGIBILITY_INPUT_FIELDS = ("title", "requirements", "description")

# Provenance only: every registered direct adapter is named. Which of them may
# prove that two listings are one is the notification guard's own list.
_DIRECT_ADAPTERS = DIRECT_ATS
_BACKSTOP_ADAPTERS = frozenset(
    {"github_listings", "github_markdown_table"}
)
_PUBLIC_ADAPTERS = _DIRECT_ADAPTERS | _BACKSTOP_ADAPTERS

# This is the single watcher-classification to hosted-role conversion table.
WATCHER_ROLE_TRACK_TO_HOSTED_ROLE = {
    "backend": "software_engineering",
    "full_stack": "software_engineering",
    "frontend": "software_engineering",
    "general_swe": "software_engineering",
    "platform_infra": "software_engineering",
    "devops": "software_engineering",
    "cloud": "software_engineering",
    "sdet_qa_automation": "software_engineering",
    "ml_ai": "machine_learning_ai",
    "data_science": "data_science",
    "data_engineering": "data_engineering",
    "quant_dev": "quantitative_development",
    "quant_research": "quantitative_trading_research",
    "technical_product": "product_management",
    "product": "product_management",
    "embedded_software": "hardware_embedded",
    "firmware": "hardware_embedded",
    "electrical_hardware": "hardware_embedded",
}
_OTHER_ENGINEERING_TRACKS = frozenset(
    {
        "customer_experience",
        "it_support",
        "solutions_engineering",
        "mechanical_manufacturing",
        "civil_structural",
        "quality_test",
        "factory_automation",
        "other_engineering",
    }
)
_WATCHER_ROLE_FALLBACKS = {
    "swe": "software_engineering",
    "ml_ai": "machine_learning_ai",
    "data_science": "data_science",
    "quant": "quantitative_development",
    "product": "product_management",
}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_MULTILINE_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PUBLIC_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_NO_DATE_RE = re.compile(r"rolling|open until filled|ongoing", re.IGNORECASE)
_RELATIVE_POSTING_DATE_RE = re.compile(
    r"(?:posted\s+)?(?:today|yesterday|\d+\+?\s+days?\s+ago)",
    re.IGNORECASE,
)
# Classified stages the hosted catalog does not store yet, each with its own
# bounded skip reason so shadow imports can be inspected before exposure.
CAREER_LEVEL_SKIP_REASONS = {
    MID_LEVEL: "career_level_mid_level",
    UNKNOWN: "career_level_unknown",
}
FINAL_JOBS_STRUCTURE_REASONS = frozenset(
    {
        "final_jobs_not_sequence",
        "final_job_not_object",
        "duplicate_watcher_job_id",
    }
)


class FinalJobsStructureError(ValueError):
    """The analyzed collection is not a valid final-job sequence."""

    def __init__(self, reason: str) -> None:
        safe_reason = (
            reason
            if reason in FINAL_JOBS_STRUCTURE_REASONS
            else "invalid_structure"
        )
        super().__init__(safe_reason)
        self.reason = safe_reason


class _SkipJob(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class MappedJob:
    watcher_job_id: str
    company_id: str
    company_name: str
    title: str
    location: str
    remote_status: str
    role_id: str
    career_level: str
    description: str
    requirements: str
    application_url: str | None
    posting_date: date | None
    deadline: date | None
    is_open: bool
    source_metadata: dict[str, object]
    # True only when the source itself marked the posting inactive. A job can
    # also be closed by an expired deadline, which is inference, not a report.
    explicitly_closed: bool = False
    # Bounded classifier verdict; None means unknown and is always permissive.
    student_eligibility: dict[str, str | None] | None = None
    # Tracks beyond the legacy categories. None while the taxonomy is off: the
    # stored value is then left alone.
    role_tracks: tuple[str, ...] | None = None
    # Stored, or given this stage, only because of the wider stage wording. Not a
    # stored value: it decides whether storing the row may be announced.
    newly_recognized: bool = False
    # Listed under a job-list label claimed only recently. Not a stored value:
    # a row already over a week old when first stored is backlog, not news.
    listed_backlog: bool = False
    # When that job list says it added the posting, if it says.
    listed_on: date | None = None
    # The source's own "Posted 3 Days Ago": no date, but it does say how old.
    posted_days_ago: int | None = None

    def business_values(self) -> dict[str, object]:
        values: dict[str, object] = {
            "company_id": self.company_id,
            "company_name": self.company_name,
            "title": self.title,
            "location": self.location,
            "remote_status": self.remote_status,
            "role_id": self.role_id,
            "career_level": self.career_level,
            "description": self.description,
            "requirements": self.requirements,
            "application_url": self.application_url,
            "posting_date": self.posting_date,
            "deadline": self.deadline,
            "is_open": self.is_open,
            "source_metadata": self.source_metadata,
            "student_eligibility": self.student_eligibility,
        }
        if self.role_tracks is not None:
            values["role_tracks"] = list(self.role_tracks)
        return values


@dataclass(frozen=True)
class ReportedClosure:
    """A source marked a posting inactive in a row the mapper does not store."""

    watcher_job_id: str
    company_id: str
    application_url: str
    title: str


@dataclass(frozen=True)
class MappedJobs:
    jobs: tuple[MappedJob, ...]
    jobs_received: int
    skipped_reasons: dict[str, int]
    closures: tuple[ReportedClosure, ...] = ()

    @property
    def jobs_skipped(self) -> int:
        return sum(self.skipped_reasons.values())


def map_final_jobs(
    final_jobs: Sequence[Mapping[str, object]],
    catalog: CompanyCatalog,
    *,
    expanded_roles: bool = False,
) -> MappedJobs:
    """Map analyzed rows; ``expanded_roles`` also applies the new role tracks."""

    if isinstance(final_jobs, (str, bytes)) or not isinstance(final_jobs, Sequence):
        raise FinalJobsStructureError("final_jobs_not_sequence")

    mapped: list[MappedJob] = []
    skipped: Counter[str] = Counter()
    watcher_ids: set[str] = set()
    closures: list[ReportedClosure] = []
    for value in final_jobs:
        if not isinstance(value, Mapping):
            raise FinalJobsStructureError("final_job_not_object")
        try:
            job = _map_final_job(value, catalog, expanded_roles=expanded_roles)
        except _SkipJob as exc:
            skipped[exc.reason] += 1
            closure = _reported_closure(value, catalog)
            if closure is not None:
                closures.append(closure)
            continue
        if job.watcher_job_id in watcher_ids:
            raise FinalJobsStructureError("duplicate_watcher_job_id")
        watcher_ids.add(job.watcher_job_id)
        mapped.append(job)
    return MappedJobs(
        jobs=tuple(mapped),
        jobs_received=len(final_jobs),
        skipped_reasons=dict(sorted(skipped.items())),
        closures=tuple(closures),
    )


def _reported_closure(
    job: Mapping[str, object], catalog: CompanyCatalog
) -> ReportedClosure | None:
    extra = job.get("extra")
    watcher_job_id, name = job.get("id"), job.get("company")
    title = job.get("title")
    if not isinstance(extra, Mapping) or extra.get("active") is not False:
        return None
    if not all(isinstance(value, str) for value in (watcher_job_id, name, title)):
        return None
    company = catalog.resolve(name)
    try:
        url = _application_url(job.get("source_url"))
    except _SkipJob:
        return None
    if company is None or url is None:
        return None
    return ReportedClosure(watcher_job_id, company.id, url, title.strip())


class _RowFields(NamedTuple):
    """What the mapper reads from a job before it reads any analysis output."""

    watcher_job_id: str
    company_id: str
    company_name: str
    title: str
    location: str
    remote_status: str
    description: str
    requirements: str
    application_url: str | None
    posting_date: date | None
    deadline: date | None
    career_level: str


def requires_analysis(
    job: Mapping[str, object],
    catalog: CompanyCatalog,
    *,
    expanded_roles: bool = False,
) -> bool:
    """Whether mapping ``job`` can depend on anything analysis would add.

    False only when the checks below, which read the collected row alone,
    already skip it; the mapper then skips the unanalyzed job for the same
    reason. Industry and role are decided after analysis, never here.
    """

    try:
        _row_fields(job, catalog, expanded_roles=expanded_roles)
    except _SkipJob:
        return False
    return True


def _row_fields(
    job: Mapping[str, object],
    catalog: CompanyCatalog,
    *,
    expanded_roles: bool,
) -> tuple[_RowFields, tuple[str, ...], str | None]:
    """The row's fields, its new tracks, and any synonym-only stage.

    The last item is the ordinary skip reason when only the expanded stage
    wording admitted the row: such a row may be stored for its new tracks,
    never as a legacy category.
    """

    watcher_job_id = _bounded_text(
        job.get("id"),
        maximum=128,
        required=True,
        reason="invalid_watcher_job_id",
    )
    company_value = _bounded_text(
        job.get("company"),
        maximum=200,
        required=True,
        reason="unsupported_company",
    )
    company = catalog.resolve(company_value)
    if company is None or not company.selectable:
        raise _SkipJob("unsupported_company")
    title = _bounded_text(
        job.get("title"),
        maximum=500,
        required=True,
        reason="invalid_title",
    )
    location = _bounded_text(
        job.get("location"),
        maximum=500,
        reason="invalid_location",
    )
    remote_status = _bounded_text(
        job.get("remote_status"),
        maximum=120,
        reason="invalid_remote_status",
    )
    description = _bounded_text(
        job.get("description"),
        maximum=MAX_POSTING_TEXT_LENGTH,
        reason="invalid_description",
        allow_multiline=True,
    )
    requirements = _bounded_text(
        job.get("requirements"),
        maximum=MAX_POSTING_TEXT_LENGTH,
        reason="invalid_requirements",
        allow_multiline=True,
    )
    application_url = _application_url(job.get("source_url"))
    posting_date = _optional_date(
        job.get("date_posted"),
        "invalid_posting_date",
        allow_relative=True,
    )
    deadline = _optional_date(job.get("deadline"), "invalid_deadline")
    tracks = classify_tracks(title) if expanded_roles else ()
    career_level = classify_career_level(job)
    synonym_only = None
    if career_level not in PERSISTED_CAREER_LEVELS:
        reason = CAREER_LEVEL_SKIP_REASONS[career_level]
        if tracks:
            career_level = classify_expanded_career_level(job)
        if career_level not in PERSISTED_CAREER_LEVELS:
            raise _SkipJob(reason)
        synonym_only = reason
    fields = _RowFields(
        watcher_job_id=watcher_job_id,
        company_id=company.id,
        company_name=company.name,
        title=title,
        location=location,
        remote_status=remote_status,
        description=description,
        requirements=requirements,
        application_url=application_url,
        posting_date=posting_date,
        deadline=deadline,
        career_level=career_level,
    )
    return fields, tracks, synonym_only


# Under the taxonomy the title has its say over the legacy technical verdicts,
# which otherwise call almost any technical posting software.
_TITLE_SOFTWARE_RE = re.compile(
    # "Developer" and "program" also name jobs that are not software, and
    # "computational" names a method rather than a computing job.
    r"software|(?<!business )(?<!real estate )developer|programm(?:er|ing)|"
    r"\bcomput(?:er|ing)\b|\bweb\b|full.?stack|back.?end|front.?end|"
    r"\bios\b|android|\bmobile\b|\bsde\b|\bswe\b|dev.?ops|\bsdet\b|test automation|"
    r"automation test|\bcompiler|\bkernel|platform engineer|applications? develop|"
    r"\b(?:java|javascript|typescript|python|golang|kotlin|apis?)\b(?= (?:software )?(?:engineer|develop))|"
    r"c\+\+|\.net\b"
)
_TITLE_TECHNICAL_RE = re.compile(
    r"\bdata\b|cloud|\bit\b|information|\bsystems?\b|technolog|\btech\b|cyber|secur|"
    r"\bapps?\b|platform|network|\bai\b|\bml\b|machine learning|automat|digital|analytics|"
    r"quant|scien|research|engineer|devops|robot|firmware|embedded|middleware|autonom|"
    r"\bqa\b|quality assurance|\bgame|perception|compiler|kernel|infrastructure|\bsre\b|"
    r"database|\bapi\b"
)
# A profession the title names outright. Quantitative development and product
# management are said whatever else the title says; the rest yield to a title
# that also says software.
_TITLE_QUANT_DEV_RE = re.compile(
    r"\bquant(?:itative)?\b.{0,20}\b(?:develop(?:er|ment)|software|engineer)|"
    r"\b(?:developer|software engineer)\b.{0,30}\bquant(?:itative)?\b"
)
_TITLE_PRODUCT_RE = re.compile(r"\bproduct manag(?:er|ement)\b")
# "Developer" of deals or property, not of software.
_TITLE_COMMERCIAL_RE = re.compile(r"\b(?:business|real estate|land|property) develop")
# Words under which a product or data profession is what the work is about.
# "Developer" counts only when it is the job: elsewhere ("developer tools",
# "tools for developers") it names who the work is for.
_TITLE_BUILDER_RE = re.compile(
    r"engineer|"
    r"(?:software|web|apps?|applications?|java|python|game|full.?stack|back.?end|front.?end|mobile|ios|android)"
    r" developer(?![\w-])|"
    r"developer(?= ?(?:(?:intern(?:ship)?|co-?op|summer|student|trainee)\b|$|[,(\[:|/]|- ))"
)
_TITLE_NAMED_ROLES = (
    ("data_science", re.compile(r"\bdata scien(?:ce|tist)")),
    (
        "data_engineering",
        re.compile(r"\bdata engineer|\banalytics engineer|\bdata (?:platform|infra)"),
    ),
    (
        "machine_learning_ai",
        re.compile(
            r"\bmachine learning\b|\bdeep learning\b|\bml\b|\bapplied ai\b|"
            r"\bartificial intelligence\b|\bai (?:engineer(?:ing)?|research(?:er)?|scientist)\b|"
            r"\bapplied scientist\b"
        ),
    ),
    (
        "hardware_embedded",
        re.compile(
            r"\bfirmware\b|\bembedded\b|\bfpga\b|\basic\b|\bsilicon\b|\brtl\b|risc-?v|"
            r"\bcpu\b|\bsoc\b|physical design|\bdft\b|emulation|design verification|"
            r"\bhardware (?:design|engineer(?:ing)?|intern(?:ship)?|r&d|lab|test|development)\b|"
            r"mixed[- ]signal|\banalog\b|\bchip\b"
        ),
    ),
)
# Words under which a title is not asking for someone who builds models.
_TITLE_NOT_BUILDING_RE = re.compile(
    r"strateg|governance|\bpolicy\b|program manag|project manag|marketing|\bsales\b|"
    r"user experience|\bux\b|recruit(?!ment programm?e?\b)"
)
_TITLE_HARDWARE_RE = re.compile(
    r"hardware|firmware|embedded|fpga|\basic\b|silicon|chip|\bsoc\b|\bcpu\b|pcb(?!a)|"
    r"electronics?|circuit|\bboard\b|processor|comput"
)
# Not development work at all.
_TITLE_SERVICE_RE = re.compile(
    r"\bsupport\b|help ?desk|service desk|sales engineer|solutions? (?:engineer|consultant)|"
    r"field service"
)
# Technical work of another discipline, when the title does not say software.
_TITLE_OTHER_DISCIPLINE_RE = re.compile(
    r"secur|cyber|infrastructure|reliability|\bsre\b|network|(?<!information )\bsystems?\b|"
    r"\bit\b|operations|\btest\b|quality|optic|photonic|\bradar\b|\brf\b|electrical|"
    r"electronic|mechanical|\bcivil\b|structur|aerospace|propulsion|flight|avionic|"
    r"manufactur|industrial|process|chemical|material|biomedical|environmental|\brobot|"
    r"control|autonom|\bgnc\b|harness|\bpower\b|equipment|\bweld|additive|facilit|"
    r"validation|verification|hardware|laser|quantum|physics|\bfield\b|\bsolar\b"
)
_TITLE_NOT_SOFTWARE_RE = re.compile(r"\bresearch\b(?! engineer)|\bscientist\b|\banalyst\b|analytics")
# Research on a computing subject is what an ML or software candidate applies to.
_TITLE_RESEARCH_RE = re.compile(r"\bresearch\b|\bscientist\b")
_TITLE_ML_SUBJECT_RE = re.compile(
    r"machine learning|deep learning|\bml\b|\bllm|\bai\b|foundation model|multimodal|"
    r"generative|computer vision"
)
_TITLE_SYSTEMS_SUBJECT_RE = re.compile(
    r"database|distributed|\bcompiler|algorithm|operating system"
)
_CHECKED_ROLES = frozenset(
    {"software_engineering", "data_engineering", "machine_learning_ai", "data_science",
     "hardware_embedded", "other_engineering"}
)


# A technical job, or a technical subject that stands for one. Asked only of
# postings the wider stage wording admits: "AI Model Reinforcement Graduate" and
# "Organizational Effectiveness Graduate" are operations and people work, however
# much their bodies say about models and code.
_TITLE_TECHNICAL_JOB_RE = re.compile(
    r"engineer|technician|developer|programm|software|scientist|research|architect|"
    r"algorithm|quant|trader|machine learning|deep learning|reliability|\br&d\b|"
    r"\bsre\b|devops|\bdata (?:engineer|scien|analy|warehous)|"
    r"\b(?:sde|swe|dv|asic|fpga)\b|hardware|firmware|product manag"
)
# Computing work whose titles the title check does not read as software, and
# the other disciplines that borrow the same words.
_TITLE_COMPUTING_WORK_RE = re.compile(
    r"\bsre\b|reliability|devops|\bsystems? (?:software )?engineer|security|network|"
    r"infrastructure|platform|algorithm|research (?:engineer|scientist)|software|"
    r"developer|operating system|cloud|kernel|compiler|database|data cent(?:er|re)|"
    r"\binfra\b|\baiops\b|\bai(?:[ /-][a-z]+){0,3} engineer|machine vision|"
    r"trading (?:operations|production)"
)
_TITLE_NOT_COMPUTING_RE = re.compile(
    r"mechanical|mechatronic|electrical|\bcivil\b|\bstructur|\bfire\b|facade|chemical|"
    r"\bmaterials?\b|manufactur|industrial|\bprocess\b|biomedical|environmental|"
    r"nuclear|optic(?:s|al)\b|photonic|\bradar\b|\brf\b|aerospace|propulsion|avionic|"
    r"acoustic|geotech|clinical|\bpower\b|\bweld|additive|facilit|\bwater\b|highway|"
    r"\benergy\b|transport|traffic engineer|hydraulic|drainage|\bbridge|\brail\b|"
    r"\bgas\b|\broads?\b|\bcctv\b"
)


def _weak_verdict(job: Mapping[str, object]) -> bool:
    """A category read from the description, or from "Engineer" plus the body."""

    classification = job["role_classification"]
    confidence = classification.get("confidence")
    evidence = classification.get("evidence") or [""]
    return (
        isinstance(confidence, (int, float)) and confidence <= 0.58
    ) or str(evidence[0]).startswith("generic engineer title")


def title_checked_role(
    job: Mapping[str, object],
    role_id: str,
    *,
    title: str,
    tracks: Sequence[str],
    career_level: str,
) -> str:
    """``role_id`` once the title has its say over the legacy technical verdict.

    A profession the title names outright wins. Otherwise a software or data
    verdict needs a title that names software, data or other technical work
    and no other discipline; a posting naming another engineering discipline
    is other engineering (an internship) or placed by its tracks alone.
    """

    if role_id not in _CHECKED_ROLES:
        return role_id
    text = normalize_role_title(title)
    software = bool(_TITLE_SOFTWARE_RE.search(text))
    if _TITLE_QUANT_DEV_RE.search(text):
        return "quantitative_development"
    builder = bool(_TITLE_BUILDER_RE.search(text))
    if _TITLE_PRODUCT_RE.search(text) and not builder:
        return "product_management"
    if not software and _TITLE_COMMERCIAL_RE.search(text):
        return EXPANDED_ROLE_ID
    if not software:
        for named, pattern in _TITLE_NAMED_ROLES:
            if pattern.search(text) and not (
                named == "machine_learning_ai" and _TITLE_NOT_BUILDING_RE.search(text)
            ):
                return named
    elif re.search(r"\bdata scien(?:ce|tist)", text) and not builder:
        return "data_science"

    families = {track.family for track in taxonomy().tracks if track.id in tracks and not track.legacy}
    engineering = "other_engineering" if career_level == INTERNSHIP else EXPANDED_ROLE_ID
    if role_id == "other_engineering":
        return "software_engineering" if software and not _TITLE_SERVICE_RE.search(text) else role_id
    if role_id == "hardware_embedded":
        if "engineering" in families and not _TITLE_HARDWARE_RE.search(text):
            return engineering
        return role_id
    if role_id in {"machine_learning_ai", "data_science"}:
        if not _weak_verdict(job):
            return role_id
        if _TITLE_NOT_BUILDING_RE.search(text):
            return EXPANDED_ROLE_ID
        if "engineering" in families:
            return engineering
        return EXPANDED_ROLE_ID if families else role_id
    names_data = bool(re.search(r"\bdata\b|analytics|pipeline", text))
    if software:
        # A data verdict moves to software only when the title says software.
        if role_id == "data_engineering" and _weak_verdict(job) and not names_data:
            return "software_engineering"
        return role_id
    if role_id == "data_engineering" and names_data:
        return role_id
    if (
        "engineering" not in families
        and _TITLE_RESEARCH_RE.search(text)
        and not _TITLE_NOT_BUILDING_RE.search(text)
    ):
        if _TITLE_ML_SUBJECT_RE.search(text):
            return "machine_learning_ai" if _weak_verdict(job) else role_id
        if role_id == "software_engineering" and _TITLE_SYSTEMS_SUBJECT_RE.search(text):
            return role_id
    discipline = "engineering" in families or _TITLE_OTHER_DISCIPLINE_RE.search(text)
    engineer = bool(re.search(r"engineer|technician", text))
    if discipline and engineer and not _TITLE_SERVICE_RE.search(text):
        return engineering
    if not _weak_verdict(job):
        return role_id
    if discipline or families or _TITLE_SERVICE_RE.search(text) or _TITLE_NOT_SOFTWARE_RE.search(text):
        return EXPANDED_ROLE_ID
    if not _TITLE_TECHNICAL_RE.search(text):
        return EXPANDED_ROLE_ID
    # "Engineer" on its own names no software: a body that mentions it is not enough.
    return engineering if engineer else role_id


def _widened_role(
    job: Mapping[str, object],
    role_id: str,
    *,
    title: str,
    tracks: Sequence[str],
    career_level: str,
    title_check: bool,
) -> str:
    """The category of a posting only the wider stage wording admits.

    These were never stored, so a wrong label here is new. A technical category
    needs a title that names technical work. With the title check off the title
    has its say too, except that computing work it does not read as software
    ("System Engineer", "Security Engineer") keeps the category the same
    posting worded "New Grad" gets.
    """

    text = normalize_role_title(title)
    checked = role_id
    if not title_check:
        checked = title_checked_role(
            job, role_id, title=title, tracks=tracks, career_level=career_level
        )
        if (
            checked in (EXPANDED_ROLE_ID, "other_engineering")
            and _TITLE_COMPUTING_WORK_RE.search(text)
            and not _TITLE_NOT_COMPUTING_RE.search(text)
        ):
            checked = role_id
    if checked in _CHECKED_ROLES and not _TITLE_TECHNICAL_JOB_RE.search(text):
        return EXPANDED_ROLE_ID
    return checked


def _map_final_job(
    job: Mapping[str, object],
    catalog: CompanyCatalog,
    *,
    expanded_roles: bool,
) -> MappedJob:
    fields, tracks, synonym_only = _row_fields(
        job, catalog, expanded_roles=expanded_roles
    )
    try:
        role_id = _hosted_role_id(job, career_level=fields.career_level)
    except _SkipJob:
        if not tracks:
            raise
        # A row only the tracks place must also name one stage, not two.
        if classify_expanded_career_level(job) != fields.career_level:
            raise _SkipJob("career_level_unknown") from None
        role_id = EXPANDED_ROLE_ID
    else:
        if synonym_only is not None:
            raise _SkipJob(synonym_only)
        widened = classify_career_level(job, wider=False) not in PERSISTED_CAREER_LEVELS
        title_check = expanded_roles and role_title_check_enabled()
        if title_check:
            role_id = title_checked_role(
                job, role_id, title=fields.title, tracks=tracks, career_level=fields.career_level
            )
        if widened:
            role_id = _widened_role(
                job,
                role_id,
                title=fields.title,
                tracks=tracks,
                career_level=fields.career_level,
                title_check=title_check,
            )
            if role_id == EXPANDED_ROLE_ID and not (expanded_roles and tracks):
                raise _SkipJob("invalid_role")
        # A title naming two stages says too little to place a new track.
        if tracks and classify_expanded_career_level(job) != fields.career_level:
            tracks = ()
    open_status = _open_status(job)
    explicitly_closed = job["extra"].get("active") is False
    newly_recognized = _newly_recognized(job, fields.career_level, tracks)
    source_metadata = safe_source_metadata(job.get("extra"))
    student_eligibility = _hosted_student_eligibility(job)
    if fields.career_level == NEW_GRAD_JUNIOR:
        student_eligibility = _first_job_eligibility(job, student_eligibility)
    return MappedJob(
        **fields._asdict(),
        role_id=role_id,
        role_tracks=tracks if expanded_roles else None,
        is_open=open_status,
        source_metadata=source_metadata,
        explicitly_closed=explicitly_closed,
        student_eligibility=student_eligibility,
        newly_recognized=newly_recognized,
        listed_backlog=company_matching_key(job["company"]) in _RECENT_LIST_LABELS,
        listed_on=_listed_on(job),
        posted_days_ago=_posted_days_ago(job),
    )


def _posted_days_ago(job: Mapping[str, object]) -> int | None:
    match = _POSTED_AGO_RE.fullmatch(str(job.get("date_posted") or "").strip())
    if match is None:
        return None
    return {"today": 0, "yesterday": 1}.get(match["when"].lower()) if match["when"] else int(match["days"])


# Workday's wording; "30+" is a floor.
_POSTED_AGO_RE = re.compile(
    r"posted\s+(?:(?P<when>today|yesterday)|(?P<days>\d{1,3})\+?\s+days?\s+ago)", re.I
)


def _listed_on(job: Mapping[str, object]) -> date | None:
    extra = job.get("extra")
    added = extra.get("source_added_date") if isinstance(extra, Mapping) else None
    try:
        return date.fromisoformat(str(added))
    except ValueError:
        return None


# Job-list labels added to the watchlist in January 2027. Their postings had
# been on the lists, unmatched, for as long as they had been there.
_RECENT_LIST_LABELS = frozenset(
    company_matching_key(label)
    for label in (
        "DocuSign",
        "Headlands Tech Holdings",
        "Johns Hopkins APL",
        "Johns Hopkins Applied Physics Laboratory",
        "Lilly USA",
    )
)


def _newly_recognized(
    job: Mapping[str, object], level: str, tracks: tuple[str, ...]
) -> bool:
    """Whether the rules without the wider wording gave another answer."""

    before = classify_career_level(job, wider=False)
    if before != classify_career_level(job):
        return True
    # A row only the tracks place: its programme wording may be new too.
    return (
        before not in PERSISTED_CAREER_LEVELS
        and bool(tracks)
        and classify_expanded_career_level(job, wider=False) != level
    )


def normalized_student_eligibility(value: object) -> dict[str, str | None] | None:
    """Return the bounded four-field verdict, or None when it is unusable.

    Missing, malformed, and unknown classifications are None (unknown, always
    permissive); nothing is inferred from any other field.
    """

    if not isinstance(value, Mapping) or "exclusion_reason" not in value:
        return None
    reason = value["exclusion_reason"]
    if reason is not None and (
        not isinstance(reason, str) or reason not in CATEGORICAL_EXCLUSION_REASONS
    ):
        return None
    if "eligible" in value:
        eligible = value["eligible"]
        if not isinstance(eligible, bool) or eligible != (reason is None):
            return None
    result: dict[str, str | None] = {"exclusion_reason": reason}
    for field in _ELIGIBILITY_TEXT_FIELDS:
        text = value.get(field)
        if text is not None and not isinstance(text, str):
            return None
        result[field] = _eligibility_text(text, field)
    return result


def _eligibility_text(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    text = _CONTROL_RE.sub(" ", value).strip()
    if not text:
        return None
    if field == "evidence":
        return text[:MAX_ELIGIBILITY_EVIDENCE_LENGTH]
    return text if len(text) <= _MAX_ELIGIBILITY_ID_LENGTH else None


def _hosted_student_eligibility(
    job: Mapping[str, object],
) -> dict[str, str | None] | None:
    stored = normalized_student_eligibility(job.get("student_eligibility"))
    if stored is None or stored["exclusion_reason"] != GRADUATE_ONLY:
        return stored
    # Rebuild the canonical classifier input (canonical columns plus `extra`,
    # as ingest classified it). Final jobs also carry score outputs such as
    # `student_eligibility` and `degree_level`, which the classifier would
    # otherwise read back as structured evidence.
    rewritten = {
        field: job[field]
        for field in (*CANONICAL_COLUMNS, "extra")
        if field in job
    }
    changed = False
    for field in _ELIGIBILITY_INPUT_FIELDS:
        text = rewritten.get(field)
        if isinstance(text, str):
            replaced = _TECHNOLOGY_MS_RE.sub("Microsoft", text)
            if replaced != text:
                rewritten[field] = replaced
                changed = True
    if not changed:
        return stored
    # Re-run the existing classifier on the copy; the row is never mutated.
    revised = analyze_student_eligibility(rewritten).decision.as_dict()
    return normalized_student_eligibility(revised)


def _first_job_eligibility(
    job: Mapping[str, object], classified: dict[str, str | None] | None
) -> dict[str, str | None] | None:
    """A new graduate posting's degree requirement, read as its own text states it.

    The classifier's answer is kept only where it came from a source's
    structured degree fields, which the posting text does not repeat.
    """

    verdict = first_job_degree_verdict(job)
    if (
        verdict["exclusion_reason"] is None
        and verdict["degree_level"] != "undergraduate"
        and classified is not None
        and classified["exclusion_reason"] in (PHD_ONLY, GRADUATE_ONLY)
        and classified["evidence_source"] not in (None, "title", "requirements", "description")
    ):
        return classified
    return normalized_student_eligibility(verdict)


def _bounded_text(
    value: object,
    *,
    maximum: int,
    reason: str,
    required: bool = False,
    allow_multiline: bool = False,
) -> str:
    if value is None:
        result = ""
    elif isinstance(value, str):
        result = value.strip()
    else:
        raise _SkipJob(reason)
    control_pattern = _MULTILINE_CONTROL_RE if allow_multiline else _CONTROL_RE
    if (
        (required and not result)
        or len(result) > maximum
        or control_pattern.search(result)
    ):
        raise _SkipJob(reason)
    return result


def _application_url(value: object) -> str | None:
    url = _bounded_text(
        value,
        maximum=2048,
        reason="invalid_application_url",
    )
    if not url:
        return None
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError:
        raise _SkipJob("invalid_application_url") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise _SkipJob("invalid_application_url")
    return url


def _optional_date(
    value: object,
    reason: str,
    *,
    allow_relative: bool = False,
) -> date | None:
    text = _bounded_text(value, maximum=80, reason=reason)
    if (
        not text
        or _NO_DATE_RE.search(text)
        or (allow_relative and _RELATIVE_POSTING_DATE_RE.fullmatch(text))
    ):
        return None
    parsed = parse_date(text)
    if parsed is None:
        raise _SkipJob(reason)
    return parsed


def _hosted_role_id(job: Mapping[str, object], *, career_level: str) -> str:
    classification = job.get("role_classification")
    if not isinstance(classification, Mapping):
        raise _SkipJob("invalid_role")
    track = str(classification.get("role_track") or "").strip()
    direct = WATCHER_ROLE_TRACK_TO_HOSTED_ROLE.get(track)
    if direct is not None:
        return direct
    role = str(classification.get("role") or "").strip()
    if track in _OTHER_ENGINEERING_TRACKS:
        # The role classifier is still tuned for internships, so the broad
        # other-engineering bucket stays internship-only.
        if career_level == INTERNSHIP:
            return "other_engineering"
        raise _SkipJob("invalid_role")
    fallback = _WATCHER_ROLE_FALLBACKS.get(role)
    if fallback is None:
        raise _SkipJob("invalid_role")
    return fallback


def _open_status(job: Mapping[str, object]) -> bool:
    extra = job.get("extra")
    if not isinstance(extra, Mapping):
        raise _SkipJob("invalid_open_status")
    if "active" in extra and not isinstance(extra["active"], bool):
        raise _SkipJob("invalid_open_status")
    days_left = job.get("deadline_days_left")
    if days_left is not None and (
        isinstance(days_left, bool) or not isinstance(days_left, int)
    ):
        raise _SkipJob("invalid_open_status")
    result = is_open(dict(job))
    if not isinstance(result, bool):
        raise _SkipJob("invalid_open_status")
    return result


def safe_source_metadata(value: object) -> dict[str, object]:
    """Return only a small allowlisted subset of watcher provenance."""

    if not isinstance(value, Mapping):
        raise _SkipJob("invalid_provenance")
    result: dict[str, object] = {}
    source = value.get("source")
    if source == "direct":
        result["source_type"] = "direct"
    elif source == "github":
        result["source_type"] = "backstop"

    adapter = _public_adapter(value.get("source_adapter"))
    if adapter:
        result["adapter"] = adapter

    requisition = value.get("source_requisition_id")
    if requisition is None and source == "direct":
        requisition = value.get("source_id")
    if isinstance(requisition, (str, int)):
        public_id = str(requisition).strip()
        if _PUBLIC_ID_RE.fullmatch(public_id):
            result["requisition_id"] = public_id

    adapters = {adapter} if adapter else set()
    details = value.get("source_details")
    if isinstance(details, Mapping):
        for detail in details.values():
            if not isinstance(detail, Mapping):
                continue
            merged_adapter = _public_adapter(detail.get("source_adapter"))
            if merged_adapter:
                adapters.add(merged_adapter)
    if len(adapters) > 1:
        result["merged_adapters"] = sorted(adapters)[:8]

    # The tenant or site the source says its posting numbers belong to.
    scope = value.get("source_scope")
    if source == "direct" and isinstance(scope, str):
        scope = scope.strip()
        if scope and len(scope) <= 200 and not _CONTROL_RE.search(scope):
            result["source_scope"] = scope

    if _encoded_size(result) > MAX_SOURCE_METADATA_BYTES:
        raise _SkipJob("invalid_provenance")
    # Other places and application pages of this opening, as many as fit.
    alternates: list[dict[str, str]] = []
    for item in value.get("alternate_postings") or ():
        if not isinstance(item, Mapping):
            continue
        entry = {
            key: str(item.get(key) or "")[:limit]
            for key, limit in (("location", 200), ("url", 500))
        }
        candidate = {**result, "alternate_postings": [*alternates, entry]}
        if _encoded_size(candidate) > MAX_SOURCE_METADATA_BYTES:
            break
        alternates.append(entry)
    if alternates:
        result["alternate_postings"] = alternates
    return result


def fits_source_metadata(value: Mapping[str, object]) -> bool:
    """Whether provenance is within the size a stored row may carry."""

    return _encoded_size(value) <= MAX_SOURCE_METADATA_BYTES


def _encoded_size(metadata: Mapping[str, object]) -> int:
    return len(
        json.dumps(
            metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    )


def _public_adapter(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().casefold()
    return normalized if normalized in _PUBLIC_ADAPTERS else None
