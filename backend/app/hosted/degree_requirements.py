"""The degree a first-job posting clearly requires.

The shared eligibility classifier was written for internships: it reads a
title's degree only beside internship wording, and "graduate" names students
there. A new-graduate posting says it differently ("... Graduate (...) - 2027
Start (PhD)", "completing or have recently completed a PhD degree"), and
"graduate" names the hire, never the degree.

The verdict is the lowest degree the posting accepts. Doubt keeps it open: a
bachelor's named anywhere mandatory, experience accepted in the degree's place,
or a degree asked for in preferred wording. The degree is read from mandatory
text, another way in from all of it: the requirements, or the description when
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
_OFFERED = (
    r"(?:accept(?:ed|able|s)?|consider(?:ed|s|ing)?|welcomed?|encourage[sd]?|substitut(?:ed|able|e))"
)
_INSTEAD = r"(?:equivalent|comparable|commensurate)"
# Experience offered instead, in a sentence that speaks of a degree.
_EXPERIENCE_ALTERNATIVE_RE = re.compile(
    rf"\b{_INSTEAD}\b(?! degree\b)[^.;]{{0,60}}?\bexperience\b"
    r"|\bor (?:an? )?equivalent(?=\s*(?:$|[),]))"
    # "research or industry experience" names two kinds of experience.
    r"|(?<!research )(?<!academic )(?<!internship )(?<!practical )(?<!project )"
    r"\bor (?:an? )?(?:relevant|related|practical|industry|work|professional|similar) experience\b"
    r"|\bdegree,? or (?:\w+ ){0,3}experience\b"
    r"|\bin lieu of\b"
    r"|\bor (?:(?:at least|a minimum of|minimum|have) )?\d{1,2}\+?(?: ?(?:-|to) ?\d{1,2})?\+?"
    r" ?years?\b[^.;]{0,60}?\bexperience\b"
)
# In a sentence of its own it has to say it stands in: "research or practical
# experience in ranking" is a further requirement, not another way in.
_SEPARATE_ALTERNATIVE_RE = re.compile(
    rf"^\(?\s*(?:an? )?{_INSTEAD}\b[^.;]{{0,60}}?\bexperience\b"
    # A bullet that starts with "or" is another way in.
    r"|^\(?\s*(?:and/)?or\b[^.;]{0,60}?\bexperience\b"
)
# Said of the posting as a whole, so it counts wherever it stands.
_GENERAL_OFFER_RE = re.compile(
    rf"\b{_INSTEAD}\b[^.;]{{0,60}}?\bexperience\b[^.;]{{0,40}}?\b{_OFFERED}\b"
    rf"|\b{_OFFERED}\b[^.;]{{0,60}}?\b{_INSTEAD}\b[^.;]{{0,40}}?\bexperience\b"
    r"|\bexperience\b[^.;]{0,40}?\bsubstitut"
    r"|\bin lieu of (?:a |an |the |this )?(?:degree|phd|doctorate|master)"
)
# "Commensurate with degree and experience" is about pay.
_PAY_RE = re.compile(r"\b(?:compensation|salary|salaries|base pay|pay (?:is|range|rate|scale)|wages?)\b")
# "A degree in Computer Science or a Master's degree": the first is a lower one.
_ANY_DEGREE_OR_RE = re.compile(
    r"(?:^|\b(?:a|an|any|relevant|related|technical|quantitative|university|college|stem) )"
    r"degree in\b[^.;]{0,80}?\bor (?:an? )?(?:master|mba|phd|doctora)"
)
_PREFERRED_RE = re.compile(
    r"\b(?:preferred|preference|preferably|desired|nice to have|good to have|bonus|ideally"
    r"|encouraged|recommended|welcome|optional|helpful|beneficial|advantageous)\b"
    r"|\b(?:a|an|is|as|big|strong|huge|definite|major|added|nice) (?:plus|asset|advantage)\b"
    r"(?! (?:management|manager|class|classes|allocation)\b)"
    r"|\bplus$"
    r"|\bnot (?:required|necessary)\b|\bnot (?:a )?(?:phd|doctora)|\bnon[- ]?(?:phd|doctoral)"
    r"|\bno (?:prior )?(?:phd|doctorate|doctoral|master'?s?|advanced degree|graduate degree)\b"
)
_TITLE_DOUBT_RE = re.compile(r"\bequivalent\b")
# The splitter ends a sentence at every period, which would cut "B.S." into "B"
# and "S". The last period stays when it ends the sentence.
_DOTTED = r"(?<![A-Za-z]\.)\b"
_END = r"(?:\.(?!\s+[A-Z]))?"
_ABBREVIATIONS = (
    (
        re.compile(rf"{_DOTTED}[Bb]\s?\.\s?(?:[Ss][Cc]|[Ee][Nn][Gg]|[SsAaEe])(?![A-Za-z]){_END}"),
        "bachelor's",
    ),
    (
        re.compile(
            rf"{_DOTTED}[Mm]\s?\.\s?(?:[Ss][Cc]|[Ee][Nn][Gg]|[SsAa])(?![A-Za-z])"
            rf"(?!\.?\s+(?:Office|Word|Excel)\b){_END}"
        ),
        "master's",
    ),
    (re.compile(r"\b[Ee]\s?\.\s?[Gg]\b\.?"), "eg"),
    (re.compile(r"\b[Ii]\s?\.\s?[Ee]\b\.?"), "ie"),
)
# Headings written without a colon, which the splitter does not see.
_SECTION_RE = re.compile(
    r"\b(?:(?P<optional>preferred (?:qualifications?|requirements?|skills?|experience)"
    r"|desired (?:qualifications?|skills?)|nice[- ]to[- ]haves?|bonus points"
    r"|(?:go )?above and beyond|extra credit|good[- ]to[- ]haves?"
    # These also open ordinary sentences, so they count only as headings.
    r"|(?:(?:(?:ways to |what would make you )?stand out(?: from the crowd)?"
    r"|what (?:sets|would set) you apart|even better if(?: you(?: have)?)?|pluses)"
    r"(?=[ \t]*(?::|\r?\n|$))))"
    r"|(?P<required>(?:minimum|required|basic) (?:qualifications?|requirements?)"
    r"|(?:^|(?<=\n)|(?<=\. ))(?:requirements|qualifications)(?=[ \t]*:)))(?![a-z])",
    re.I,
)
_LEVEL = rf"(?:{_PHD}|{_MASTERS}|{_ADVANCED})"
# What follows a degree that is being asked for, as opposed to "PhD
# researchers" or "MBA, sales, marketing".
_AS_A_DEGREE = (
    r"(?=\s*(?:$|[)(/]|-\s|degree\b|in\b|or\b|and\b|program\b|from\b|with\b"
    r"|(?:student|candidate)s? only\b|(?:is |are )?(?:required|mandatory)\b|level degree\b))"
)
_MENTION_RE = re.compile(rf"\b(?:{_LEVEL}|degree)\b")
# The degree itself said not to be needed, not a visa or a cover letter.
_NOT_REQUIRED_RE = re.compile(
    rf"(?:\bnot|\bnever|n't)(?: \w+)? require[sd]? (?:a |an |any )?(?:\w+ ){{0,2}}?(?:{_LEVEL}|degree)\b"
    rf"|\b(?:{_LEVEL}|degree)\b[^.;,]{{0,40}}?(?:\bnot|\bnever|n't)(?: \w+)? "
    r"(?:required|necessary|mandatory|needed|a must)\b"
    rf"|\bno (?:prior )?(?:{_LEVEL}|degree)(?: [a-z]+)? (?:is )?(?:required|necessary|needed)\b"
)
_STATEMENT_RES = (
    # A bullet that opens with the degree: "PhD in Computer Science". No two
    # alternatives of the lead-in may read the same text, or a line repeating it
    # takes exponential time.
    re.compile(
        r"^(?:\(s\)\s*|[-:*•]\s*|education\s*|degree(?: required)?\s*:\s*|an?\s+|currently\s+"
        r"|what (?:you need to succeed|we're looking for|you'll (?:need|bring)|you bring)\s*)*"
        rf"(?P<level>{_LEVEL}){_AS_A_DEGREE}"
        r"(?!\s*(?:and|or) (?:\w+ )?(?:researchers|scientists|engineers|colleagues|professionals)\b)"
    ),
    # "completing or have recently completed a Master's degree", "enrolled in a
    # full-time master's degree program", "must hold a PhD".
    re.compile(
        r"\b(?:complet(?:e|ed|ing)|pursu(?:e|ing)|enrolled|hold(?:s|ing)?|obtain(?:ed|ing)?"
        r"|earn(?:ed|ing)?|possess(?:es|ing)?|must have|working towards?|recipients? of)"
        # Not "complete projects alongside PhD researchers".
        r"\b(?:(?!\b(?:alongside|with|teams?|projects?|researchers?|colleagues?)\b)[^.;]){0,60}?"
        rf"\b(?P<level>{_LEVEL})(?=\s*(?:$|[)(/,]|-\s|degree\b|in\b|or\b|and\b"
        r"|program\b|from\b|with\b|by\b|student\b|candidate\b|thesis\b))"
    ),
    re.compile(
        rf"\b(?P<level>{_LEVEL})(?: degree)?(?: in [a-z ,&/]{{0,60}}?)? (?:is |are )?(?:required|mandatory)\b"
    ),
    re.compile(rf"\brequire[sd]? (?:an? )?(?P<level>{_LEVEL}){_AS_A_DEGREE}"),
    # "(masters or higher)".
    re.compile(rf"\b(?P<level>{_PHD}|{_MASTERS})(?: degree)? or (?:higher|above)\b"),
    re.compile(
        rf"\b(?:minimum|required) (?:degree|education|qualification)\b[^.;]{{0,35}}?\b(?P<level>{_LEVEL})\b"
    ),
    re.compile(
        r"\b(?:must be|you are|we are (?:actively )?seeking|currently)\b"
        r"(?:(?!\b(?:team|join(?:ing)?|with|alongside|group)\b)[^.;]){0,30}?"
        rf"\b(?P<level>{_PHD}|{_MASTERS}) (?:student|candidate)s?\b"
    ),
)
_EVIDENCE_LENGTH = 240


def first_job_degree_verdict(job: Mapping[str, object]) -> dict[str, str | None]:
    """A bounded verdict in the stored ``student_eligibility`` shape."""

    title = " ".join(str(job.get("title") or "").split())
    folded = _spelled_out(title).casefold().replace("’", "'")
    source, text = "requirements", job.get("requirements")
    segments = _mandatory(text)
    if not segments:
        source, text = "description", job.get("description")
        segments = _mandatory(text)
    if _TITLE_LOWER_RE.search(folded) or any(
        _LOWER_RE.search(segment) or _ANY_DEGREE_OR_RE.search(segment)
        for segment in segments
    ):
        return _open("undergraduate")
    # Read before sentences are set aside for their wording: "applicants with
    # equivalent experience are welcome to apply" would be one of those.
    if any(_offers_another_way(segment) for segment in _sentences(text)) or any(
        _GENERAL_OFFER_RE.search(segment) and not _PAY_RE.search(segment)
        for segment in _sentences(text, optional_too=True)
    ):
        return _open("unspecified")

    stated: list[tuple[str, str, str]] = []  # level, source, evidence
    if not (_PREFERRED_RE.search(folded) or _TITLE_DOUBT_RE.search(folded)):
        if _TITLE_MASTERS_RE.search(folded):
            stated.append(("masters", "title", title))
        if _TITLE_PHD_RE.search(folded):
            stated.append(("phd", "title", title))
    for segment in segments:
        if _PREFERRED_RE.search(segment):
            continue
        levels = {
            _level(match.group("level"))
            for pattern in _STATEMENT_RES
            for match in pattern.finditer(segment)
        }
        if not levels:
            continue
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
    """Casefolded sentences that ask for something."""

    return [segment for segment, preferred in _split(value) if not preferred]


def _sentences(value: object, *, optional_too: bool = False) -> list[str]:
    """Casefolded sentences whatever their wording, by default still outside
    the preferred sections."""

    return [segment for segment, _ in _split(value, optional_too=optional_too)]


def _split(value: object, *, optional_too: bool = False) -> list[tuple[str, bool]]:
    if not isinstance(value, str):
        return []
    value = _spelled_out(value)
    kept, start, optional = [], 0, False
    for heading in _SECTION_RE.finditer(value):
        if optional_too or not optional:
            kept.append(value[start : heading.start()])
        optional = heading.group("optional") is not None
        start = heading.end()
    if optional_too or not optional:
        kept.append(value[start:])
    return [
        (_normalize_text(segment), preferred)
        for segment, preferred in _qualification_segments("\n".join(kept))
    ]


def _offers_another_way(segment: str) -> bool:
    if _PAY_RE.search(segment):
        return False
    if _SEPARATE_ALTERNATIVE_RE.search(segment):
        return True
    return bool(
        _MENTION_RE.search(segment)
        and (_EXPERIENCE_ALTERNATIVE_RE.search(segment) or _NOT_REQUIRED_RE.search(segment))
    )


def _spelled_out(value: str) -> str:
    for pattern, words in _ABBREVIATIONS:
        value = pattern.sub(words, value)
    return value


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
