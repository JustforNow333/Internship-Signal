"""Strict, bounded reading of sitemap files.

A sitemap decides what a source says it lists, so a document that cannot be
read whole is refused rather than read in part.
"""

from __future__ import annotations

import xml.parsers.expat

from watcher.sources.contracts import SourceSchemaError

# The sitemap protocol's per-file limit; more than one file is an index.
MAX_SITEMAP_URLS = 50_000


def sitemap_locations(text: str) -> list[str]:
    """Every page a URL set lists (``urlset/url/loc``)."""

    return _locations(text, "urlset", "url")


def sitemap_index_locations(text: str) -> list[str]:
    """Every sitemap a sitemap index names (``sitemapindex/sitemap/loc``)."""

    return _locations(text, "sitemapindex", "sitemap")


def _locations(text: str, root: str, item: str) -> list[str]:
    """The ``loc`` values of one complete, well-formed sitemap document.

    Anything else raises: a document cut short, one of another kind (an error
    page, an index where a URL set was expected), one declaring a document type
    (so no entity is ever expanded) and one past the protocol's size. The
    transport has already bounded the bytes.
    """

    wanted = [root, item, "loc"]
    locations: list[str] = []
    path: list[str] = []
    value: list[str] = []
    root_namespace: list[str] = []

    def refuse(*_args: object) -> None:
        raise SourceSchemaError("sitemap declares a document type")

    def start(name: str, _attributes: object) -> None:
        namespace, _, local = name.rpartition(" ")
        if not path:
            if local != root:
                raise SourceSchemaError(f"sitemap document is not a {root}")
            root_namespace.append(namespace)
        # Extension elements (image:loc) are not page locations.
        path.append(local if namespace == root_namespace[0] else "")
        value.clear()

    def end(_name: str) -> None:
        if path == wanted:
            if len(locations) >= MAX_SITEMAP_URLS:
                raise SourceSchemaError("sitemap exceeds the protocol size limit")
            locations.append("".join(value).strip())
        path.pop()

    def characters(data: str) -> None:
        if path == wanted:
            value.append(data)

    parser = xml.parsers.expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    try:
        parser.Parse(text.lstrip("\ufeff \t\r\n"), True)
    except xml.parsers.expat.ExpatError as exc:
        raise SourceSchemaError("sitemap is incomplete or malformed") from exc
    return locations
