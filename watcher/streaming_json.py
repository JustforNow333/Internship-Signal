"""Parse one large JSON object without holding its whole text in memory.

``json.load`` reads the entire document into one string first. A collection
snapshot is hundreds of megabytes of text, and a single emoji makes CPython
store every character of that string in four bytes, so the text alone can take
more than a gigabyte. This reader keeps a window of the text instead and
decodes the top-level arrays one element at a time with the standard decoder.

It accepts and rejects the same documents as ``json.load``: equal values for
valid text, ``json.JSONDecodeError`` for invalid text.
"""

from __future__ import annotations

import json
from typing import TextIO

CHUNK_CHARS = 1 << 20
_WHITESPACE = " \t\n\r"
# What may follow a complete value inside an object or array. A number cut off
# by the window ("12" of "123", or "1" of "1.5") is not followed by one.
_DELIMITERS = ",]}:"
# A value cut off by the window fails, or stops short, within this many
# characters of the window's end: longer than any literal or escape. The one
# exception is an unterminated string, which is reported where it starts.
_LOOK_BACK = 32


def _may_be_cut_off(error: json.JSONDecodeError, text: str) -> bool:
    """Whether reading further could turn this error into a value."""

    return (
        error.msg.startswith("Unterminated string")
        or error.pos >= len(text) - _LOOK_BACK
    )


class _Window:
    def __init__(self, stream: TextIO, chunk_chars: int) -> None:
        self._stream = stream
        self._chunk_chars = chunk_chars
        self._decoder = json.JSONDecoder()
        self.text = ""
        self.pos = 0
        self.ended = False

    def _extend(self) -> bool:
        if self.ended:
            return False
        # Asking for at least as much as is held keeps the cost of a value far
        # larger than one chunk linear rather than quadratic.
        chunk = self._stream.read(max(self._chunk_chars, len(self.text) - self.pos))
        if not chunk:
            self.ended = True
            return False
        self.text = self.text[self.pos:] + chunk
        self.pos = 0
        return True

    def _skip_whitespace(self) -> None:
        while True:
            text, pos = self.text, self.pos
            while pos < len(text) and text[pos] in _WHITESPACE:
                pos += 1
            self.pos = pos
            if pos < len(text) or not self._extend():
                return

    def peek(self) -> str:
        """The next significant character, or "" at the end of the document."""

        self._skip_whitespace()
        return self.text[self.pos:self.pos + 1]

    def fail(self, message: str) -> json.JSONDecodeError:
        return json.JSONDecodeError(message, self.text, self.pos)

    def take(self, expected: str) -> str:
        found = self.peek()
        if not found or found not in expected:
            raise self.fail(f"Expecting one of {expected!r}")
        self.pos += 1
        return found

    def value(self) -> object:
        """Decode the next complete value."""

        self._skip_whitespace()
        while True:
            try:
                value, end = self._decoder.raw_decode(self.text, self.pos)
            except json.JSONDecodeError as error:
                # An error well inside the window is final. Reading on would
                # only buffer the rest of the document before raising it.
                if _may_be_cut_off(error, self.text) and self._extend():
                    continue
                raise
            following = end
            while following < len(self.text) and self.text[following] in _WHITESPACE:
                following += 1
            complete = following < len(self.text) and self.text[following] in _DELIMITERS
            # Likewise a value followed well inside the window by something
            # else is whole, and the caller rejects what follows it.
            if not complete and following >= len(self.text) - _LOOK_BACK:
                if self._extend():
                    continue
            self.pos = end
            return value

    def array(self) -> list:
        self.take("[")
        items: list = []
        if self.peek() == "]":
            self.pos += 1
            return items
        while True:
            items.append(self.value())
            if self.take(",]") == "]":
                return items


def load_json_document(stream: TextIO, *, chunk_chars: int = CHUNK_CHARS) -> object:
    """``json.load`` for a text stream, reading it a window at a time."""

    window = _Window(stream, chunk_chars)
    if window.peek() != "{":
        if window.text.startswith("﻿"):
            raise window.fail("Unexpected UTF-8 BOM")
        document = window.value()
    else:
        document = {}
        window.pos += 1
        if window.peek() == "}":
            window.pos += 1
        else:
            while True:
                if window.peek() != '"':
                    raise window.fail("Expecting property name enclosed in double quotes")
                key = window.value()
                window.take(":")
                document[key] = window.array() if window.peek() == "[" else window.value()
                if window.take(",}") == "}":
                    break
    if window.peek():
        raise window.fail("Extra data")
    return document
