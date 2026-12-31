"""Watcher-specific eligibility derived from scored jobs."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import unquote
from typing import Mapping

from internship_signal.domain.eligibility import CATEGORICAL_EXCLUSION_REASONS

DEFAULT_TARGET_ROLES = frozenset({"swe"})
OUTSIDE_US = "outside_us"
LOCATION_US = "us"
LOCATION_AMBIGUOUS = "ambiguous"

SWE_TARGET_TRACKS = {
    "backend",
    "full_stack",
    "frontend",
    "general_swe",
    "platform_infra",
    "data_science",
    "data_engineering",
    "ml_ai",
    "quant_dev",
    "quant_research",
    "cloud",
    "devops",
    "embedded_software",
    "firmware",
    "sdet_qa_automation",
    "technical_product",
    # Deliberate low-priority exceptions: visible, but fit-scored around 20.
    "it_support",
    "solutions_engineering",
}

_US_COUNTRY_ALIASES = frozenset(
    {
        "u s",
        "u s a",
        "united states",
        "united states of america",
        "us",
        "usa",
    }
)
_US_TERRITORY_ALIASES = frozenset(
    {
        "american samoa",
        "guam",
        "northern mariana islands",
        "puerto rico",
        "u s virgin islands",
        "united states virgin islands",
    }
)
_US_STRUCTURED_COUNTRY_CODES = frozenset(
    {"AS", "ASM", "GU", "GUM", "MP", "MNP", "PR", "PRI", "UM", "UMI", "US", "USA", "VI", "VIR"}
)
_FOREIGN_COUNTRY_ALIASES = frozenset(
    line.strip()
    for line in """
afghanistan
albania
algeria
andorra
angola
antigua and barbuda
argentina
armenia
australia
austria
azerbaijan
bahamas
bahrain
bangladesh
barbados
belarus
belgium
belize
benin
bhutan
bolivia
bosnia and herzegovina
botswana
brazil
brunei
bulgaria
burkina faso
burma
burundi
cabo verde
cambodia
cameroon
canada
cape verde
central african republic
chile
china
colombia
comoros
congo
costa rica
cote d ivoire
croatia
cuba
cyprus
czech republic
czechia
denmark
djibouti
dominica
dominican republic
east timor
ecuador
egypt
el salvador
england
equatorial guinea
eritrea
estonia
eswatini
ethiopia
fiji
finland
france
gabon
gambia
germany
ghana
great britain
greece
grenada
guatemala
guinea
guinea bissau
guyana
haiti
honduras
hong kong
hongkong
hungary
iceland
india
indonesia
iran
iraq
ireland
israel
italy
ivory coast
jamaica
japan
kazakhstan
kenya
kiribati
korea
kosovo
kuwait
kyrgyzstan
laos
latvia
lesotho
liberia
libya
liechtenstein
lithuania
luxembourg
macau
madagascar
malawi
malaysia
maldives
mali
malta
marshall islands
mauritania
mauritius
mexico
micronesia
moldova
monaco
mongolia
montenegro
morocco
mozambique
myanmar
namibia
nauru
nepal
netherlands
new zealand
nicaragua
niger
nigeria
north korea
north macedonia
northern ireland
norway
oman
pakistan
palau
palestine
panama
papua new guinea
paraguay
peru
philippines
poland
portugal
qatar
romania
russia
russian federation
rwanda
saint kitts and nevis
saint lucia
saint vincent and the grenadines
samoa
san marino
sao tome and principe
saudi arabia
scotland
senegal
serbia
seychelles
sierra leone
singapore
slovakia
slovenia
solomon islands
somalia
south africa
south korea
south sudan
spain
sri lanka
sudan
suriname
swaziland
sweden
switzerland
syria
taiwan
tajikistan
tanzania
thailand
timor leste
togo
tonga
trinidad and tobago
tunisia
turkey
turkiye
turkmenistan
tuvalu
uganda
uk
ukraine
united arab emirates
united kingdom
uruguay
uzbekistan
vanuatu
vatican city
venezuela
vietnam
viet nam
wales
yemen
zambia
zimbabwe
""".splitlines()
    if line.strip()
)
_FOREIGN_REGION_ALIASES = frozenset(
    {
        "africa",
        "apac",
        "asia",
        "asia pacific",
        "emea",
        "europe",
        "european union",
        "latin america",
        "latam",
        "middle east",
        "oceania",
        "uae",
    }
)
def _names(block: str) -> frozenset[str]:
    return frozenset(line.strip() for line in block.splitlines() if line.strip())


# Boards often write a foreign city with no country. A location is foreign by
# city only when every part of it is a listed city or a qualifier that cannot be
# a US place; one unrecognised part leaves the job visible. These names have no
# US town anyone would post a job in, so they may appear inside a longer part.
_FOREIGN_CITIES = _names(
    """
adliswil
batu kawan
beijing
belo horizonte
bengaluru
bangalore
bintulu
bucharest
chengdu
chennai
cruiserath
da nang
eindhoven
gratkorn
guangzhou
gurgaon
gurugram
hangzhou
hanoi
ho chi minh
hsinchu
hyderabad
istanbul
jakarta
katowice
kuala lumpur
mumbai
nanjing
nijmegen
noida
petah tikva
pomigliano
pune
queretaro
riyadh
rotterdam
sao paulo
seoul
shanghai
shenzhen
suzhou
taguig
taipei
tel aviv
tianjin
tokyo
toronto
vilnius
yokneam
"""
)
# These have US namesakes ("New London", "Paris, TX"), so the part must be
# exactly the city.
_FOREIGN_CITIES_WHOLE_PART = _names(
    """
amsterdam
bangkok
belfast
belgrade
berlin
cambourne
catania
cork
dubai
dublin
edinburgh
gift city
hkg
ldn
linz
london
madrid
manila
milan
montreal
munich
paris
penang
sofia
stockholm
subang
sydney
treviso
valbonne
walldorf
warsaw
zurich
"""
)
# Chinese names seen on boards. Script alone says nothing: boards also write US
# cities in Chinese.
_FOREIGN_CITIES_NON_LATIN = frozenset({"上海", "北京", "深圳", "杭州", "慕尼黑"})
# Qualifiers that name no country of their own, or a region outside the US.
_NEUTRAL_LOCATION_PARTS = frozenset(
    {
        "baden wurttemberg",
        "bc",
        "hybrid",
        "in office",
        "national capital territory",
        "on",
        "on site",
        "onsite",
        "ontario",
        "qc",
        "quebec",
        "slaskie",
        "unknown",
    }
)
# Listed cities that may sit inside a longer part yet also name a US town.
_US_NAMESAKE_STATES = {
    "rotterdam": re.compile(r"\bNY\b|(?i:\bnew york\b)"),
    "toronto": re.compile(r"\b(?:IA|KS|OH|SD)\b|(?i:\b(?:iowa|kansas|ohio|south dakota)\b)"),
}
# Places a line lists apart from each other. A comma is not one of these: it also
# joins a city to its region.
_PLACE_SPLIT_RE = re.compile(r"[;|/\u2022]|(?<![,\s])\s+(?:OR|or)\s+")
# These join places too, but also sit inside one address ("Tyne and Wear"), so
# they separate only where there is no comma.
_PLACE_JOIN_RE = re.compile(r"&|\+(?!\s*\d)|\s+(?i:and)\s+")
# US cities that stand for themselves in a list of foreign cities.
_UNMISTAKABLE_US_CITIES = frozenset({"new york", "new york city", "nyc", "san francisco"})
# A US town that shares a country's name, seen on stored postings. The state must
# follow: "Malta" alone is the country. Matched on normalized text.
_NAMESAKE_TOWN_RE = re.compile(r"\bmalta (?:ny|new york)\b")
_US_STATE_CODES = frozenset(
    """
AK AL AR AZ CA CO CT DC DE FL GA HI IA ID IL IN KS KY LA MA MD ME MI MN MO MS
MT NC ND NE NH NJ NM NV NY OH OK OR PA RI SC SD TN TX UT VA VT WA WI WV WY
""".split()
)
_LOCATION_PART_SPLIT_RE = re.compile(r"[,;|/\u2022]|(?<![,\s])\s+(?:OR|or)\s+")
# "&", "+" and "and" join two places as surely as a comma does. "+2 more" is not
# a join: it counts places the line leaves out.
_CITY_PART_SPLIT_RE = re.compile(
    _LOCATION_PART_SPLIT_RE.pattern + r"|&|\+(?!\s*\d)|\s+(?i:and)\s+"
)
# Dashes and brackets set an office code, a site name or a second place apart.
_CITY_SEGMENT_SPLIT_RE = re.compile(r"[-\u2010-\u2015:()\[\]{}]")
_US_STATE_NAMES = _names(
    """
alabama
alaska
arizona
arkansas
california
colorado
connecticut
delaware
district of columbia
florida
georgia
hawaii
idaho
illinois
indiana
iowa
kansas
kentucky
louisiana
maine
maryland
massachusetts
michigan
minnesota
mississippi
missouri
montana
nebraska
nevada
new hampshire
new jersey
new mexico
new york
north carolina
north dakota
ohio
oklahoma
oregon
pennsylvania
rhode island
south carolina
south dakota
tennessee
texas
utah
vermont
virginia
washington
west virginia
wisconsin
wyoming
"""
)
# US cities that boards write beside another place. Only used to keep a posting
# visible, never to exclude one.
_US_CITIES = _names(
    """
arlington
atlanta
austin
bay area
bellevue
boston
brooklyn
charlotte
chicago
cupertino
dallas
denver
detroit
durham
houston
irvine
jersey city
los angeles
manhattan
mclean
menlo park
miami
minneapolis
mountain view
nashville
new york city
nyc
palo alto
philadelphia
phoenix
pittsburgh
plano
portland
raleigh
redmond
redwood city
salt lake city
san diego
san francisco
san francisco bay area
san jose
san mateo
santa clara
seattle
sf
sf bay area
silicon valley
sunnyvale
washington d c
washington dc
"""
)
_ZIP_RE = re.compile(r"(?<!\d)\d{5}(?!\d)")
_ZIP_PLUS_FOUR_RE = re.compile(r"(?<!\d)\d{5}-\d{4}(?!\d)")
_UNNAMED_PLACES_RE = re.compile(r"(?i)\b(?:more|others?|locations?|sites?|offices?|cities)\b")
# "City, Region, CC, postcode", as SuccessFactors writes it.
_CITY_REGION_COUNTRY_POSTCODE_RE = re.compile(
    r"\s*([^,]+),[^,]+,\s*([A-Z]{2})\s*,\s*[A-Z0-9 -]*\d[A-Z0-9 -]*"
)
_ISO_ALPHA2_CODES = frozenset(
    """
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL
BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV
CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD
GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM
IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK
LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW
MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR
PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS
ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY
UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split()
)
_ISO_ALPHA3_CODES = frozenset(
    """
ABW AFG AGO AIA ALA ALB AND ARE ARG ARM ASM ATA ATF ATG AUS AUT AZE BDI BEL
BEN BES BFA BGD BGR BHR BHS BIH BLM BLR BLZ BMU BOL BRA BRB BRN BTN BVT BWA
CAF CAN CCK CHE CHL CHN CIV CMR COD COG COK COL COM CPV CRI CUB CUW CXR CYM
CYP CZE DEU DJI DMA DNK DOM DZA ECU EGY ERI ESH ESP EST ETH FIN FJI FLK FRA
FRO FSM GAB GBR GEO GGY GHA GIB GIN GLP GMB GNB GNQ GRC GRD GRL GTM GUF GUM
GUY HKG HMD HND HRV HTI HUN IDN IMN IND IOT IRL IRN IRQ ISL ISR ITA JAM JEY
JOR JPN KAZ KEN KGZ KHM KIR KNA KOR KWT LAO LBN LBR LBY LCA LIE LKA LSO LTU
LUX LVA MAC MAF MAR MCO MDA MDG MDV MEX MHL MKD MLI MLT MMR MNE MNG MNP MOZ
MRT MSR MTQ MUS MWI MYS MYT NAM NCL NER NFK NGA NIC NIU NLD NOR NPL NRU NZL
OMN PAK PAN PCN PER PHL PLW PNG POL PRI PRK PRT PRY PSE PYF QAT REU ROU RUS
RWA SAU SDN SEN SGP SGS SHN SJM SLB SLE SLV SMR SOM SPM SRB SSD STP SUR SVK
SVN SWE SWZ SXM SYC SYR TCA TCD TGO THA TJK TKL TKM TLS TON TTO TUN TUR TUV
TWN TZA UGA UKR UMI URY USA UZB VAT VCT VEN VGB VIR VNM VUT WLF WSM YEM ZAF
ZMB ZWE
""".split()
)
_COUNTRY_KEYS = frozenset(
    {
        "addresscountry",
        "country",
        "countrycode",
        "countryname",
    }
)
_LOCATION_CONTAINER_KEYS = frozenset(
    {
        "joblocation",
        "joblocations",
        "location",
        "locationdata",
        "locations",
        "normalizedlocation",
        "normalizedlocations",
        "primarylocation",
        "rawlocation",
        "rawlocations",
        "remotelocation",
        "remotelocations",
        "remotestatus",
        "workplacelocation",
        "workplacelocations",
    }
)
_LOCATION_TEXT_KEYS = frozenset(
    {
        "address",
        "city",
        "displayname",
        "formatted",
        "label",
        "name",
        "region",
        "regionname",
    }
)
_METADATA_CONTAINER_KEYS = frozenset(
    {
        "extra",
        "jobmetadata",
        "metadata",
        "postingmetadata",
        "sourcedetails",
        "sourcemetadata",
    }
)
_DESCRIPTION_LOCATION_CONTEXT_RE = re.compile(
    r"\b(?:based|located|location|office|offices|on site|onsite|team in|work in)\b"
)
_DESCRIPTION_SPLIT_RE = re.compile(r"[\n.!?;]+")
_US_DESCRIPTION_ALIASES = _US_COUNTRY_ALIASES - {"us"}
_DESCRIPTION_SOURCE = "description location context"
_LISTED_US_PLACE = "A United States place is listed"


@dataclass(frozen=True)
class LocationDecision:
    """Conservative U.S.-location decision for the watcher eligibility gate."""

    status: str
    reason: str | None
    explanation: str


@dataclass(frozen=True)
class _LocationEvidence:
    source: str
    text_values: tuple[str, ...] = ()
    structured_countries: tuple[str, ...] = ()
    allow_bare_us: bool = True


@dataclass(frozen=True)
class _EvidenceMatch:
    status: str
    source: str
    value: str


def assess_us_location(job: Mapping[str, object]) -> LocationDecision:
    """Classify only reliable country evidence; ambiguous locations pass.

    Structured country values take precedence over text within the same
    location object. Any separate explicit U.S. option still wins for a
    multi-location role. State abbreviations are intentionally ignored because
    they collide with foreign regions such as Madrid, MD and Schiphol, NH.
    """

    evidence: list[_LocationEvidence] = []
    _collect_metadata_evidence(job, "", evidence, recurse=False)
    evidence.extend(_description_location_evidence(job.get("description")))

    matches = [
        match
        for item in evidence
        if (match := _classify_evidence(item)) is not None
    ]
    us_matches = [match for match in matches if match.status == LOCATION_US]
    foreign_matches = [match for match in matches if match.status == OUTSIDE_US]

    if us_matches:
        detail = _format_evidence_match(us_matches[0])
        explanation = (
            f"At least one explicit United States location is available ({detail}); "
            "other non-U.S. evidence does not override it."
            if foreign_matches
            else f"Explicit United States location evidence found ({detail})."
        )
        return LocationDecision(LOCATION_US, None, explanation)
    if not foreign_matches:
        fields = [value for item in evidence if item.allow_bare_us for value in item.text_values]
        if _names_only_foreign_places(fields):
            foreign_matches = [_EvidenceMatch(OUTSIDE_US, "location", ", ".join(fields))]
    if foreign_matches:
        structured = any(item.structured_countries for item in evidence)
        from_location = any(
            match.source != _DESCRIPTION_SOURCE for match in foreign_matches
        )
        place = "" if structured else _listed_us_place(job.get("location"))
        if place and (from_location or not _places_the_role_abroad(job.get("description"))):
            return LocationDecision(
                LOCATION_US,
                None,
                f'{_LISTED_US_PLACE} ("{place[:140]}"); '
                "other non-U.S. evidence does not override it.",
            )
        detail = _format_evidence_match(foreign_matches[0])
        return LocationDecision(
            OUTSIDE_US,
            OUTSIDE_US,
            f"Explicit non-United States country or region evidence found ({detail}).",
        )
    return LocationDecision(
        LOCATION_AMBIGUOUS,
        None,
        "Location is missing or does not clearly establish a country; retained for review.",
    )


_COUNTED_LOCATIONS_RE = re.compile(r"\s*\d+\s+locations?\s*", re.IGNORECASE)
# Workday posting addresses name the posting's first location: /job/<place>/<title>.
_WORKDAY_PLACE_RE = re.compile(
    r"https://[^/]*\.myworkday(?:jobs|site)\.com/(?:[^?#]*/)?job/([^/?#]+)/[^/?#]+"
)


def primary_location_abroad(location: object, application_url: object) -> str:
    """The place a listing's address names, where the listing does not.

    Workday writes only a count ("2 Locations") for a posting open in several
    places, while its address still names the first one. That place is returned,
    as words, when it is clearly outside the United States, and "" otherwise. It
    does not show that the other places are abroad too, so it is no reason to
    reject the posting.

    An address writes a space and a comma alike as one hyphen, so it is read both
    ways. Where only the reading with spaces is outside the United States, as for
    "Tel-Aviv", one listed city must be all the address names after country
    codes: "Little-Tokyo", "Seattle-Toronto" and "Pune-Maharashtra" are not
    enough.
    """

    if not _COUNTED_LOCATIONS_RE.fullmatch(str(location or "")):
        return ""
    found = _WORKDAY_PLACE_RE.match(str(application_url or ""))
    if found is None:
        return ""
    place = unquote(found[1])
    if place.split("-")[-1] in _US_STATE_CODES:
        return ""
    words = place.replace("-", " ")
    if assess_us_location({"location": words}).status != OUTSIDE_US:
        return ""
    punctuated = re.sub(r"(?<! )-(?! )", ", ", re.sub(r"-{2,}", " - ", place))
    if assess_us_location({"location": punctuated}).status != OUTSIDE_US:
        names = words.split()
        while names and names[0] in _ISO_ALPHA2_CODES:
            names.pop(0)
        city = _normalize_location_text(" ".join(names)).removesuffix(" city")
        if city not in _FOREIGN_CITIES | _FOREIGN_CITIES_WHOLE_PART:
            return ""
    return " ".join(words.split())


# A description sentence speaks of the role's own place, not the company's.
_ROLE_SENTENCE_RE = re.compile(
    r"\b(?:role|position|job|internship|intern|opportunity|you will|you ll)\b"
    r"|^(?:based|located) in\b|^(?:job |work |primary )?locations?\b"
)
# This very role's place, or the right to work it requires.
_ROLE_IS_BASED_RE = re.compile(
    r"\bthis (?:position|role|job|internship) (?:is|will be) (?:primarily )?"
    r"(?:based|located) (?:in|at|out of)\b"
    r"|\byou must (?:be )?(?:permitted|authori[sz]ed|eligible) to work in\b"
)
_US_IN_SENTENCE_RE = re.compile(r"\b(?:US|USA|U\.S\.(?:A\.)?|(?i:united states))(?![A-Za-z])")
_DENIED_US_CODE_RE = re.compile(r"\b(?i:not|no|outside|except|excluding)\b[^.;]{0,40}?\bUS\b")
_PHRASE_SPLIT_RE = re.compile(r";|\s+(?i:and|or)\s+")
_DENIED_US_RE = re.compile(
    r"\b(?:not|no|outside|except|excluding)\b(?: [a-z0-9]+){0,5}? (?:usa|u s a|united states)\b"
)
_STATE_AND_ZIP_RE = re.compile(r"\b([A-Z]{2}) \d{5}(?!\d)")


def us_location_stated(location: object, description: object) -> bool:
    """Whether a listing itself shows a United States location, for one that
    something else (its address) places abroad.

    Its places decide where they can: the country, or a US city or state. Where
    they settle nothing, as a bare count does, a description sentence about the
    role that names the country also does, unless it denies it.
    """

    places = assess_us_location({"location": location}).status
    if places != LOCATION_AMBIGUOUS:
        return places == LOCATION_US
    if _names_us_city_or_state(location):
        return True
    sentences = [
        sentence
        for sentence in _DESCRIPTION_SPLIT_RE.split(str(description or ""))
        if (words := _normalize_location_text(sentence))
        and _ROLE_SENTENCE_RE.search(words)
        and not _DENIED_US_RE.search(words)
    ]
    return assess_us_location({"description": "\n".join(sentences)}).status == LOCATION_US


def _names_us_city_or_state(location: object) -> bool:
    """Positive evidence of a US place, short of naming the country.

    A state code that is also a country code ("CA", "MD") proves nothing, nor
    do "Georgia", or the codes "NH" and "WA" that foreign regions share (Noord
    Holland, Western Australia). Another state code does not count beside a
    listed foreign city.
    """

    for place in str(location or "").split(";"):
        # "DE 10115" may be a German postcode.
        if any(code in _US_STATE_CODES - {"DE"} for code in _STATE_AND_ZIP_RE.findall(place)):
            return True
        parts = _CITY_PART_SPLIT_RE.split(place)
        segments = [s.strip() for part in parts for s in _CITY_SEGMENT_SPLIT_RE.split(part)]
        # "San Francisco,CRI" names its country by code, and it is not this one.
        foreign = (_ISO_ALPHA2_CODES | _ISO_ALPHA3_CODES) - _US_STATE_CODES
        if (foreign - _US_STRUCTURED_COUNTRY_CODES).intersection(segments):
            continue
        names = {_normalize_location_text(segment) for segment in segments}
        if names & (_US_CITIES | _US_STATE_NAMES - {"georgia"}):
            return True
        codes = _US_STATE_CODES - _ISO_ALPHA2_CODES - {"NH", "WA"}
        if codes.intersection(segments) and not any(_is_foreign_city(part) for part in parts):
            return True
    return False


def _listed_us_place(location: object) -> str:
    """The first place in a location line that is credibly in the United States.

    Each place is judged on its own, so a foreign one beside it proves nothing
    about it. A listed US city before its state always counts. So does anything
    else that names a US city or state, unless the place also names somewhere
    abroad, or the list has a bare country that may be its own ("San Jose; Costa
    Rica"). New York and San Francisco also stand for themselves as a whole place,
    or in a list of foreign cities.
    """

    if not isinstance(location, str):
        return ""
    places = [
        place
        for line in _PLACE_SPLIT_RE.split(location)
        for place in ([line] if "," in line else _PLACE_JOIN_RE.split(line))
    ]
    beside_a_country = any(
        _normalize_location_text(p) in _FOREIGN_COUNTRY_ALIASES for p in places
    )
    for place in places:
        foreign = _names_a_foreign_place(place)
        entries = [entry.strip() for entry in place.split(",")]
        cities_abroad = sum(_is_foreign_city(entry) for entry in entries)
        for entry, following in zip(entries, [*entries[1:], ""]):
            # "Toronto, Canada and San Francisco, CA" joins two addresses.
            entry = _PLACE_JOIN_RE.split(entry)[-1].strip()
            following = _PLACE_JOIN_RE.split(following)[0].strip()
            name = _normalize_location_text(entry)
            if name in _US_CITIES | _UNMISTAKABLE_US_CITIES and (
                following in _US_STATE_CODES
                or _normalize_location_text(following) in _US_STATE_NAMES
            ):
                return f"{entry}, {following}"
            if name in _UNMISTAKABLE_US_CITIES and (
                cities_abroad >= 2 or (not foreign and len(entries) == 1)
            ):
                return entry
        if not foreign and not beside_a_country and _names_us_city_or_state(place):
            return place.strip()
    return ""


def _names_a_foreign_place(place: str) -> bool:
    return _contains_foreign_location(_normalize_location_text(place)) or any(
        _is_foreign_city(part) for part in _CITY_PART_SPLIT_RE.split(place)
    )


def _places_the_role_abroad(description: object) -> bool:
    """Whether a sentence says this very role is based somewhere else.

    Other offices, teams, salary notes and export rules say nothing about where
    the role is; "This position is based in Taiwan" does, and so does "You must
    be permitted to work in Ireland".
    """

    for sentence in _DESCRIPTION_SPLIT_RE.split(str(description or "")):
        words = _normalize_location_text(sentence)
        if (
            _ROLE_IS_BASED_RE.search(words)
            and _contains_foreign_location(words)
            and not _sentence_names_the_us(sentence, words)
        ):
            return True
    return False


def _sentence_names_the_us(sentence: str, words: str) -> bool:
    """A US place in a sentence that places the role: "US" itself (not the
    pronoun, and not "not open to US applicants"), a state, New York or San
    Francisco, or a listed city whose own phrase names no foreign country
    ("San Jose, Costa Rica" does)."""

    if _DENIED_US_RE.search(words) or _DENIED_US_CODE_RE.search(sentence):
        return False
    if _US_IN_SENTENCE_RE.search(sentence):
        return True
    if _contains_alias(words, (_US_STATE_NAMES - {"georgia"}) | _UNMISTAKABLE_US_CITIES):
        return True
    return any(
        _contains_alias(phrase, _US_CITIES) and not _contains_foreign_location(phrase)
        for phrase in map(_normalize_location_text, _PHRASE_SPLIT_RE.split(sentence))
    )


def relies_on_listed_us_place(location: str, description: str) -> bool:
    """Whether a posting may be visible only because of the listed-place rules."""

    decision = assess_us_location({"location": location, "description": description})
    if decision.status == OUTSIDE_US:
        return False
    if decision.explanation.startswith(_LISTED_US_PLACE):
        return True
    # The town, which was read as the country wherever it was named.
    if _NAMESAKE_TOWN_RE.search(_normalize_location_text(location)):
        return True
    return assess_us_location({"location": location}).status != LOCATION_US and any(
        _NAMESAKE_TOWN_RE.search(words) and _DESCRIPTION_LOCATION_CONTEXT_RE.search(words)
        for words in map(_normalize_location_text, _DESCRIPTION_SPLIT_RE.split(description))
    )


def determine_watcher_eligibility(
    job: dict,
    target_roles: set[str] | frozenset[str] = DEFAULT_TARGET_ROLES,
    *,
    apply_student_restrictions: bool = True,
) -> dict:
    """Return the watcher gate result for a scored job.

    The backend scorer owns the hard role-track decision. This wrapper applies
    the active watcher's target role set so a broad `swe` target can include
    strong software-adjacent tracks such as data engineering, ML, and quant dev.
    """

    score = job.get("score") or {}
    role_cls = job.get("role_classification") or {}
    role = role_cls.get("role")
    role_track = score.get("role_track") or role_cls.get("role_track") or role or "unknown"
    fit_score = _int_score(score.get("fit_score", score.get("total", 0)))
    student = job.get("student_eligibility") or score.get("student_eligibility") or {}
    if not isinstance(student, Mapping):
        student = {}
    raw_student_reason = student.get("exclusion_reason")
    student_reason = (
        raw_student_reason
        if apply_student_restrictions
        and raw_student_reason in CATEGORICAL_EXCLUSION_REASONS
        else None
    )
    student_fields = {
        "categorical_evaluation_applied": apply_student_restrictions,
        "eligibility_exclusion_reason": (
            str(student_reason) if student_reason in CATEGORICAL_EXCLUSION_REASONS else None
        ),
        "eligibility_evidence_source": (
            student.get("evidence_source")
            if apply_student_restrictions
            else None
        ),
        "eligibility_evidence": (
            student.get("evidence")
            if apply_student_restrictions
            else None
        ),
        "eligibility_explanation": (
            student.get("explanation")
            if apply_student_restrictions
            else (
                "Categorical student restrictions were not evaluated because "
                "the posting is not an open internship or student program."
            )
        ),
        "eligibility_mandatory_language_detected": (
            bool(student.get("mandatory_language_detected"))
            if apply_student_restrictions
            else False
        ),
        "eligibility_negation_detected": (
            bool(student.get("negation_detected"))
            if apply_student_restrictions
            else False
        ),
        "eligibility_mixed_eligibility_detected": (
            bool(student.get("mixed_eligibility_detected"))
            if apply_student_restrictions
            else False
        ),
    }
    location = assess_us_location(job)
    if student_reason in CATEGORICAL_EXCLUSION_REASONS:
        return {
            "watcher_eligible": False,
            "fit_score": 0,
            "eligible_reason": None,
            "ineligible_reason": student_reason,
            "location_status": location.status,
            "location_explanation": location.explanation,
            **student_fields,
        }
    if location.reason == OUTSIDE_US:
        return {
            "watcher_eligible": False,
            "fit_score": 0,
            "eligible_reason": None,
            "ineligible_reason": OUTSIDE_US,
            "location_status": location.status,
            "location_explanation": location.explanation,
            **student_fields,
        }
    degree_eligible = job.get("degree_eligible", score.get("degree_eligible", True))
    if degree_eligible is False and apply_student_restrictions:
        reason = (
            job.get("degree_ineligible_reason")
            or score.get("degree_ineligible_reason")
            or "Graduate/PhD-level internship outside undergraduate target."
        )
        return {
            "watcher_eligible": False,
            "fit_score": 0,
            "eligible_reason": None,
            "ineligible_reason": reason,
            "location_status": location.status,
            "location_explanation": location.explanation,
            **student_fields,
        }
    scorer_eligible = bool(score.get("watcher_eligible", fit_score > 0))

    target_match = role in target_roles
    if "swe" in target_roles and role_track in SWE_TARGET_TRACKS:
        target_match = True

    watcher_eligible = bool(scorer_eligible and target_match and fit_score > 0)
    if watcher_eligible:
        return {
            "watcher_eligible": True,
            "fit_score": fit_score,
            "eligible_reason": score.get("fit_explanation") or f"{role_track} matches watcher target roles.",
            "ineligible_reason": None,
            "location_status": location.status,
            "location_explanation": location.explanation,
            **student_fields,
        }

    reason = score.get("watcher_ineligible_reason")
    if (
        not apply_student_restrictions
        and (
            raw_student_reason in CATEGORICAL_EXCLUSION_REASONS
            or reason in CATEGORICAL_EXCLUSION_REASONS
        )
    ):
        reason = None
    if not reason and not target_match:
        reason = f"{role_track} does not match watcher target roles."
    if not reason:
        reason = "Role is outside the watcher target profile."
    return {
        "watcher_eligible": False,
        "fit_score": 0,
        "eligible_reason": None,
        "ineligible_reason": reason,
        "location_status": location.status,
        "location_explanation": location.explanation,
        **student_fields,
    }


def _collect_metadata_evidence(
    value: object,
    path: str,
    evidence: list[_LocationEvidence],
    *,
    recurse: bool,
) -> None:
    if not isinstance(value, Mapping):
        return

    country_values: list[str] = []
    location_items: list[tuple[str, object]] = []
    for key, nested in value.items():
        token = _key_token(key)
        nested_path = f"{path}.{key}" if path else str(key)
        if token in _COUNTRY_KEYS and nested is not None:
            country_values.extend(_string_values(nested))
        elif token in _LOCATION_CONTAINER_KEYS:
            location_items.append((nested_path, nested))

    if country_values:
        text_values = [
            text
            for _nested_path, nested in location_items
            for text in _location_text_values(nested)
        ]
        evidence.append(
            _LocationEvidence(
                source=path or "job metadata",
                text_values=tuple(text_values),
                structured_countries=tuple(country_values),
            )
        )
    else:
        for nested_path, nested in location_items:
            _append_location_evidence(nested, nested_path, evidence)

    for key, nested in value.items():
        token = _key_token(key)
        if token in _COUNTRY_KEYS or token in _LOCATION_CONTAINER_KEYS:
            continue
        if not isinstance(nested, (Mapping, list, tuple, set, frozenset)):
            continue
        if recurse or token in _METADATA_CONTAINER_KEYS:
            nested_path = f"{path}.{key}" if path else str(key)
            _walk_metadata_value(nested, nested_path, evidence)


def _walk_metadata_value(
    value: object,
    path: str,
    evidence: list[_LocationEvidence],
) -> None:
    if isinstance(value, (list, tuple, set, frozenset)):
        for index, nested in enumerate(value):
            _walk_metadata_value(nested, f"{path}[{index}]", evidence)
    elif isinstance(value, Mapping):
        _collect_metadata_evidence(value, path, evidence, recurse=True)


def _append_location_evidence(
    value: object,
    source: str,
    evidence: list[_LocationEvidence],
) -> None:
    if value is None:
        return
    if isinstance(value, str):
        if value.strip():
            evidence.append(_LocationEvidence(source=source, text_values=(value,)))
        return
    if isinstance(value, Mapping):
        countries: list[str] = []
        texts: list[str] = []
        nested_locations: list[tuple[str, object]] = []
        for key, nested in value.items():
            token = _key_token(key)
            nested_source = f"{source}.{key}"
            if token in _COUNTRY_KEYS and nested is not None:
                countries.extend(_string_values(nested))
            elif token in _LOCATION_TEXT_KEYS:
                texts.extend(_location_text_values(nested))
            elif token in _LOCATION_CONTAINER_KEYS:
                nested_locations.append((nested_source, nested))
        if countries or texts:
            evidence.append(
                _LocationEvidence(
                    source=source,
                    text_values=tuple(texts),
                    structured_countries=tuple(countries),
                )
            )
        for nested_source, nested in nested_locations:
            _append_location_evidence(nested, nested_source, evidence)
        for key, nested in value.items():
            token = _key_token(key)
            if token in _COUNTRY_KEYS | _LOCATION_TEXT_KEYS | _LOCATION_CONTAINER_KEYS:
                continue
            if isinstance(nested, (Mapping, list, tuple, set, frozenset)):
                _walk_metadata_value(nested, f"{source}.{key}", evidence)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for index, nested in enumerate(value):
            _append_location_evidence(nested, f"{source}[{index}]", evidence)


def _location_text_values(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, Mapping):
        values: list[str] = []
        for key, nested in value.items():
            if _key_token(key) in _LOCATION_TEXT_KEYS | _LOCATION_CONTAINER_KEYS:
                values.extend(_location_text_values(nested))
        return values
    if isinstance(value, (list, tuple, set, frozenset)):
        return [text for nested in value for text in _location_text_values(nested)]
    return []


def _string_values(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple, set, frozenset)):
        return [text for nested in value for text in _string_values(nested)]
    if value is None or isinstance(value, Mapping):
        return []
    text = str(value).strip()
    return [text] if text else []


def _description_location_evidence(value: object) -> list[_LocationEvidence]:
    if not isinstance(value, str) or not value.strip():
        return []
    evidence: list[_LocationEvidence] = []
    for segment in _DESCRIPTION_SPLIT_RE.split(value):
        normalized = _normalize_location_text(segment)
        if not normalized or not _DESCRIPTION_LOCATION_CONTEXT_RE.search(normalized):
            continue
        has_us = _contains_alias(
            normalized,
            _US_DESCRIPTION_ALIASES | _US_TERRITORY_ALIASES,
        )
        if not has_us and not _contains_foreign_location(normalized):
            continue
        evidence.append(
            _LocationEvidence(
                source=_DESCRIPTION_SOURCE,
                text_values=(segment.strip(),),
                allow_bare_us=False,
            )
        )
    return evidence


def _classify_evidence(evidence: _LocationEvidence) -> _EvidenceMatch | None:
    structured_matches = [
        _EvidenceMatch(status, evidence.source, value)
        for value in evidence.structured_countries
        if (status := _structured_country_status(value)) is not None
    ]
    us_match = next(
        (match for match in structured_matches if match.status == LOCATION_US),
        None,
    )
    if us_match is not None:
        return us_match
    foreign_match = next(
        (match for match in structured_matches if match.status == OUTSIDE_US),
        None,
    )
    if foreign_match is not None:
        return foreign_match

    for value in evidence.text_values:
        status = _text_location_status(value, allow_bare_us=evidence.allow_bare_us)
        if status == LOCATION_US:
            return _EvidenceMatch(status, evidence.source, value)
    for value in evidence.text_values:
        status = _text_location_status(value, allow_bare_us=evidence.allow_bare_us)
        if status == OUTSIDE_US:
            return _EvidenceMatch(status, evidence.source, value)
    return None


def _text_location_status(value: object, *, allow_bare_us: bool) -> str | None:
    normalized = _normalize_location_text(value)
    us_aliases = _US_COUNTRY_ALIASES if allow_bare_us else _US_DESCRIPTION_ALIASES
    if _contains_alias(normalized, us_aliases | _US_TERRITORY_ALIASES):
        return LOCATION_US
    # Only in a location field: a description may name the town as a head office.
    if allow_bare_us and _NAMESAKE_TOWN_RE.search(normalized):
        return LOCATION_US
    prefix_match = re.match(r"^\s*([A-Za-z]{3})\s*(?:[-\u2013\u2014|:/])", str(value or ""))
    if prefix_match:
        prefix_status = _structured_country_status(prefix_match.group(1))
        if prefix_status is not None:
            return prefix_status
    # "PRC, Shanghai" is how some boards write China. Only as a leading country:
    # alone, PRC is also a US airport code.
    if re.match(r"\s*PRC\s*,", str(value or "")):
        return OUTSIDE_US
    if _contains_foreign_location(normalized):
        return OUTSIDE_US
    return None


def _names_only_foreign_places(values: list[str]) -> bool:
    """Whether every location field names listed foreign cities and nothing else."""

    found = False
    for value in values:
        formatted = _CITY_REGION_COUNTRY_POSTCODE_RE.fullmatch(value)
        if formatted:
            city, country = formatted.groups()
            # A state code is also a country code (DE, IN, MA): then the city decides.
            if country not in _US_STRUCTURED_COUNTRY_CODES and (
                _is_foreign_city(city)
                or (country in _ISO_ALPHA2_CODES and country not in _US_STATE_CODES)
            ):
                found = True
                continue
        for part in _CITY_PART_SPLIT_RE.split(value):
            if _is_foreign_city(part):
                found = True
            elif not _is_neutral_location_part(part):
                return False
    return found


def _is_foreign_city(part: str) -> bool:
    if part.strip() in _FOREIGN_CITIES_NON_LATIN:
        return True
    normalized = _normalize_location_text(part)
    if any(
        _contains_alias(normalized, frozenset({city})) and state.search(part)
        for city, state in _US_NAMESAKE_STATES.items()
    ):
        return False
    # "CORK 01" is an office number after the city.
    if re.sub(r"(?: \d+)+$", "", normalized) in _FOREIGN_CITIES_WHOLE_PART:
        return True
    # Inside a longer part the rest is an office code or a site name
    # ("IN-Bangalore (3811)"), unless a piece of it names a US place.
    return _contains_alias(normalized, _FOREIGN_CITIES) and not any(
        _names_a_us_place(segment) for segment in _CITY_SEGMENT_SPLIT_RE.split(part)
    )


def _names_a_us_place(segment: str) -> bool:
    # A state code that is also a country code ("CA", "IN", "IL") proves nothing.
    return (
        segment.strip() in _US_STATE_CODES - _ISO_ALPHA2_CODES
        or _normalize_location_text(segment) in _US_STATE_NAMES | _US_CITIES
    )


def _is_us_postal_part(text: str) -> bool:
    """A state beside a ZIP code, or a ZIP+4 code: "CA 94568", "43140-1234"."""

    if _ZIP_PLUS_FOUR_RE.search(text):
        return True
    normalized = _normalize_location_text(text)
    return _ZIP_RE.search(text) is not None and (
        any(word.upper() in _US_STATE_CODES for word in normalized.split())
        or _contains_alias(normalized, _US_STATE_NAMES)
    )


def _is_neutral_location_part(part: str) -> bool:
    text = part.strip()
    if not text:
        return True
    if len(text) <= 10 and any(character.isdigit() for character in text):
        # An office number or a foreign postcode, not a US one and not "+2 more".
        return not (_is_us_postal_part(text) or _UNNAMED_PLACES_RE.search(text))
    if text in _ISO_ALPHA2_CODES or text in _ISO_ALPHA3_CODES:
        return text not in _US_STRUCTURED_COUNTRY_CODES and text not in _US_STATE_CODES
    return _normalize_location_text(text) in _NEUTRAL_LOCATION_PARTS


def _format_evidence_match(match: _EvidenceMatch) -> str:
    value = re.sub(r"\s+", " ", match.value).strip()
    if len(value) > 140:
        if match.source == _DESCRIPTION_SOURCE:
            value = "..." + value[-137:].lstrip()
        else:
            value = value[:137].rstrip() + "..."
    return f'{match.source}: "{value}"'


def _key_token(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _structured_country_status(value: object) -> str | None:
    normalized = _normalize_location_text(value)
    compact = normalized.replace(" ", "").upper()
    if normalized in _US_COUNTRY_ALIASES or normalized in _US_TERRITORY_ALIASES:
        return LOCATION_US
    if compact in _US_STRUCTURED_COUNTRY_CODES:
        return LOCATION_US
    if compact in _ISO_ALPHA2_CODES or compact in _ISO_ALPHA3_CODES:
        return OUTSIDE_US
    if _contains_alias(normalized, _FOREIGN_COUNTRY_ALIASES):
        return OUTSIDE_US
    return None


def _contains_foreign_location(normalized: str) -> bool:
    # "New Mexico" without explicit country text is deliberately ambiguous, and
    # "Malta, NY" is a town in New York.
    without_us_state = _NAMESAKE_TOWN_RE.sub(" ", re.sub(r"\bnew mexico\b", " ", normalized))
    return _contains_alias(
        without_us_state,
        _FOREIGN_COUNTRY_ALIASES | _FOREIGN_REGION_ALIASES,
    )


@lru_cache(maxsize=None)
def _alias_pattern(aliases: frozenset[str]) -> re.Pattern[str]:
    """One pattern for "any of these aliases as whole words"."""

    return re.compile(" (?:" + "|".join(map(re.escape, sorted(aliases))) + ") ")


def _contains_alias(normalized: str, aliases: frozenset[str]) -> bool:
    return bool(aliases) and _alias_pattern(aliases).search(f" {normalized} ") is not None


def _normalize_location_text(value: object) -> str:
    text = str(value or "").casefold()
    if not text.isascii():
        text = unicodedata.normalize("NFKD", text)
        text = "".join(character for character in text if not unicodedata.combining(character))
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _int_score(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
