"""Conservative, deterministic, title-only hosted career-level classification.

The hosted catalog stores a job only when its career stage is known with high
confidence. Precision matters far more than recall here: a user who selects
"Senior+" must never receive a new-grad posting, so ambiguous and contradictory
titles are ``unknown`` rather than forced into a stage.

Only the posting title is read, plus the existing internship semantics of
``watcher.filters.is_internship`` (title and ``internship_type``) so the
internship catalog admitted before this module existed keeps its meaning, and
the TikTok and ByteDance portals' own "Intern" recruit type. Descriptions, requirements, years-of-experience text, and other ATS metadata
are deliberately ignored: they are missing for whole source classes and use
"junior", "senior", and "graduate" for class years and degrees.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping

from internship_signal.domain.roles import taxonomy
from watcher.filters import NEW_GRAD_RE, SEASON_YEAR_RE, STRONG_INTERNSHIP_RE, is_internship

INTERNSHIP = "internship"
NEW_GRAD_JUNIOR = "new_grad_junior"
MID_LEVEL = "mid_level"
SENIOR_PLUS = "senior_plus"
UNKNOWN = "unknown"

CAREER_LEVELS = (INTERNSHIP, NEW_GRAD_JUNIOR, MID_LEVEL, SENIOR_PLUS, UNKNOWN)
# The only stages a user may select. mid_level and unknown stay internal so an
# ambiguous posting can never be sent to anyone.
SELECTABLE_CAREER_LEVELS = (INTERNSHIP, NEW_GRAD_JUNIOR, SENIOR_PLUS)
# The stages the hosted catalog persists.
PERSISTED_CAREER_LEVELS = frozenset(SELECTABLE_CAREER_LEVELS)
DEFAULT_CAREER_LEVELS = (INTERNSHIP,)

_DASHES_RE = re.compile(r"[‐-―−]")
_WHITESPACE_RE = re.compile(r"\s+")

# A role noun that a level word must directly modify. Up to three words may
# sit between the level and the noun ("Lead Machine Learning Engineer").
_ROLE_NOUN = r"(?:engineer|developer|scientist|programmer)"
_MODIFIES_ROLE = rf"(?:\s+[a-z0-9/&+.-]+){{0,3}}?\s+{_ROLE_NOUN}\b"

_MANAGEMENT_RE = re.compile(
    r"\b(?:manager|director|head of|vp|vice president|chief|president)\b"
)
# "Member of Technical Staff" is a generic individual-contributor title and
# "Chief of Staff" is an operations role; neither is a staff-level signal.
_GENERIC_STAFF_RE = re.compile(
    r"\bchief of staff\b|\b(?:member of (?:the )?)?technical staff\b"
)
# Abbreviations must stand alone: "JR-0101608" is a requisition code.
_JR = r"\bjr\b\.?(?![-\w])"
_SR = r"\bsr\b\.?(?![-\w])"
# Some employers use "Senior Associate" and "Principal Associate" as mid-level
# rungs of an associate ladder, so neither word implies seniority there.
_LADDER_ASSOCIATE_RE = re.compile(rf"(?:\bsenior|{_SR}|\bprincipal)\s+associate\b")
_AMBIGUOUS_LEVEL_RE = re.compile(
    rf"\b{_ROLE_NOUN}\s+(?:iii|iv|v)\b"
    rf"|\b{_ROLE_NOUN}\s+i+\s*/\s*i+\b"
    r"|\bl[1-9]\b"
)
_MID_LEVEL_RE = re.compile(rf"\b{_ROLE_NOUN}\s+ii\b")
_ENTRY_LEVEL_NUMERAL_RE = re.compile(rf"\b{_ROLE_NOUN}\s+i\b")
_NEW_GRAD_PROGRAM_RE = re.compile(
    r"\bnew[- ]?(?:college[- ])?grad(?:uate)?s?\b"
    r"|\b(?:recent|university|college)[- ]grad(?:uate)?s?\b"
)
_NEW_GRAD_JUNIOR_RE = re.compile(
    r"\bearly[- ]career\b"
    r"|\bentry[- ]level\b"
    rf"|\bjunior{_MODIFIES_ROLE}"
    rf"|{_JR}"
    r"|\bgraduate engineer\b"
    r"|\b(?:campus|university) hire\b"
    rf"|(?<!senior )(?<!sr )(?<!sr\. )(?<!principal )\bassociate{_MODIFIES_ROLE}"
)
_SENIOR_PLUS_RE = re.compile(
    r"\bsenior\b"
    rf"|{_SR}"
    r"|\bstaff\b"
    r"|\bprincipal\b"
    r"|\bdistinguished\b"
    rf"|\b(?:engineering|technical) fellow\b|\bfellow{_MODIFIES_ROLE}"
    r"|\btech(?:nical)? lead\b"
    rf"|\blead{_MODIFIES_ROLE}"
)


# Wider first-job wording. Each rule names a job, not merely a word such as
# "graduate" or "campus". None is read for a posting anyone calls an internship,
# or one with a season that nothing ties to a full-time hire, and
# ``wider=False`` gives the answer without any of them, which is how an import
# tells which postings they newly recognise.
_YEAR = r"20(?:2[6-9])"
_SEASON = r"(?:spring|summer|winter|fall|autumn)"
_SEASON_RE = re.compile(rf"\b{_SEASON}\b")
# A season is normally an internship's: "Software Engineer, Summer 2027 (2028
# Grads)" says who may apply, not that the job is permanent. These readings say
# it names the graduating class or the day a full-time job starts, in a title
# with one season: "Summer 2027 (Spring 2028 Grads)" names the work's as well.
_FULL_TIME_SEASON_RE = re.compile(
    rf"\b{_SEASON}(?:[ -]{_YEAR})?[ -](?:grad(?:uate)?s|starts?)\b"
    rf"|\bstart(?:ing|s)?\W{{0,3}}{_SEASON}\b"
    rf"|\b{_YEAR} starts?\b"
    r"|\bfull[- ]time\b"
)
_JOB = r"(?:engineer|developer|programmer|scientist|researcher|analyst|trader|consultant)"
_NAMED_JOB_RE = re.compile(rf"\b(?:{_JOB}|associate|designer)\b")
# Wording that names a graduating class or the graduate form of a role. It says
# who is hired and when, so a season beside it is a start date.
_COHORT_RE = re.compile(
    # "2027 Grads", "2026/2027 Grads", "2027 Bachelor's/Master's graduates".
    rf"\b{_YEAR}(?:\s*/\s*{_YEAR})?(?:\s+[a-z'/]+){{0,2}}?\s+(?<!high school )grad(?:uate)?s?\b"
    r"(?!\s+(?:student|school|assistant|research|teaching|studies|degree)\b)"
    # "Grad 2027", "Graduate: 2027".
    rf"|(?<!post-)(?<!post )(?<!high school )\bgrad(?:uate)?s?\s*[:,-]?\s*{_YEAR}\b"
    r"|\bfresh (?:[a-z]+ )?grad(?:uate)?s?\b"
    # "Software Engineer Graduate (...)", "Engineer/Analyst - Graduate".
    rf"|\b(?:{_JOB}|strategist|designer|specialist|expert|manager)\s*(?:[-,(]\s*)?graduate\b"
    rf"(?=\s*(?:$|[(\[\-,|/:]|{_YEAR}\b))"
)
# "Sales Graduate (...) - 2027 Start": the word closes the role, in a dated title.
_CLOSING_GRADUATE_RE = re.compile(
    r"(?<![\w-])(?<!high school )graduate\b(?=\s*(?:$|[(\[\-,|/:]))"
)
_DATED_RE = re.compile(rf"\b{_YEAR}\b")
# "Graduate Software Engineer", but not a job a graduate student holds, one
# about graduates, or "post-graduate". Beside a season it may be a graduate
# student's internship, so it does not override one.
_GRADUATE_ROLE_RE = re.compile(
    r"(?<![\w-])graduate\s+(?!(?:student|school|assistant|assistantship|teaching|studies|degree"
    r"|level|admissions?|medical|nurse|nursing|recruit\w*|talent|fellow\w*|certificate)\b)"
    r"(?!research(?:er)?\b(?!\s+(?:engineer|scientist)\b))"
    rf"(?:[a-z0-9&/+.'()-]+\s+){{0,3}}?{_JOB}\b"
)
_GRADUATE_PROGRAMME_RE = re.compile(
    r"\bgraduate (?:program(?:me)?|scheme)\b"
    r"(?!\s+(?:coordinator|director|manager|assistant|advisor|administrator|specialist|officer|recruiter)\b)"
)
_CAMPUS_RE = re.compile(
    # "Campus Full Time 2027 - ..."; a corporate campus also has engineers.
    r"^campus full[- ]time\b(?!.*\brecruit)"
    r"|^campus (?!(?:network|security|facilities|infrastructure)\b)"
    r"(?:[a-z0-9&/+.-]+ ){0,4}?(?:engineer|developer|researcher|trader) \(full[- ]time\)"
    r"|^campus (?:software|quantitative|quant|crypto) (?:developer|engineer|trader|researcher)\b"
)
# "Early Careers" alone, or beside "Recruiter" or "Lead", is a talent pool or
# recruiting staff; it counts beside a named job.
_EARLY_CAREERS_RE = re.compile(r"\bearly[- ]careers\b")
_START_YEAR_RE = re.compile(rf"\b{_YEAR} starts?\b")
_CLASS_YEAR_RE = re.compile(rf"\bclass of {_YEAR}\b")
_NOT_A_FIRST_JOB_RE = re.compile(
    r"\b(?:insight|placement|apprentice\w*|trainee|off[- ]cycle|week|student"
    r"|spring|summer|winter|fall|autumn)\b"
)
# "Engineer 1" is "Engineer I"; "Analyst I" is the same rung. A range is two.
_LEVEL_ONE_RE = re.compile(
    r"\b(?:(?:engineer|developer|scientist|programmer|analyst) 1|analyst i)\b"
    r"(?!\s*(?:/|-|,|&|or\b|to\b)\s*(?:[2-5]\b|i{2,}\b|iv\b|v\b))"
)
_WIDER_JUNIOR_RE = re.compile(
    r"\bjunior (?:(?:data|business|quantitative|quant|financial|software|research) )*"
    r"(?:analyst|trader|researcher|consultant)\b"
)
# A mailing list, a postdoctoral post, "Engineer 2", a placement or
# apprenticeship within a course of study, experienced hiring, or a programme
# for MBA graduates, which asks for years of work first.
_NOT_AN_ENTRY_JOB_RE = re.compile(
    r"\btalent (?:pool|community|network)\b|\bexpression of interest\b"
    r"|\bregister your interest\b|\binterest form\b|\bpost-?doc(?:toral)?\b"
    r"|\b(?:engineer|developer|scientist|programmer|analyst) [2-9]\b|\bmba\b"
    r"|\bplacement\b|\bapprentice\w*|\bexperienced\b"
    r"|\b(?:[3-9]|1\d)\s*\+?\s*(?:years|yrs)\b"
)
# Someone who recruits graduates, or runs their programme, is not one.
_STAFFS_GRADUATE_HIRING_RE = re.compile(
    r"\brecruit(?:ing|ers?|ment(?! program))\b|\badmissions?\b"
    r"|\bgraduate (?:affairs|enrol?lment)\b"
    r"|\b(?:early[- ]careers?|graduate|campus|university) talent acquisition\b"
    r"|\b(?:early[- ]careers?|graduate) program(?:me)?s? "
    r"(?:analyst|associate|specialist|partner|lead)\b"
)
# A function a graduate can be hired into, not the management of people.
_FUNCTION_MANAGER_RE = re.compile(
    r"\b(?:product|program(?:me)?|project|account|category|campaign|community|creator"
    r"|brand|marketing|growth|operations?|partner(?:ship)?|success) manager\b"
)
_RECRUITING_RE = re.compile(r"\b(?:recruit\w*|talent|university relations)\b")
# Programmes named by field, read only for the newer tracks.
_WIDER_PROGRAMME_SYNONYMS_RE = re.compile(
    r"\bgraduate leadership program(?:me)?\b|\brotational leadership program(?:me)?\b"
    r"|\b(?:finance|tax|audit|accounting|marketing|risk) graduate\b"
)


def _graduate_cohort(title: str) -> bool:
    return bool(
        _COHORT_RE.search(title)
        or (_CLOSING_GRADUATE_RE.search(title) and _DATED_RE.search(title))
    )


def _names_first_job(title: str) -> bool:
    """Wider wording beyond a graduating class."""

    return bool(
        _GRADUATE_ROLE_RE.search(title)
        or (_GRADUATE_PROGRAMME_RE.search(title) and _NAMED_JOB_RE.search(title))
        or _CAMPUS_RE.search(title)
        or (_EARLY_CAREERS_RE.search(title) and _NAMED_JOB_RE.search(title))
        or (
            (_START_YEAR_RE.search(title) or _CLASS_YEAR_RE.search(title))
            and _NAMED_JOB_RE.search(title)
            and not _NOT_A_FIRST_JOB_RE.search(title)
        )
        or _LEVEL_ONE_RE.search(title)
        or _WIDER_JUNIOR_RE.search(title)
    )


def _function_manager_only(title: str) -> bool:
    rest = _FUNCTION_MANAGER_RE.sub(" ", title)
    return (
        rest != title
        and not _MANAGEMENT_RE.search(rest)
        and not _RECRUITING_RE.search(title)
    )


def _portal_type(job: Mapping[str, object]) -> object:
    """The TikTok and ByteDance portals' own "Intern" or "Regular"."""

    extra = job.get("extra")
    return extra.get("recruit_type") if isinstance(extra, Mapping) else None


def _source_says_internship(job: Mapping[str, object]) -> bool:
    stated = str(job.get("internship_type") or "")
    return bool(STRONG_INTERNSHIP_RE.search(stated) or SEASON_YEAR_RE.search(stated))


def normalize_title(title: object) -> str:
    text = unicodedata.normalize("NFKC", str(title or ""))
    text = _DASHES_RE.sub("-", text).casefold()
    return _WHITESPACE_RE.sub(" ", text).strip()


def classify_career_level(job: Mapping[str, object], *, wider: bool = True) -> str:
    """Return one of ``CAREER_LEVELS`` from the title alone.

    ``wider=False`` leaves out the wider first-job wording. That wording may
    add a posting or move an internship to new graduate, never take one out of
    the catalog: a stored row the import stops recognising is never updated
    again and would keep its stage for good.
    """

    earlier = _classify(job, wider=False)
    if not wider:
        return earlier
    level = _classify(job, wider=True)
    if earlier in PERSISTED_CAREER_LEVELS and level not in PERSISTED_CAREER_LEVELS:
        return earlier
    return level


def _classify(job: Mapping[str, object], *, wider: bool) -> str:
    """The stage under one set of wording.

    Evaluation order is fixed so the result is deterministic:

    1. Explicit new-grad program wording together with internship wording is
       contradictory and therefore ``unknown``.
    2. Existing internship semantics win, unless the title also carries a
       senior signal, which is contradictory. A season does not make an
       internship of a title that names a graduating class, unless the source
       itself says internship or gives a season.
    3. Management titles are ``unknown``; they are never ``senior_plus``. A
       new graduate's function ("Product Manager, New Grad") is not one.
    4. Ambiguous levels (III/IV/V, L-numbers) are ``unknown``.
    5. The remaining new-grad, mid-level, and senior signals must agree;
       any combination of different stages is ``unknown``.
    """

    title = normalize_title(job.get("title"))
    if not title:
        return UNKNOWN
    intern_wording = bool(STRONG_INTERNSHIP_RE.search(title))
    new_grad_program = bool(
        NEW_GRAD_RE.search(title) or _NEW_GRAD_PROGRAM_RE.search(title)
    )
    if intern_wording and new_grad_program:
        return UNKNOWN

    ladder_associate = bool(_LADDER_ASSOCIATE_RE.search(title))
    # Strip phrases that look like seniority but are not before the senior
    # check, so "Principal Associate" and "Member of Technical Staff" never
    # contribute a senior signal.
    seniority_text = _LADDER_ASSOCIATE_RE.sub(" ", title)
    seniority_text = _GENERIC_STAFF_RE.sub(" ", seniority_text)
    senior = bool(_SENIOR_PLUS_RE.search(seniority_text))

    portal_intern = wider and _portal_type(job) == "Intern"
    # The portal's own employee type. A working-hours "Full-time" elsewhere is
    # not one: internships are full time too.
    portal_regular = wider and _portal_type(job) == "Regular"
    if (
        wider
        and _SEASON_RE.search(title)
        and not new_grad_program
        and (len(_SEASON_RE.findall(title)) > 1 or not _FULL_TIME_SEASON_RE.search(title))
        and not portal_regular
    ):
        wider = False
    cohort = (
        wider
        and not intern_wording
        and not portal_intern
        and (new_grad_program or _graduate_cohort(title))
    )
    # A season beside a graduating class, or on a posting the portal files as
    # Regular, says when the job starts.
    season_is_a_start_date = (
        cohort or (portal_regular and not intern_wording)
    ) and not _source_says_internship(job)
    if portal_intern or (not season_is_a_start_date and is_internship(dict(job))):
        return UNKNOWN if senior else INTERNSHIP
    if _MANAGEMENT_RE.search(title) and not (cohort and _function_manager_only(title)):
        return UNKNOWN
    if _AMBIGUOUS_LEVEL_RE.search(title):
        return UNKNOWN

    stages = set()
    if senior:
        stages.add(SENIOR_PLUS)
    if ladder_associate or _MID_LEVEL_RE.search(title):
        stages.add(MID_LEVEL)
    if (
        new_grad_program
        or _NEW_GRAD_JUNIOR_RE.search(title)
        or _ENTRY_LEVEL_NUMERAL_RE.search(title)
    ):
        stages.add(NEW_GRAD_JUNIOR)
    # The wider wording only fills a gap: a title that already names a level
    # ("Senior Analyst I") keeps the answer it had.
    elif (
        not stages
        and not _NOT_AN_ENTRY_JOB_RE.search(title)
        and not _STAFFS_GRADUATE_HIRING_RE.search(title)
        and (cohort or (wider and not intern_wording and _names_first_job(title)))
    ):
        stages.add(NEW_GRAD_JUNIOR)
    if len(stages) != 1:
        return UNKNOWN
    return stages.pop()


def classify_expanded_career_level(
    job: Mapping[str, object], *, wider: bool = True
) -> str:
    """``classify_career_level`` plus the stage wording of the new role tracks.

    "Summer Analyst" and "Analyst Program" name a stage in finance and
    consulting. This is read only for rows that the new tracks alone can place,
    so what existing users see never depends on it. Anything the ordinary rules
    reject as senior, management, ambiguous or contradictory stays ``unknown``.
    """

    level = classify_career_level(job, wider=wider)
    title = normalize_title(job.get("title"))
    current = taxonomy()
    intern_synonym = any(
        pattern.search(title) for pattern in current.internship_synonyms
    )
    # "Summer Analyst - New Grad" names two stages.
    if level == NEW_GRAD_JUNIOR and intern_synonym:
        return UNKNOWN
    if level != UNKNOWN:
        return level
    seniority_text = _GENERIC_STAFF_RE.sub(" ", _LADDER_ASSOCIATE_RE.sub(" ", title))
    if (
        not title
        or STRONG_INTERNSHIP_RE.search(title)
        or _MANAGEMENT_RE.search(title)
        or _AMBIGUOUS_LEVEL_RE.search(title)
        or _MID_LEVEL_RE.search(title)
        or _SENIOR_PLUS_RE.search(seniority_text)
        or any(pattern.search(title) for pattern in current.not_a_stage)
    ):
        return UNKNOWN
    if intern_synonym:
        return INTERNSHIP
    if any(pattern.search(title) for pattern in current.new_grad_synonyms) or (
        wider and _WIDER_PROGRAMME_SYNONYMS_RE.search(title)
    ):
        return NEW_GRAD_JUNIOR
    return UNKNOWN
