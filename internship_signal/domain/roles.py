"""The role taxonomy: what profession a posting is, apart from who posts it.

``role_taxonomy.json`` is the one place the tracks, their labels and their
title rules live. The hosted mapper, the preference validator and the API that
feeds the interface all read it through this module.

``legacy`` tracks are the categories the technical classifier already assigns
to ``role_id``; nothing here changes how those are assigned. The other tracks
are read from the posting title alone and are deliberately conservative: a
title that only says "Analyst", "Associate", "Operations Intern" or "Engineer"
names no profession and gets none.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

TAXONOMY_PATH = Path(__file__).with_name("role_taxonomy.json")
# A stored job that only the new tracks can place. Never selectable, so it can
# match nobody who has not chosen one of its tracks.
EXPANDED_ROLE_ID = "expanded"

_DASHES_RE = re.compile(r"[‐-―−]")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class Track:
    id: str
    family: str
    label: str
    description: str
    legacy: bool
    include: tuple[re.Pattern[str], ...] = ()
    exclude: tuple[re.Pattern[str], ...] = ()
    fallback: bool = False


@dataclass(frozen=True)
class Family:
    id: str
    label: str
    blocked_by: tuple[re.Pattern[str], ...] = ()


@dataclass(frozen=True)
class Taxonomy:
    version: int
    families: tuple[Family, ...]
    tracks: tuple[Track, ...]
    internship_synonyms: tuple[re.Pattern[str], ...]
    new_grad_synonyms: tuple[re.Pattern[str], ...]
    # Wording under which a synonym says nothing about the stage.
    not_a_stage: tuple[re.Pattern[str], ...] = ()

    @property
    def legacy_ids(self) -> frozenset[str]:
        return frozenset(track.id for track in self.tracks if track.legacy)

    @property
    def track_ids(self) -> frozenset[str]:
        """The tracks beyond the legacy categories."""

        return frozenset(track.id for track in self.tracks if not track.legacy)

    def label(self, identifier: str) -> str | None:
        for track in self.tracks:
            if track.id == identifier:
                return track.label
        return None


def _compiled(patterns: object) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pattern) for pattern in patterns or ())


@lru_cache(maxsize=1)
def taxonomy() -> Taxonomy:
    document = json.loads(TAXONOMY_PATH.read_text(encoding="utf-8"))
    families = tuple(
        Family(item["id"], item["label"], _compiled(item.get("blocked_by")))
        for item in document["families"]
    )
    tracks = tuple(
        Track(
            id=item["id"],
            family=item["family"],
            label=item["label"],
            description=item["description"],
            legacy=item["legacy"],
            include=_compiled(item.get("include")),
            exclude=_compiled(item.get("exclude")),
            fallback=bool(item.get("only_if_no_other_in_family")),
        )
        for item in document["tracks"]
    )
    identifiers = [track.id for track in tracks]
    if len(identifiers) != len(set(identifiers)) or EXPANDED_ROLE_ID in identifiers:
        raise ValueError("role taxonomy track ids must be unique")
    unknown = {track.family for track in tracks} - {item.id for item in families}
    if unknown:
        raise ValueError("role taxonomy track names an unknown family")
    synonyms = document["career_synonyms"]
    return Taxonomy(
        version=document["version"],
        families=families,
        tracks=tracks,
        internship_synonyms=_compiled(synonyms["internship"]),
        new_grad_synonyms=_compiled(synonyms["new_grad_junior"]),
        not_a_stage=_compiled(synonyms["not_a_stage"]),
    )


def normalize_role_title(title: object) -> str:
    text = unicodedata.normalize("NFKC", str(title or ""))
    text = _DASHES_RE.sub("-", text).casefold()
    return _WHITESPACE_RE.sub(" ", text).strip()


def classify_tracks(title: object) -> tuple[str, ...]:
    """The new tracks a posting title confidently names, in taxonomy order."""

    text = normalize_role_title(title)
    if not text:
        return ()
    current = taxonomy()
    blocked = {
        family.id
        for family in current.families
        if any(pattern.search(text) for pattern in family.blocked_by)
    }
    matched = [
        track
        for track in current.tracks
        if not track.legacy
        and track.family not in blocked
        and any(pattern.search(text) for pattern in track.include)
        and not any(pattern.search(text) for pattern in track.exclude)
    ]
    specific = {track.family for track in matched if not track.fallback}
    return tuple(
        track.id for track in matched if not (track.fallback and track.family in specific)
    )


def current_tracks(stored: object, title: object) -> tuple[str, ...]:
    """The stored tracks the posting's present title still names.

    Code from before the taxonomy rewrites a title without touching
    ``role_tracks``, so a stored track is only trusted while the title agrees.
    """

    if not stored:
        return ()
    named = set(classify_tracks(title))
    return tuple(track for track in stored if track in named)
