"""Read the places a location text names, and whether two such texts conflict.

Only ``City, Region`` entries are read. Anything else (a placeholder, an
abbreviation, a count such as "2 Locations") is no evidence either way, so it
never separates two sightings. Shared by collection, persistence and the
notification guard.
"""

from __future__ import annotations

import re
import unicodedata

# Letters, combining marks and decimal digits of any script form words in titles
# and text; other numeric symbols (fractions, numerals, circled numbers) do not.
_WORD_CATEGORIES = frozenset(("L", "M"))
_DIGIT_CATEGORY = "Nd"
# One location text can list several places. Punctuation separates entries; the
# words "and"/"or" do so only when an entry does not already read as one place
# ("Trinidad and Tobago" is a country, "Austin, TX and Dallas, TX" a list).
_PLACE_SEPARATOR = re.compile(r"\s*(?:[;\u2022|\n]|\s/\s|\s&\s)\s*")
_PROSE_SEPARATOR = re.compile(r"\s+(?:and|or)\s+", re.IGNORECASE)
_PROSE_WORD = re.compile(r"\b(?:and|or)\b", re.IGNORECASE)
# Place names that contain "and": one place each, never a list. A closed list,
# so any other conjunction inside a location stays unreadable (no evidence).
_COMPOUND_PLACES = re.compile(
    r"\b(?:antigua and barbuda|argyll and bute|bath and north east somerset"
    r"|bosnia and herzegovina|brighton and hove|dumfries and galloway"
    r"|heard island and mcdonald islands|perth and kinross"
    r"|newfoundland and labrador|jammu and kashmir"
    r"|(?:saint|st\.?) kitts and nevis|(?:saint|st\.?) pierre and miquelon"
    r"|(?:saint|st\.?) vincent and the grenadines|s[aã]o tom[eé] and pr[ií]ncipe"
    r"|trinidad and tobago|turks and caicos(?: islands)?|tyne and wear"
    r"|wallis and futuna)\b",
    re.IGNORECASE,
)
_NAME_JOINER = "\ue000"  # a private-use mark: joins a name's words, is no word
_SPACE_RUN = re.compile(r"\s+")
# "WA or OR" names two regions; "OR" alone is Oregon.
_REGION_CONJUNCTION = re.compile(r"\S\s+(?:and|or)\s+\S", re.IGNORECASE)
# Placeholders and anything with digits (zip codes, site numbers) name no place.
_NOT_A_PLACE = re.compile(
    r"\b(?:locations?|remote|hybrid|multiple|various|anywhere|nationwide|worldwide|virtual|flexible|tbd|n/a)\b|\d"
)
# Words that name a country and so say nothing about which place it is.
_COUNTRY_WORDS = frozenset({"us", "usa", "u", "s", "united", "states", "america"})
# A US state is one region, by postal code or by name.
_US_STATES = {
    "al": "alabama",
    "ak": "alaska",
    "az": "arizona",
    "ar": "arkansas",
    "ca": "california",
    "co": "colorado",
    "ct": "connecticut",
    "de": "delaware",
    "fl": "florida",
    "ga": "georgia",
    "hi": "hawaii",
    "id": "idaho",
    "il": "illinois",
    "in": "indiana",
    "ia": "iowa",
    "ks": "kansas",
    "ky": "kentucky",
    "la": "louisiana",
    "me": "maine",
    "md": "maryland",
    "ma": "massachusetts",
    "mi": "michigan",
    "mn": "minnesota",
    "ms": "mississippi",
    "mo": "missouri",
    "mt": "montana",
    "ne": "nebraska",
    "nv": "nevada",
    "nh": "new hampshire",
    "nj": "new jersey",
    "nm": "new mexico",
    "ny": "new york",
    "nc": "north carolina",
    "nd": "north dakota",
    "oh": "ohio",
    "ok": "oklahoma",
    "or": "oregon",
    "pa": "pennsylvania",
    "ri": "rhode island",
    "sc": "south carolina",
    "sd": "south dakota",
    "tn": "tennessee",
    "tx": "texas",
    "ut": "utah",
    "vt": "vermont",
    "va": "virginia",
    "wa": "washington",
    "wv": "west virginia",
    "wi": "wisconsin",
    "wy": "wyoming",
    "dc": "district of columbia",
}


def _regions_agree(first: frozenset | None, second: frozenset | None) -> bool:
    """One city's regions are equal somewhere, or missing on either side."""

    return first is None or second is None or not first.isdisjoint(second)

def _join_compound_places(text: str) -> str:
    return _COMPOUND_PLACES.sub(
        lambda found: re.sub(r"\s+(?:and)\s+", f" {_NAME_JOINER} ", found.group(0), flags=re.IGNORECASE),
        text,
    )

def _squeeze_spacing(text: str) -> str:
    """NFKC text with every whitespace run as one space or one line break, so no
    pattern retries along a run and a listed name is found however it is spaced."""

    return _SPACE_RUN.sub(
        lambda run: "\n" if "\n" in run.group(0) else " ",
        unicodedata.normalize("NFKC", text),
    )

def _places(location: object) -> tuple[tuple[tuple[str, ...], frozenset[frozenset[str]]], ...]:
    places: list[tuple[tuple[str, ...], frozenset[frozenset[str]]]] = []
    text = _squeeze_spacing(str(location or ""))
    for entry in _PLACE_SEPARATOR.split(_join_compound_places(text)):
        if not entry.strip():
            continue
        found = _entry_places(entry)
        if not found:
            return ()
        places.extend(found)
    return tuple(places)

def _entry_places(entry: str) -> tuple[tuple[tuple[str, ...], frozenset[frozenset[str]]], ...]:
    single = _place(entry)
    if single is not None:
        return (single,)
    pieces = _PROSE_SEPARATOR.split(entry)
    if len(pieces) > 1:
        parsed = [_place(piece) for piece in pieces]
        if all(place is not None for place in parsed):
            return tuple(parsed)  # type: ignore[arg-type]
    return ()

def _place(entry: str) -> tuple[tuple[str, ...], frozenset[frozenset[str]]] | None:
    """One ``City, Region`` entry as (city words in order, the region word sets
    it may be known by), else ``None``.

    A third part is usually a country: the region may then be the second part
    alone as well as both. No region word set is ever a subset test, so
    "Toronto, Ontario, Canada" is "Toronto, Ontario" but not "Toronto, Quebec".
    """

    text = unicodedata.normalize("NFKC", entry).strip()
    if not text or _NOT_A_PLACE.search(text.casefold()):
        return None
    parts = [part.strip() for part in text.split(",")]
    if not 2 <= len(parts) <= 3 or not all(parts):
        return None
    if len(parts[0]) <= 3 and parts[0] != parts[0].title():
        return None  # An abbreviation list ("SF", "nyc") or a country code first.
    if _PROSE_WORD.search(parts[0]) or (len(parts) == 3 and _PROSE_WORD.search(parts[1])):
        return None  # Several places in prose, not one city.
    if any(_REGION_CONJUNCTION.search(part) for part in parts[1:]):
        return None  # Which region is not stated.
    city = _word_list(parts[0])
    region = _word_list(", ".join(parts[1:]))
    if not city or not region:
        return None  # No city, or a region that is only punctuation.
    candidates = {frozenset(region) - _COUNTRY_WORDS}
    if len(parts) == 3:
        candidates.add(_words(parts[1]) - _COUNTRY_WORDS)
    return city, frozenset(_state_name(c) for c in candidates if c)

def _fold(text: object) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).casefold()

def _words(text: object) -> frozenset[str]:
    """The distinct words of a title or text, in any script (see ``_word_list``)."""

    return frozenset(_word_list(text))

def _word_list(text: object) -> tuple[str, ...]:
    """The words of a title or text in their order, in any script.

    A word is a maximal run of letters, combining marks and decimal digits after Unicode
    compatibility normalization and case folding, so no letter of any script is
    discarded. No word segmentation is guessed: scripts written without spaces
    (Chinese, Japanese, Thai) give one word per unbroken run, so their titles
    differ whenever those runs differ, and their text compares whole runs
    verbatim and rarely reaches the comparable-text threshold.
    """

    words: list[str] = []
    current: list[str] = []
    for character in _fold(text):
        category = unicodedata.category(character)
        if category[0] in _WORD_CATEGORIES or category == _DIGIT_CATEGORY:
            current.append(character)
        elif current:
            words.append("".join(current))
            current = []
    if current:
        words.append("".join(current))
    return tuple(words)


def _state_name(region: frozenset[str]) -> frozenset[str]:
    if len(region) == 1:
        name = _US_STATES.get(next(iter(region)))
        if name:
            return frozenset(name.split())
    return region


def read_places(location: object) -> tuple:
    """The places a location text names; empty when it cannot be read."""

    return _places(location)


def place_index(places: tuple) -> dict:
    """Each named city with every region it may be known by; ``None`` when one of
    its entries names no region, which matches any."""

    index: dict = {}
    for city, regions in places:
        known = index.setdefault(city, set())
        if not regions:
            index[city] = None
        elif known is not None:
            known.update(regions)
    return {
        city: None if regions is None else frozenset(regions)
        for city, regions in index.items()
    }


def indexes_share_no_place(first: dict, second: dict) -> bool:
    """Two readable place indexes with no city in one agreeing region."""

    # By city, not entry by entry: long lists must not cost their product.
    fewer, more = sorted((first, second), key=len)
    return bool(fewer) and not any(
        city in more and _regions_agree(regions, more[city])
        for city, regions in fewer.items()
    )


def locations_share_no_place(first: object, second: object) -> bool:
    """Both texts are readable and name no common place."""

    return indexes_share_no_place(
        place_index(read_places(first)), place_index(read_places(second))
    )
