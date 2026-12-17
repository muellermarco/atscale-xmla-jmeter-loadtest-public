"""Minimal PostgreSQL wire protocol client, for the `loadtest check` SQL probe.

Purpose
    Run one statement against the AtScale SQL endpoint with a hard timeout and
    report the row count or the server error. The Python standard library has
    no PostgreSQL driver, and the check must not need pip.

Supports
    TLS (sslmode disable, prefer (default, like the JDBC driver), require),
    authentication cleartext, MD5 and SCRAM-SHA-256, the simple query protocol.
    It is not a general driver: no parameters, no COPY, no type conversion.

Inputs
    A jdbc:postgresql://host:port/database[?sslmode=..] URL, user, password,
    SQL text, timeout in seconds.

Output
    query() returns the number of rows; PgError on a server error,
    OSError or TimeoutError on network problems.

Run
    Imported by scripts/lib/lt_check.py.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import socket
import ssl
import struct
import time
from urllib.parse import parse_qs, urlsplit


class PgError(Exception):
    """An ErrorResponse from the server, or a protocol step this client does not support."""


def parse_jdbc_url(url: str) -> tuple[str, int, str, str]:
    """jdbc:postgresql://h:15432/db?sslmode=require -> (h, 15432, db, sslmode)."""
    if not url.startswith("jdbc:postgresql://"):
        raise ValueError("SQL_ENDPOINT must start with jdbc:postgresql://")
    parts = urlsplit(url[len("jdbc:"):])
    params = {k.lower(): v[-1] for k, v in parse_qs(parts.query).items()}
    sslmode = params.get("sslmode", "").lower()
    if not sslmode:
        # pgjdbc: ssl=true without sslmode means verify-full.
        sslmode = "verify-full" if params.get("ssl", "").lower() == "true" else "prefer"
    return parts.hostname or "", parts.port or 5432, parts.path.lstrip("/") or "postgres", sslmode


class _Conn:
    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self.sock = sock
        self.deadline = deadline

    def _remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("timed out")
        return left

    def send(self, data: bytes) -> None:
        self.sock.settimeout(self._remaining())
        self.sock.sendall(data)

    def recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            self.sock.settimeout(self._remaining())
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("server closed the connection")
            buf += chunk
        return buf

    def message(self) -> tuple[bytes, bytes]:
        head = self.recv_exact(5)
        length = struct.unpack("!I", head[1:])[0]
        return head[:1], self.recv_exact(length - 4)


def _msg(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack("!I", len(payload) + 4) + payload


def _error_text(payload: bytes) -> str:
    fields = {}
    for part in payload.split(b"\x00"):
        if part:
            fields[part[:1]] = part[1:].decode("utf-8", "replace")
    return f"{fields.get(b'S', 'ERROR')}: {fields.get(b'M', 'unknown error')}"


def _tls_context(sslmode: str, insecure: bool) -> ssl.SSLContext:
    """Certificate checks as the PostgreSQL JDBC driver (which the run uses) does them:
    prefer and require encrypt without verifying the certificate; verify-ca and
    verify-full verify it. --insecure turns verification off for every mode."""
    ctx = ssl.create_default_context()
    if insecure or sslmode in ("prefer", "require"):
        # Same as pgjdbc for these modes; the probe sends only a test query.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    elif sslmode == "verify-ca":
        ctx.check_hostname = False
    return ctx


def _open(host: str, port: int, sslmode: str, deadline: float, insecure: bool = False) -> _Conn:
    sock = socket.create_connection((host, port), timeout=max(0.1, deadline - time.monotonic()))
    if sslmode == "disable":
        return _Conn(sock, deadline)
    conn = _Conn(sock, deadline)
    conn.send(struct.pack("!II", 8, 80877103))  # SSLRequest
    answer = conn.recv_exact(1)
    if answer == b"S":
        return _Conn(_tls_context(sslmode, insecure).wrap_socket(sock, server_hostname=host), deadline)
    if sslmode != "prefer":
        sock.close()
        raise PgError(f"the server does not offer TLS, but sslmode={sslmode}")
    return _Conn(sock, deadline)


def _scram(conn: _Conn, user: str, password: str, mechanisms: bytes) -> None:
    if b"SCRAM-SHA-256" not in mechanisms.split(b"\x00"):
        raise PgError(f"unsupported SASL mechanisms: {mechanisms!r}")
    nonce = base64.b64encode(os.urandom(18)).decode()
    first_bare = f"n=,r={nonce}"
    first = ("n,," + first_bare).encode()
    conn.send(_msg(b"p", b"SCRAM-SHA-256\x00" + struct.pack("!I", len(first)) + first))
    kind, payload = conn.message()
    if kind != b"R" or struct.unpack("!I", payload[:4])[0] != 11:
        raise PgError("unexpected answer to the SCRAM first message")
    server_first = payload[4:].decode()
    attrs = dict(item.split("=", 1) for item in server_first.split(","))
    if not attrs["r"].startswith(nonce):
        raise PgError("SCRAM nonce mismatch")
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(attrs["s"]), int(attrs["i"]))
    client_key = hmac.new(salted, b"Client Key", "sha256").digest()
    without_proof = f"c=biws,r={attrs['r']}"
    auth_message = f"{first_bare},{server_first},{without_proof}".encode()
    signature = hmac.new(hashlib.sha256(client_key).digest(), auth_message, "sha256").digest()
    proof = base64.b64encode(bytes(a ^ b for a, b in zip(client_key, signature))).decode()
    conn.send(_msg(b"p", f"{without_proof},p={proof}".encode()))


def _authenticate(conn: _Conn, user: str, password: str) -> None:
    while True:
        kind, payload = conn.message()
        if kind == b"E":
            raise PgError(_error_text(payload))
        if kind != b"R":
            return  # parameter status etc. before ReadyForQuery: handled by the caller
        code = struct.unpack("!I", payload[:4])[0]
        if code == 0:
            return
        if code == 3:
            conn.send(_msg(b"p", password.encode() + b"\x00"))
        elif code == 5:
            inner = hashlib.md5(password.encode() + user.encode()).hexdigest()
            outer = hashlib.md5(inner.encode() + payload[4:8]).hexdigest()
            conn.send(_msg(b"p", f"md5{outer}".encode() + b"\x00"))
        elif code == 10:
            _scram(conn, user, password, payload[4:])
        elif code in (11, 12):
            continue  # SASL continue handled in _scram; final message needs no answer
        else:
            raise PgError(f"unsupported authentication method {code}")


def _wait_ready(conn: _Conn) -> int:
    """Read until ReadyForQuery; return the row count of DataRow messages seen."""
    rows = 0
    error = None
    while True:
        kind, payload = conn.message()
        if kind == b"D":
            rows += 1
        elif kind == b"E":
            error = _error_text(payload)
        elif kind == b"Z":
            if error:
                raise PgError(error)
            return rows


def query(url: str, user: str, password: str, sql: str, timeout: float, insecure: bool = False) -> int:
    """Connect, run sql, return the number of rows. Everything within timeout seconds."""
    host, port, database, sslmode = parse_jdbc_url(url)
    deadline = time.monotonic() + timeout
    conn = _open(host, port, sslmode, deadline, insecure)
    try:
        params = f"user\x00{user}\x00database\x00{database}\x00application_name\x00atscale-loadtest-check\x00\x00"
        startup = struct.pack("!I", 196608) + params.encode()
        conn.send(struct.pack("!I", len(startup) + 4) + startup)
        _authenticate(conn, user, password)
        _wait_ready(conn)
        conn.send(_msg(b"Q", sql.encode() + b"\x00"))
        return _wait_ready(conn)
    finally:
        try:
            conn.send(_msg(b"X", b""))
        except OSError:
            pass  # closing anyway
        conn.sock.close()
