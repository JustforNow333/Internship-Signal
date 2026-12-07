"""A minimal PostgreSQL wire-protocol peer for local driver-level tests.

It speaks just enough of protocol 3.0 for psycopg and SQLAlchemy to connect
(trust authentication, no TLS), then answers each query from a per-test
script. Errors are sent as genuine ``ErrorResponse`` messages, so the driver
builds its real diagnostics from them (including the lock and statement
timeout errors PostgreSQL reports).

Standard library only: importable on any commit, used only by tests.
"""

from __future__ import annotations

import socket
import struct
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

TEXT_OID = 25
INT2_OID = 21
INT4_OID = 23


@dataclass
class Reply:
    kind: str  # "command", "rows" or "error"
    tag: str = ""
    columns: tuple[tuple[str, int], ...] = ()
    rows: tuple[tuple[str | None, ...], ...] = ()
    error: dict[str, str] = field(default_factory=dict)


def command(tag: str) -> Reply:
    return Reply("command", tag=tag)


def rows(columns, values, tag: str | None = None) -> Reply:
    return Reply(
        "rows",
        tag=tag or f"SELECT {len(values)}",
        columns=tuple(columns),
        rows=tuple(tuple(v) for v in values),
    )


def error(sqlstate: str, message: str, **extra: str) -> Reply:
    fields = {"S": "ERROR", "V": "ERROR", "C": sqlstate, "M": message}
    fields.update(extra)
    return Reply("error", error=fields)


def standard_reply(query: str) -> Reply | None:
    """Answers for the driver's and SQLAlchemy's own housekeeping queries."""

    lowered = " ".join(query.lower().split())
    if lowered in {"begin", "commit", "rollback"}:
        return command(lowered.upper())
    if lowered.startswith("savepoint "):
        return command("SAVEPOINT")
    if lowered.startswith("release "):
        return command("RELEASE")
    if lowered.startswith("rollback to "):
        return command("ROLLBACK")
    if lowered.startswith("select pg_catalog.version()"):
        return rows([("version", TEXT_OID)], [("PostgreSQL 18.0 on x86_64-pc-linux-gnu",)])
    if lowered.startswith("select current_schema()"):
        return rows([("current_schema", TEXT_OID)], [("public",)])
    if lowered.startswith("show transaction isolation level"):
        return rows([("transaction_isolation", TEXT_OID)], [("read committed",)])
    if lowered.startswith("show standard_conforming_strings"):
        return rows([("standard_conforming_strings", TEXT_OID)], [("on",)])
    if "from pg_type" in lowered or "from pg_catalog.pg_type" in lowered:
        return rows([("oid", INT4_OID)], [])
    if lowered in {"select 1", ";"}:
        return rows([("?column?", INT4_OID)], [("1",)])
    if lowered.startswith("set "):
        return command("SET")
    if lowered.startswith("select pg_advisory_xact_lock("):
        # Transaction-scoped advisory locks (e.g. the sign-in bucket's) are
        # granted immediately: one fake session never contends with another.
        return rows([("pg_advisory_xact_lock", TEXT_OID)], [("",)])
    return None


Script = Callable[[int, str], Reply]


class FakePostgres:
    """Serve connections on 127.0.0.1; ``script(connection_index, query)``."""

    def __init__(self, script: Script) -> None:
        self.script = script
        self.queries: list[tuple[int, str]] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._lock = threading.Lock()
        self._connections = 0
        self._sockets: list[socket.socket] = []
        self._closing = False
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def url(self, driver: str = "postgresql") -> str:
        return (
            f"{driver}://synthetic@127.0.0.1:{self.port}/synthetic"
            "?sslmode=disable&gssencmode=disable"
        )

    @property
    def connections(self) -> int:
        with self._lock:
            return self._connections

    def close(self) -> None:
        self._closing = True
        try:
            # close() alone does not wake a blocked accept() on Linux.
            self._listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._listener.close()
        except OSError:
            pass
        with self._lock:
            sockets = list(self._sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
        self._thread.join(5)

    def __enter__(self) -> FakePostgres:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # -- server side --------------------------------------------------------

    def _accept(self) -> None:
        while not self._closing:
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            with self._lock:
                index = self._connections
                self._connections += 1
                self._sockets.append(sock)
            threading.Thread(
                target=self._serve, args=(sock, index), daemon=True
            ).start()

    def _serve(self, sock: socket.socket, index: int) -> None:
        try:
            self._session(sock, index)
        except (OSError, ConnectionError, struct.error):
            pass

    def _session(self, sock: socket.socket, index: int) -> None:
        while True:
            length, code = struct.unpack("!ii", _read(sock, 8))
            body = _read(sock, length - 8)
            if code in (80877103, 80877104):  # SSLRequest / GSSENCRequest
                sock.sendall(b"N")
                continue
            if code == 80877102:  # CancelRequest
                return
            del body
            break
        out = bytearray()
        out += _message(b"R", struct.pack("!i", 0))
        for name, value in (
            ("server_version", "18.0"),
            ("server_encoding", "UTF8"),
            ("client_encoding", "UTF8"),
            ("DateStyle", "ISO, MDY"),
            ("TimeZone", "UTC"),
            ("integer_datetimes", "on"),
            ("standard_conforming_strings", "on"),
        ):
            out += _message(b"S", _cstr(name) + _cstr(value))
        out += _message(b"K", struct.pack("!ii", 4242 + index, 99))
        out += _message(b"Z", b"I")
        sock.sendall(bytes(out))
        status = b"I"
        pending: list[bytes] = []
        query = ""
        while True:
            kind = _read(sock, 1)
            (length,) = struct.unpack("!i", _read(sock, 4))
            payload = _read(sock, length - 4)
            if kind == b"X":
                return
            if kind == b"Q":
                query = payload[:-1].decode("utf-8", "replace")
                reply = self._reply(index, query)
                status = self._respond(sock, reply, status, query, simple=True)
                continue
            if kind == b"P":
                name_end = payload.index(b"\0")
                query_end = payload.index(b"\0", name_end + 1)
                query = payload[name_end + 1 : query_end].decode("utf-8", "replace")
            if kind in (b"P", b"B", b"D", b"E"):
                pending.append(kind)
                continue
            if kind == b"S":
                reply = self._reply(index, query)
                status = self._respond(
                    sock, reply, status, query, simple=False, steps=pending
                )
                pending = []
                continue
            # Flush, Close and anything else need no answer here.

    def _reply(self, index: int, query: str) -> Reply:
        with self._lock:
            self.queries.append((index, query))
        reply = self.script(index, query)
        if reply is None:
            reply = standard_reply(query) or error("XX000", "unscripted query")
        return reply

    def _respond(
        self,
        sock: socket.socket,
        reply: Reply,
        status: bytes,
        query: str,
        *,
        simple: bool,
        steps: list[bytes] | None = None,
    ) -> bytes:
        out = bytearray()
        verb = " ".join(query.split()).upper()
        if reply.kind == "error":
            fields = b"".join(
                key.encode() + _cstr(value) for key, value in reply.error.items()
            )
            out += _message(b"E", fields + b"\0")
            status = b"E" if status in (b"T", b"E") else b"I"
        else:
            if not simple:
                if b"P" in steps:
                    out += _message(b"1", b"")
                if b"B" in steps:
                    out += _message(b"2", b"")
            if reply.kind == "rows":
                if simple or b"D" in steps:
                    out += _row_description(reply.columns)
                for row in reply.rows:
                    out += _data_row(row)
            elif not simple and b"D" in steps:
                out += _message(b"n", b"")
            out += _message(b"C", _cstr(reply.tag))
            if verb == "BEGIN":
                status = b"T"
            elif verb in ("COMMIT", "ROLLBACK"):
                status = b"I"
        out += _message(b"Z", status)
        sock.sendall(bytes(out))
        return status


def _read(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise ConnectionError
        chunks += chunk
    return bytes(chunks)


def _cstr(value: str) -> bytes:
    return value.encode("utf-8") + b"\0"


def _message(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack("!i", len(payload) + 4) + payload


def _row_description(columns) -> bytes:
    payload = struct.pack("!h", len(columns))
    for name, oid in columns:
        payload += _cstr(name) + struct.pack("!ihihih", 0, 0, oid, -1, -1, 0)
    return _message(b"T", payload)


def _data_row(values) -> bytes:
    payload = struct.pack("!h", len(values))
    for value in values:
        if value is None:
            payload += struct.pack("!i", -1)
        else:
            encoded = value.encode("utf-8")
            payload += struct.pack("!i", len(encoded)) + encoded
    return _message(b"D", payload)
