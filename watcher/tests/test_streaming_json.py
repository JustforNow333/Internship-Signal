"""The windowed reader must agree with ``json.load`` and never read everything."""

from __future__ import annotations

import io
import json
import random

import pytest

from watcher.streaming_json import load_json_document

CHUNKS = (1, 2, 3, 7, 64, 1 << 20)

DOCUMENT = json.dumps(
    {
        "rows": [
            {"title": "Intern \U0001fa7a – “quoted”", "extra": {"ids": [1, 2.5, -3e-7]}},
            {"title": "a\\\"b\n", "extra": {}, "flags": [True, False, None]},
        ],
        "errors": [],
        "count": 1234567890,
        "ratio": 1.5,
        "name": "x" * 500,
        "nested": {"list": [[[]]], "empty": {}},
    },
    ensure_ascii=False,
)

VALID = [
    DOCUMENT,
    json.dumps(json.loads(DOCUMENT), indent=3),
    "{}",
    "  {  }  \n",
    "[]",
    "[1, 2, 3]",
    "123",
    '"text"',
    "null",
    '{"a":1,"a":2}',
    '{"a":[NaN, Infinity, -Infinity]}',
    '{"a" : [ 1 , 2 ] , "b" : 1.25e+10 }\n',
    '{"a":10}',
]

INVALID = [
    "",
    "   ",
    "{",
    '{"a"',
    '{"a":',
    '{"a":1',
    '{"a":1,',
    '{"a":1,}',
    '{"a":[1,]}',
    '{"a":[1',
    '{"a":[1 2]}',
    '{"a":1 "b":2}',
    '{1:2}',
    "{'a':1}",
    '{"a":01}',
    '{"a":1.}',
    '{"a":tru}',
    '{"a":1}}',
    '{"a":1} x',
    "{}{}",
    '﻿{"a":1}',
    '{"a":"\x01"}',
    "[1]]",
]


@pytest.mark.parametrize("chunk", CHUNKS)
@pytest.mark.parametrize("text", VALID)
def test_valid_documents_decode_as_json_load_does(text, chunk):
    expected = json.loads(text)

    decoded = load_json_document(io.StringIO(text), chunk_chars=chunk)

    assert repr(decoded) == repr(expected)


@pytest.mark.parametrize("chunk", CHUNKS)
@pytest.mark.parametrize("text", INVALID)
def test_invalid_documents_are_rejected_as_json_load_does(text, chunk):
    with pytest.raises(json.JSONDecodeError):
        json.loads(text)

    with pytest.raises(json.JSONDecodeError):
        load_json_document(io.StringIO(text), chunk_chars=chunk)


def test_truncations_and_edits_never_disagree_with_json_load():
    rng = random.Random(8)
    alphabet = '{}[]:,"\\ 0123456789.eE+-tfnaluxr\n'
    cases = [DOCUMENT[:length] for length in range(0, len(DOCUMENT), 3)]
    for _ in range(1500):
        position = rng.randrange(len(DOCUMENT))
        replacement = rng.choice(("", rng.choice(alphabet), rng.choice(alphabet) * 2))
        cases.append(DOCUMENT[:position] + replacement + DOCUMENT[position + 1:])

    for text in cases:
        try:
            expected = ("value", repr(json.loads(text)))
        except json.JSONDecodeError:
            expected = ("invalid", "")
        try:
            actual = ("value", repr(load_json_document(io.StringIO(text), chunk_chars=rng.choice((1, 5, 40, 97, 200)))))
        except json.JSONDecodeError:
            actual = ("invalid", "")
        assert actual == expected, text


def test_a_long_document_is_read_in_bounded_pieces():
    rows = [{"title": f"row {index}", "description": "d" * 200} for index in range(2_000)]
    text = json.dumps({"rows": rows})

    class Recording(io.StringIO):
        largest = 0

        def read(self, size=-1):
            assert size >= 0, "the whole document was requested at once"
            chunk = super().read(size)
            self.largest = max(self.largest, len(chunk))
            return chunk

    stream = Recording(text)

    assert load_json_document(stream, chunk_chars=4_096) == {"rows": rows}
    assert stream.largest <= 8_192 < len(text) // 40


def test_one_value_larger_than_many_chunks_stays_linear():
    text = json.dumps({"description": "d" * 300_000})

    class Counting(io.StringIO):
        calls = 0

        def read(self, size=-1):
            self.calls += 1
            return super().read(size)

    stream = Counting(text)
    load_json_document(stream, chunk_chars=16)

    assert stream.calls < 40


LONG_TAIL = ',{"title":"later row","description":"' + "d" * 200 + '"}'

# Each is wrong within its first few hundred characters.
BROKEN_EARLY = {
    "missing-colon": '{"rows":[{"a" 1}',
    "missing-comma": '{"rows":[{"a":1 "b":2}',
    "wrong-bracket": '{"rows":[{"a":[1}}',
    "value-then-garbage": '{"rows":[{}],"count":1 x',
    "bad-literal": '{"rows":[{"a":tru3}',
    "bad-escape": '{"rows":[{"a":"\\q"}',
    "control-character": '{"rows":[{"a":"\x01"}',
    "unbalanced-quote": '{"rows":[{"a":"x}',
    "comma-for-colon": '{"rows",[1',
}


@pytest.mark.parametrize("head", BROKEN_EARLY.values(), ids=BROKEN_EARLY)
def test_an_error_near_the_start_does_not_buffer_the_rest(head):
    text = head + LONG_TAIL * 2_000 + "]}"

    class Recording(io.StringIO):
        total = 0

        def read(self, size=-1):
            chunk = super().read(size)
            self.total += len(chunk)
            return chunk

    stream = Recording(text)

    with pytest.raises(json.JSONDecodeError):
        json.loads(text)
    with pytest.raises(json.JSONDecodeError):
        load_json_document(stream, chunk_chars=4_096)

    assert stream.total <= 4 * 4_096 < len(text) // 20


@pytest.mark.parametrize("chunk", (40, 64, 97, 200, 1_000))
def test_values_cut_anywhere_by_the_window_still_decode(chunk):
    """Windows longer than the look-back, ending inside every kind of token."""

    tokens = [
        "true", "false", "null", "NaN", "Infinity", "-Infinity", "-12.5e+10",
        '"\\ud83e\\ude7a"', '"\\u00e9"', '"' + "s" * 300 + '"', "1234567890123",
    ]
    for offset in range(0, chunk, max(1, chunk // 40)):
        for token in tokens:
            text = '{"pad":"' + "p" * offset + '","rows":[' + token + ", " + token + '],"last":' + token + "}"
            decoded = load_json_document(io.StringIO(text), chunk_chars=chunk)
            assert repr(decoded) == repr(json.loads(text)), (offset, token)
