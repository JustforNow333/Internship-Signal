"""The degree a first-job posting clearly requires.

The shared eligibility classifier was written for internships: it reads a
title's degree only beside internship wording, and "graduate" names students
there. A new-graduate posting says it differently ("... Graduate (...) - 2027
Start (PhD)", "completing or have recently completed a PhD degree"), and
"graduate" names the hire, never the degree.

The verdict is the lowest degree the posting accepts. Every doubt keeps it open:
a bachelor's named anywhere mandatory, an experience alternative, or preferred
wording. Only mandatory text is read: the requirements, or the description when
a source has none.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

# The classifier's own splitter. Its file is part of the analysis cache version,
# so it is read here and left unchanged.
from backend.app.eligibility import _normalize_text, _qualification_segments
from internship_signal.domain.eligibility import GRADUATE_ONLY, PHD_ONLY

# "Pre-Doctoral" is the job before a doctorate, and "post-doctoral" is not a
# first job, which the career stage already refuses.
_PHD = r"(?<!pre-)(?<!pre )(?:phd(?:'s)?|ph\. ?d\.?|doctorate|doctoral)"
# "MS" alone is also Microsoft, so it needs degree company.
_MASTERS = (
    r"(?:master['’]?s['’]?|master(?= (?:degree|of (?:science|engineering|arts))\b)|mba"
    r"|m\.s\.|msc|m\.?eng"
    r"|(?<![\w/])ms(?=\s*(?:/|,? (?:or|and)\b| degree| in\b)))"
)
_ADVANCED = r"(?:(?:advanced|graduate|post-?graduate) degree)"
_LOWER_RE = re.compile(
    r"\b(?:bachelor(?:['’]?s)?|baccalaureate|undergraduate|undergrad|b\.s\.|b\.a\.|bsc|b\.?eng"
    r"|bs|ba(?=\s*(?:/|,? or\b| degree| in\b))|associate['’]?s degree"
    r"|(?:college|university|4[- ]year|four[- ]year) degree)\b"
)
# Titles name the level bare: "(PhD)", "PhD Early Career", "Master's University
# Grad", "MS/PhD Degree". "Scrum Master" has no possessive and is not one.
_TITLE_PHD_RE = re.compile(rf"\b{_PHD}\b")
_TITLE_MASTERS_RE = re.compile(
    r"\bmaster['’]?s\b|\bmba\b|\(ms\)|\bms\s*(?:/|or\b)\s*ph|\bms degree\b|\bm\.s\."
)
_TITLE_LOWER_RE = re.compile(r"\bbachelor|\bundergrad|\bbs\b|\bb\.s\.|\bba\s*/")
_EXPERIENCE_ALTERNATIVE_RE = re.compile(
    r"\b(?:equivalent|comparable)(?:[ -](?:practical|professional|industry|work(?:ing)?"
    r"|research|relevant|related|hands[- ]on|military|technical|applied|job))*[ -]experience\b"
    r"|\bor equivalent(?=\s*(?:$|[),]))"
    r"|\bor (?:relevant|related|practical|industry|work) experience\b"
    r"|\bin lieu of\b"
)
# The same alternative split off its degree: "(completing; or equivalent
# research experience)".
_TRAILING_ALTERNATIVE_RE = re.compile(
    r"^\(?\s*(?:and/)?or (?:equivalent|comparable|relevant|related|practical)\b[^)]*experience"
)
_PREFERRED_RE = re.compile(
    r"\b(?:preferred|preference|preferably|desired|nice to have|a plus|bonus"
    r"|ideally|encouraged|recommended|welcome)\b|\bnot (?:required|necessary)\b"
    r"|\bno (?:prior )?(?:phd|doctorate|doctoral|master'?s?|advanced degree|graduate degree)\b"
)
# Headings written without a colon, which the splitter does not see.
_SECTION_RE = re.compile(
    r"\b(?:(?P<optional>preferred (?:qualifications?|requirements?|skills?|experience)"
    r"|desired (?:qualifications?|skills?)|nice[- ]to[- ]haves?|bonus points"
    r"|(?:go )?above and beyond)"
    r"|(?P<required>(?:minimum|required|basic) (?:qualifications?|requirements?)))\b",
    re.I,
)
_LEVEL = rf"(?:{_PHD}|{_MASTERS}|{_ADVANCED})"
# What follows a degree that is being asked for, as opposed to "PhD
# researchers" or "MBA, sales, marketing".
_AS_A_DEGREE = (
    r"(?=\s*(?:$|[)(/]|-\s|degree\b|in\b|or\b|and\b|program\b|from\b|with\b"
    r"|(?:student|candidate)s? only\b|(?:is |are )?(?:required|mandatory)\b|level degree\b))"
)
_STATEMENT_RES = (
    # A bullet that opens with the degree: "PhD in Computer Science".
    re.compile(
        r"^(?:\(s\)\s*[:-]?\s*|[-:*•]\s*|education\s*:?\s*|an?\s+|currently\s+"
        r"|what (?:you need to succeed|we're looking for|you'll (?:need|bring)|you bring)\s*:?\s*)*"
        rf"(?P<level>{_LEVEL}){_AS_A_DEGREE}"
    ),
    # "completing or have recently completed a Master's degree", "enrolled in a
    # full-time master's degree program", "must hold a PhD".
    re.compile(
        r"\b(?:complet(?:e|ed|ing)|pursu(?:e|ing)|enrolled|hold(?:s|ing)?|obtain(?:ed|ing)?"
        r"|earn(?:ed|ing)?|possess(?:es|ing)?|must have|working towards?|recipients? of)"
        rf"\b[^.;]{{0,60}}?\b(?P<level>{_LEVEL})(?=\s*(?:$|[)(/,]|-\s|degree\b|in\b|or\b|and\b"
        r"|program\b|from\b|with\b|by\b|student\b|candidate\b|thesis\b))"
    ),
    re.compile(
        rf"\b(?P<level>{_LEVEL})(?: degree)?(?: in [a-z ,&/]{{0,60}}?)? (?:is |are )?(?:required|mandatory)\b"
    ),
    # "(masters or higher)".
    re.compile(rf"\b(?P<level>{_PHD}|{_MASTERS})(?: degree)? or (?:higher|above)\b"),
    re.compile(
        rf"\b(?:minimum|required) (?:degree|education|qualification)\b[^.;]{{0,35}}?\b(?P<level>{_LEVEL})\b"
    ),
    re.compile(
        rf"\b(?:must be|you are|we are (?:actively )?seeking|currently)\b[^.;]{{0,30}}?"
        rf"\b(?P<level>{_PHD}|{_MASTERS}) (?:student|candidate)s?\b"
    ),
)
_EVIDENCE_LENGTH = 240


def first_job_degree_verdict(job: Mapping[str, object]) -> dict[str, str | None]:
    """A bounded verdict in the stored ``student_eligibility`` shape."""

    title = " ".join(str(job.get("title") or "").split())
    folded = title.casefold().replace("’", "'")
    source = "requirements"
    segments = _mandatory(job.get("requirements"))
    if not segments:
        source = "description"
        segments = _mandatory(job.get("description"))
    if _TITLE_LOWER_RE.search(folded) or any(
        _LOWER_RE.search(segment) for segment in segments
    ):
        return _open("undergraduate")

    stated: list[tuple[str, str, str]] = []  # level, source, evidence
    if not _PREFERRED_RE.search(folded):
        if _TITLE_MASTERS_RE.search(folded):
            stated.append(("masters", "title", title))
        if _TITLE_PHD_RE.search(folded):
            stated.append(("phd", "title", title))
    for position, segment in enumerate(segments):
        if _PREFERRED_RE.search(segment):
            continue
        levels = {
            _level(match.group("level"))
            for pattern in _STATEMENT_RES
            for match in pattern.finditer(segment)
        }
        if not levels:
            continue
        if _EXPERIENCE_ALTERNATIVE_RE.search(segment) or any(
            _TRAILING_ALTERNATIVE_RE.search(following)
            for following in segments[position + 1 : position + 2]
        ):
            return _open("unspecified")
        # "Master's or PhD": every level the asking sentence names is accepted.
        if re.search(rf"\b{_MASTERS}\b", segment):
            levels.add("masters")
        stated.extend((level, source, segment) for level in levels)

    if not stated:
        return _open("unspecified")
    # The lowest level accepted decides, whoever names it.
    for level, reason in (("masters", GRADUATE_ONLY), ("graduate", GRADUATE_ONLY), ("phd", PHD_ONLY)):
        for found, where, evidence in stated:
            if found == level:
                return {
                    "exclusion_reason": reason,
                    "degree_level": level,
                    "evidence_source": where,
                    "evidence": evidence[:_EVIDENCE_LENGTH],
                }
    return _open("unspecified")


def _mandatory(value: object) -> list[str]:
    """Casefolded sentences outside preferred sections."""

    if not isinstance(value, str):
        return []
    kept, start, optional = [], 0, False
    for heading in _SECTION_RE.finditer(value):
        if not optional:
            kept.append(value[start : heading.start()])
        optional = heading.group("optional") is not None
        start = heading.end()
    if not optional:
        kept.append(value[start:])
    return [
        _normalize_text(segment)
        for segment, preferred in _qualification_segments("\n".join(kept))
        if not preferred
    ]


def _level(term: str) -> str:
    if re.fullmatch(_PHD, term):
        return "phd"
    return "graduate" if re.fullmatch(_ADVANCED, term) else "masters"


def _open(degree_level: str) -> dict[str, str | None]:
    return {
        "exclusion_reason": None,
        "degree_level": degree_level,
        "evidence_source": None,
        "evidence": None,
    }
