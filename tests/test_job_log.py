"""GitHub job logs through the real isolated child, against a loopback CONNECT proxy."""

import http.client
import io
import os
import re
import socketserver
import ssl
import subprocess
import sys
import threading
import urllib.request
from base64 import b64decode
from http.client import parse_headers
from pathlib import Path
from random import Random

import pytest

from oh_factory import job_log, scm
from oh_factory.errors import StageBlocked
from oh_factory.feedback import DIAGNOSTIC_LIMIT
from oh_factory.scm import GitHub

TLS = Path(__file__).parent / "fixtures" / "job_log_tls"
TOKEN = "ghp_fake_publisher_token"
SIG = "c2lnbmF0dXJl%2BZmFrZQ%3D%3D"
QUERY = f"sv=2025&sig={SIG}&se=2026"
BLOB = f"https://logs1.blob.core.windows.net/job/9.txt?{QUERY}"
API_HOST, BLOB_HOST = "api.github.com:443", "logs1.blob.core.windows.net:443"
RESULTS = "https://results-receiver.actions.githubusercontent.com/logs/9"
PATH = "repos/owner/repo/actions/jobs/9/logs"


def reply(status, headers=(), body=b""):
    lines = [f"HTTP/1.1 {status} Fixture", *(f"{k}: {v}" for k, v in headers)]
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + body


def ok(body, *headers):
    return reply(200, [("Content-Length", len(body)), *headers], body)


def sized(status, body=b"", *headers):
    return reply(status, [("Content-Length", len(body)), *headers], body)


def moved(location, status=302):
    return reply(status, [("Location", location), ("Content-Length", 0)])


class Relay(socketserver.ThreadingTCPServer):
    """Terminates every CONNECT itself, so no test traffic can reach the network."""
    daemon_threads, block_on_close = True, False

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Tunnel)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(TLS / "server.pem")
        self.connects, self.requests, self.replies, self.refusal = [], [], [], None
        self.proxy_auth = []
        self.url = f"http://127.0.0.1:{self.server_address[1]}"


class Tunnel(socketserver.StreamRequestHandler):
    def handle(self):
        relay = self.server
        relay.connects.append(self.rfile.readline().decode().split()[1])
        while line := self.rfile.readline().strip():
            if line.lower().startswith(b"proxy-authorization:"):
                relay.proxy_auth.append(line.split()[-1])
        if relay.refusal:
            self.wfile.write(sized(relay.refusal))
            return
        self.wfile.write(b"HTTP/1.1 200 Connected\r\n\r\n")
        try:
            with relay.tls.wrap_socket(self.connection, server_side=True) as tls:
                head = b""
                while b"\r\n\r\n" not in head:
                    if not (data := tls.recv(4096)):
                        return
                    head += data
                relay.requests.append((relay.connects[-1], head.decode().lower()))
                answer = relay.replies.pop(0)
                for part in (answer,) if isinstance(answer, bytes) else answer:
                    tls.sendall(part)
        except OSError:
            pass  # The client may refuse the certificate or close without reading.


@pytest.fixture
def relay():
    with Relay() as server:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def read(relay):
    def read(*replies, token=TOKEN, **env):
        relay.replies[:] = replies
        settings = {"SECRET": token, "SSL_CERT_FILE": str(TLS / "ca.pem"), "HTTPS_PROXY": relay.url, **env}
        return GitHub("owner/repo", "SECRET", env=settings)._api(PATH, raw=True)
    return read


def blocked(read, *replies, **env):
    with pytest.raises(StageBlocked) as raised:
        read(*replies, **env)
    message = str(raised.value)
    assert TOKEN not in message and "sentinel" not in message and SIG not in message
    return message, raised.value.code


def failure(code):
    return job_log.FAILURES[code]


# The real child end to end

def test_child_reads_log_without_gh_and_strips_credentials(read, relay, monkeypatch):
    calls, run = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: calls.append((a, kw)) or run(*a, **kw))
    assert read(moved(BLOB), ok(b"AssertionError: broken\n"), PATH="/nonexistent", LD_PRELOAD="x",
                ALIAS=TOKEN, NO_PROXY=TOKEN) == "AssertionError: broken\n"
    assert relay.connects == [API_HOST, BLOB_HOST]
    (_, api), (_, blob) = relay.requests
    assert f"authorization: bearer {TOKEN}\r\n" in api
    assert "authorization" not in blob and TOKEN not in blob
    assert all("accept-encoding: identity\r\n" in head for head in (api, blob))
    (((command,), options),) = calls
    assert options["env"] == {"SSL_CERT_FILE": str(TLS / "ca.pem"), "HTTPS_PROXY": relay.url}
    assert options["timeout"] == 120 and TOKEN not in str(command)
    root = Path(command[-2])
    assert root.is_absolute() and (root / "oh_factory/job_log.py").samefile(job_log.__file__)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        assert root.name == "site-packages"


def test_rename_and_results_receiver_hops_keep_credentials_on_api_only(read, relay):
    assert read(moved("/repositories/1/actions/jobs/9/logs?x=1", 301), moved(RESULTS, 307),
                moved(BLOB, 308), ok(b"log")) == "log"
    assert [("authorization" in head) for _, head in relay.requests] == [True, True, False, False]
    assert "get /repositories/1/actions/jobs/9/logs?x=1 " in relay.requests[1][1]


def test_untrusted_ca_sends_no_http_request(read, relay):
    assert blocked(read, SSL_CERT_FILE=str(TLS / "missing.pem")) == failure(job_log.CONNECTION)
    assert relay.connects == [API_HOST] and relay.requests == []


@pytest.mark.parametrize("status", [401, 403, 407])
def test_proxy_refusal_is_not_a_publisher_auth_failure(read, relay, status):
    relay.refusal = status
    assert blocked(read) == failure(job_log.CONNECTION)


def test_deadline_covers_a_trickling_body_and_reaps_the_child(read, relay, monkeypatch):
    children, stop = [], threading.Event()

    class Popen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            children.append(self)

    def trickle():
        yield reply(200, [("Content-Length", 10_000)])
        while not stop.wait(0.05):
            yield b"x"
    monkeypatch.setattr(subprocess, "Popen", Popen)
    monkeypatch.setattr(scm, "LOG_TIMEOUT", 4)
    try:
        message, code = blocked(read, moved(BLOB), trickle())
    finally:
        stop.set()
    assert "exceeded 4 seconds" in message and code == "SCMFailed"
    assert len(relay.requests) == 2
    (child,) = children
    assert child.returncode == -9
    with pytest.raises(ProcessLookupError):
        os.kill(child.pid, 0)


def test_child_ignores_hostile_startup_and_tls_key_logging(read, tmp_path, monkeypatch):
    marker = tmp_path / "loaded"
    hostile = f"open({str(marker)!r}, 'a').write(__name__)\n"
    for name in ("ssl.py", "json.py", "resource.py", "sitecustomize.py", "usercustomize.py", "oh_factory/__init__.py"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(hostile)
    (tmp_path / "gh").write_text(f"#!/bin/sh\necho gh >> {marker}\n")
    (tmp_path / "gh").chmod(0o755)
    monkeypatch.chdir(tmp_path)
    keys = tmp_path / "keys"
    assert read(moved(BLOB), ok(b"log"), PYTHONPATH=str(tmp_path), PYTHONSTARTUP=str(tmp_path / "ssl.py"),
                PYTHONHOME=str(tmp_path), PATH=str(tmp_path), SSLKEYLOGFILE=str(keys)) == "log"
    assert not marker.exists() and not keys.exists()


@pytest.mark.parametrize("answer,code", [
    (sized(401, b"sentinel"), job_log.UNAUTHORIZED),
    (sized(403, b"sentinel"), job_log.FORBIDDEN),
    (sized(403), job_log.FORBIDDEN),
    (sized(403, b"x" * 5000 + b"rate limit"), job_log.FORBIDDEN),
    (sized(403, b"secondary rate-limit sentinel"), job_log.RATE_LIMITED),
    (sized(403, b"", ("X-RateLimit-Remaining", "0")), job_log.RATE_LIMITED),
    (sized(403, b"", ("Retry-After", "2")), job_log.RATE_LIMITED),
    (sized(429, b"sentinel"), job_log.RATE_LIMITED),
    (sized(404, b"sentinel"), job_log.API_ERROR),
    (sized(410), job_log.API_ERROR),
    (sized(503), job_log.API_ERROR),
    (reply(403, [("Content-Length", 50)], b"short"), job_log.INCOMPLETE),
])
def test_api_errors_are_classified_without_details(read, answer, code):
    assert blocked(read, answer) == failure(code)
    assert (failure(code)[1] == "SCMAuthRequired") == (code in (job_log.UNAUTHORIZED, job_log.FORBIDDEN))


@pytest.mark.parametrize("status", [401, 403, 404, 429, 503])
def test_download_host_errors_never_look_like_publisher_auth(read, status):
    assert blocked(read, moved(BLOB), sized(status, b"sentinel")) == failure(job_log.DOWNLOAD_ERROR)


@pytest.mark.parametrize("body", [
    reply(200, [("Content-Length", 50)], b"sentinel"),
    reply(200, [("Transfer-Encoding", "chunked")], b"8\r\nsentinel\r\n0\r\n\r\n"),
    reply(200, body=b"sentinel"),
    sized(206, b"sentinel"),
])
def test_incomplete_or_unframed_bodies_release_nothing(read, body):
    assert blocked(read, moved(BLOB), body) == failure(job_log.INCOMPLETE)


@pytest.mark.parametrize("body,truncated,ending", [
    (b"", False, ""),
    (b"\xff broken\n", False, "\ufffd broken\n"),
    (b"a" * DIAGNOSTIC_LIMIT, False, "a" * DIAGNOSTIC_LIMIT),
    (b"b" + b"a" * DIAGNOSTIC_LIMIT, True, "aaa"),
    (b"setup\n" * 200_000 + b"\xff end " + TOKEN.encode(), True, "\ufffd end [REDACTED]"),
    # Redaction shrinks these below the limit, yet the original log was longer.
    (TOKEN.encode() * 1000, True, "[REDACTED]"),
])
def test_log_content_and_truncation(read, body, truncated, ending):
    log = read(moved(BLOB), ok(body))
    assert log.startswith("[truncated;") == truncated and log.endswith(ending)
    assert len(log) <= DIAGNOSTIC_LIMIT and TOKEN not in log
    if not truncated:
        assert log == ending


def test_echoed_signed_url_is_redacted(read):
    decoded = "c2lnbmF0dXJl+ZmFrZQ=="
    log = read(moved(BLOB + "#part"), ok(f"{BLOB}#part|{BLOB}|{QUERY}|{SIG}|{decoded}|kept".encode()))
    assert log == "[REDACTED]|" * 5 + "kept"


@pytest.mark.parametrize("key", ["%73ig", "s%69g", "si%67", "%73%69%67", "%53%49%47", "S%69G"])
def test_encoded_signature_name_is_redacted_with_the_same_minimum(read, key):
    decoded, short = "c2lnbmF0dXJl+ZmFrZQ==", "x" * 15
    log = read(moved(BLOB.replace("sig=", key + "=")), ok(f"{SIG}|{decoded}|kept".encode()))
    assert log == "[REDACTED]|[REDACTED]|kept"
    log = read(moved(f"https://logs1.blob.core.windows.net/x?{key}={short}"), ok(f"{key}={short}|{short}".encode()))
    assert log == f"[REDACTED]|{short}"


@pytest.mark.parametrize("token", ["x" * 8193, "bad\ntoken"])
def test_unusable_token_fails_before_connecting(read, relay, token):
    message, code = blocked(read, token=token)
    assert "reader failed" in message and code == "SCMFailed" and relay.requests == []


@pytest.mark.parametrize("fields", [b"From x\r\nLocation: /next", b"Location: /next\r\nFrom x"])
def test_malformed_redirect_headers_cause_no_second_request(read, relay, fields):
    wire = b"HTTP/1.1 302 Found\r\n" + fields + b"\r\n\r\n"
    assert blocked(read, wire, ok(b"sentinel")) == failure(job_log.REDIRECT)
    assert len(relay.connects) == len(relay.requests) == 1


def test_percent_encoded_proxy_credentials_reach_only_the_proxy(read, relay):
    proxy = relay.url.replace("//", "//us%3Aer:p%40s%25s%2F@")
    assert read(moved(BLOB), ok(b"log"), HTTPS_PROXY=proxy) == "log"
    assert [b64decode(value) for value in relay.proxy_auth] == [b"us:er:p@s%s/"] * 2
    assert all("proxy-authorization" not in head for _, head in relay.requests)


# Raw status and header lines, before http.client normalizes them

MALFORMED_HEADS = [
    b"HTTP/1.1 302 Found\r\nX: x\rLocation: /next\r\nContent-Length: 0\r\n\r\n",
    b"HTTP/1.1 302 Found\r\nX: x\nLocation: /next\r\nContent-Length: 0\r\n\r\n",
    b"HTTP/1.1 302 Found\r\nLocation: /next\r\r\n\r\n",
    b"HTTP/1.1 302 Found\nLocation: /next\r\n\r\n",
    b"HTTP/1.1 302 Found\rX: x\r\nLocation: /next\r\n\r\n",
    b"HTTP/1.1 302 Found\r\nLocation: /next\r\n\n",
    b"HTTP/1.1 200 OK\r\nX: x\rContent-Length: 3\r\n\r\n",
    b"HTTP/1.1 200 OK\r\nContent-Length: 3\n\r\n",
    b"HTTP/1.1 403 Forbidden\r\nX: x\rContent-Length: 0\r\n\r\n",
    b"HTTP/1.1 401 Unauthorized\n\r\n",
    b"HTTP/1.1 100 Continue\r\nX: x\ry\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n",
]
CUT_HEADS = [
    b"HTTP/1.1 200 OK", b"HTTP/1.1 200 OK\r", b"HTTP/1.1 200 OK\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 0",
    b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r",
    b"HTTP/1.1 302 Found\r\nLocation: /next\r\n", b"HTTP/1.1 100 Continue\r\n\r\n",
]
# http.client alone reads each of these as the 100, 200, 302, 401, 403 or 429 it resembles.
MALFORMED_STATUSES = [
    *(b"HTTP/1.1 %s X\r\nLocation: /next\r\nContent-Length: 3\r\n\r\n" % status for status in (
        b"2_00", b"+200", b"0200", b"3_02", b"+302", b"0302", b"4_01", b"+401", b"0401", b"+403", b"4_29")),
    *(b"HTTP/1.1 %s Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n" % status
      for status in (b"1_00", b"+100", b"0100")),
    *(b"HTTP/1.1 100 Continue\r\nX: y\r\n\r\nHTTP/1.1 %s X\r\nLocation: /next\r\nContent-Length: 3\r\n\r\n" % status
      for status in (b"1_00", b"2_00", b"+302", b"+401")),
    # It also splits on these bytes, so the token it reads is not the well-formed one.
    b"HTTP/1.1\xa02_00 200 OK\r\nContent-Length: 3\r\n\r\n",
    b"HTTP/1.1\x1c+302 200 OK\r\nLocation: /next\r\nContent-Length: 0\r\n\r\n",
]


@pytest.mark.parametrize("on_api", [True, False])
@pytest.mark.parametrize("head", [*MALFORMED_HEADS, *MALFORMED_STATUSES])
def test_malformed_heads_fail_without_waiting_for_a_body_or_following(read, relay, head, on_api):
    done, waited = threading.Event(), []

    def stalled():
        yield head
        waited.append(not done.wait(4))  # no body comes, so a child that wants one outlasts this
    before = [] if on_api else [moved(BLOB)]
    try:
        assert blocked(read, *before, stalled(), ok(b"sentinel")) == failure(job_log.INCOMPLETE)
    finally:
        done.set()
    assert True not in waited and len(relay.requests) == len(relay.connects) == len(before) + 1


@pytest.mark.parametrize("head", CUT_HEADS)
def test_headers_cut_by_eof_are_incomplete(read, relay, head):
    assert blocked(read, head, ok(b"sentinel")) == failure(job_log.INCOMPLETE)
    assert len(relay.requests) == 1


def test_no_response_at_all_is_still_a_connection_failure(read):
    assert blocked(read, b"") == failure(job_log.CONNECTION)


def test_valid_headers_survive_interim_replies_and_split_writes(read):
    wire = b"HTTP/1.1 100 Continue\r\nX: y\r\n\r\n" + ok(b"a\rb\nc\r\n", ("X-Empty", ""))
    assert read(moved(BLOB), (wire[i:i + 1] for i in range(len(wire)))) == "a\rb\nc\r\n"


@pytest.mark.parametrize("line", [b"HTTP/1.1 %s", b"HTTP/1.1 %s ", b"HTTP/1.1  \t%s\t OK", b"HTTP/1.0 %s 2_00 +401", b"HTTP/1.1 %s \xa0"])
def test_three_digit_statuses_keep_their_meaning_with_any_spacing_or_reason(read, relay, line):
    def head(status, fields):
        return line % status + b"\r\nX: HTTP/1.1 2_00 OK\r\n" + fields + b"\r\n"
    interim, log = head(b"100", b""), head(b"200", b"Content-Length: 3\r\n") + b"abc"
    assert read(head(b"302", b"Location: /next\r\nContent-Length: 0\r\n"), interim * 2 + log) == "abc"
    assert len(relay.requests) == 2
    assert blocked(read, head(b"401", b"Content-Length: 0\r\n")) == failure(job_log.UNAUTHORIZED)


class Socket:
    """Stands in for a connected TLS socket and records how its response stream is used."""

    def __init__(self, wire):
        outer, self.calls, self.closed = self, [], False

        class Stream(io.BytesIO):
            def readline(self, *args):
                outer.calls.append("readline")
                return super().readline(*args)

            def read(self, *args):
                outer.calls.append("read")
                return super().read(*args)
        self.stream = Stream(wire)

    def makefile(self, mode):
        return self.stream

    def sendall(self, data):
        pass

    def close(self):
        self.closed = True


@pytest.fixture
def open_wire(monkeypatch):
    def run(wire):
        sock = Socket(wire)

        def connect(connection):
            assert connection._context.check_hostname and connection._context.verify_mode == ssl.CERT_REQUIRED
            connection.sock = sock
        monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)
        return sock, lambda: job_log._opener({}).open(urllib.request.Request(BLOB), timeout=5)
    return run


def test_header_guard_hands_the_original_stream_back_for_the_body(open_wire):
    sock, open_ = open_wire(ok(b"a\rb\nc"))
    with open_() as response:
        assert response.fp is sock.stream and sock.calls == ["readline"] * 3
        assert response.read(5) == b"a\rb\nc"
    assert sock.stream.closed and sock.closed


@pytest.mark.parametrize("head", [*MALFORMED_HEADS, *MALFORMED_STATUSES, *CUT_HEADS, b"", b"HTTQ/1.1 200 OK\r\n\r\n", b"HTTP/1.1 2x0 OK\r\n\r\n",
                                  b"HTTP/2 200 OK\r\n\r\n", b"HTTP/1.1 200 OK\r\nX: " + b"x" * 70_000 + b"\r\n\r\n"])
def test_failed_header_reads_close_everything_and_never_read_a_body(open_wire, head):
    sock, open_ = open_wire(head)
    with pytest.raises(http.client.HTTPException):
        open_()
    assert set(sock.calls) == {"readline"} and sock.stream.closed and sock.closed


def test_header_guard_is_limited_to_job_logs():
    assert http.client.HTTPSConnection.response_class is http.client.HTTPResponse
    handlers = urllib.request.build_opener().handlers
    assert not any(type(handler).__module__ == job_log.__name__ for handler in handlers)


# Parent handling of a misbehaving child

@pytest.mark.parametrize("script", [
    "exit 0", "printf 2sentinel", "printf sentinel; exit 10", "exit 1", "exit 99", "echo sentinel >&2; exit 3",
    "kill -9 $$", "printf '0%020000d' 0", "printf 1", None,
])
def test_invalid_child_output_is_a_fixed_failure(monkeypatch, tmp_path, script):
    child = tmp_path / "child"
    if script is not None:
        child.write_text(f"#!/bin/sh\n{script}\n")
        child.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(child))
    github = GitHub("owner/repo", "SECRET", env={"SECRET": TOKEN})
    message, code = blocked(lambda: github._api(PATH, raw=True))
    assert "reader failed" in message and code == "SCMFailed"


@pytest.mark.parametrize("script,truncated,ending", [("printf 0", False, ""), ("printf 1x", True, "x")])
def test_smallest_valid_child_records(monkeypatch, tmp_path, script, truncated, ending):
    child = tmp_path / "child"
    child.write_text(f"#!/bin/sh\n{script}\n")
    child.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(child))
    log = GitHub("owner/repo", "SECRET", env={"SECRET": TOKEN})._api(PATH, raw=True)
    assert log.startswith("[truncated;") == truncated and log.endswith(ending) and (truncated or not log)


def test_kernel_caps_child_output(tmp_path):
    source = ("import sys; from oh_factory import job_log\n"
              "job_log.download = lambda *a: b'0' * 1_000_000\n"
              "job_log.main('/x')")
    with (tmp_path / "out").open("wb") as output:
        result = subprocess.run([sys.executable, "-c", source], input=b"token", stdout=output,
                                stderr=subprocess.DEVNULL, timeout=30)
    assert result.returncode and (tmp_path / "out").stat().st_size <= job_log.RECORD_LIMIT


# In-process boundaries that the wire cannot show

class Response:
    """Body reads fail unless a body was supplied."""

    def __init__(self, wire, body=None):
        status, head = wire.split(b"\r\n", 1)
        self.status = int(status.split()[1])
        self.headers = parse_headers(io.BytesIO(head))
        self.body, self.closed = body and io.BytesIO(body), False

    def read(self, size):
        assert self.body and size <= 8192, "response body must stay unread"
        return self.body.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True


@pytest.fixture
def exchange(monkeypatch):
    def run(*responses):
        opened = []

        def open_(request, timeout):
            assert all(r.closed for r in responses[:len(opened)]), "previous hop still open"
            opened.append(request)
            return responses[len(opened) - 1]
        opener = type("Opener", (), {"open": staticmethod(open_)})
        monkeypatch.setattr(job_log, "_opener", lambda *a: opener)
        try:
            return job_log.download(TOKEN, "/" + PATH), opened
        except job_log.Failure as error:
            return error.code, opened
        finally:
            assert all(r.closed for r in responses[:len(opened)])
    return run


def test_redirect_bodies_are_closed_unread_and_hops_are_bounded(exchange):
    code, opened = exchange(Response(moved("/one")), *(Response(moved(f"{BLOB}&n={n}")) for n in range(9)))
    assert code == job_log.REDIRECT and len(opened) == 6
    record, opened = exchange(*(Response(moved(f"{BLOB}&n={n}")) for n in range(5)), Response(ok(b"log"), b"log"))
    assert record == b"0log" and len(opened) == 6
    assert [r.has_header("Authorization") for r in opened] == [True] + [False] * 5


@pytest.mark.parametrize("target", [
    BLOB.replace("https", "http"), "https://logs1.blob.core.windows.net:8443/x", "https://logs1.blob.core.windows.net:/x",
    "https://user@logs1.blob.core.windows.net/x", "https://10.0.0.1/x", "https://[::1]/x", "https://localhost/x",
    "https://logs1.blob.core.windows.net./x", "https://a.b.blob.core.windows.net/x", "https://evilblob.core.windows.net/x",
    "https://x.blob.core.windows.net.evil.example/x", "https://[bad/x", "https://api.github.com:8443/x",
    "https://u@api.github.com/x", "https://api.github.com:bad/x", "file:///etc/passwd", "//evil.example/x",
    "https://\u212aogs.blob.core.windows.net/x", "https://logs1.blob.core.windows.net\\@evil.example/x",
    "https://logs1.blob.core.windows.net/a b", "", f"{BLOB}&{'x' * 8192}",
    # Malformed references that urljoin would resolve to the current, credentialed host.
    "https:///next", "https:next", "https:/next", "HTTPS:next", "https:", "https://", "//", "///next", "https://?x",
    "https://api.github.com:/next", "https://api.github.com:0443/next", "//api.github.com:/next",
    "https://@api.github.com/next", "https://api.github.com./next", "https://api.github.com:443:443/next",
    "/next%zz", "/next%2", "/ne\\xt", "/ne<xt", "/next?a=[b]", "/next#a#b", "1:next", ":443/next",
])
def test_unapproved_redirect_targets_get_no_connection(exchange, target):
    wire = f"HTTP/1.1 302 Found\r\nLocation: {target}\r\n\r\n".encode("utf-8")
    code, opened = exchange(Response(wire))
    assert code == job_log.REDIRECT and len(opened) == 1


@pytest.mark.parametrize("wire", [
    reply(302), reply(302, [("Location", BLOB), ("Location", BLOB)]), reply(300, [("Location", BLOB)]), reply(304)])
def test_missing_multiple_or_unsupported_redirects_are_refused(exchange, wire):
    assert exchange(Response(wire))[0] == job_log.REDIRECT


@pytest.mark.parametrize("target,url", [
    ("/next?a=b:c/d?e%2F#f", "https://api.github.com/next?a=b:c/d?e%2F"),
    ("other/x", f"https://api.github.com/{PATH.rpartition('/')[0]}/other/x"),
    ("//API.GitHub.com:443/next", "https://api.github.com/next"),
    ("HTTPS://api.github.com/next", "https://api.github.com/next"),
])
def test_well_formed_api_references_still_resolve(exchange, target, url):
    record, opened = exchange(Response(moved(target)), Response(ok(b"log"), b"log"))
    assert record == b"0log" and opened[1].full_url == url and opened[1].has_header("Authorization")


@pytest.mark.parametrize("fields", [
    b"Location: /next\r\nbroken header\r\nLocation: /hidden", b"broken header\r\nLocation: /next",
    b" folded\r\nLocation: /next", b": nameless\r\nLocation: /next", b"Location: /next\r\nLocation : /hidden",
    b"Location: /next\r\n /folded", b"Location: /next\r\n ", b"Location: /ne\x00xt",
    b"From x\r\nLocation: /next", b"Location: /next\r\nFrom x", b"A: b\r\nFrom x\r\nLocation: /next",
    b"Location: /next\r\nA: b\r\rLocation: /hidden", b"Location: /next\r\nA: b\rLocation: /hidden",
])
def test_defective_redirect_headers_are_refused_unread(exchange, fields):
    code, opened = exchange(Response(b"HTTP/1.1 302 Found\r\n" + fields + b"\r\n\r\n"))
    assert code == job_log.REDIRECT and len(opened) == 1


def test_download_host_cannot_return_to_the_api(exchange):
    code, opened = exchange(Response(moved(BLOB)), Response(moved("https://api.github.com/x")))
    assert code == job_log.REDIRECT and len(opened) == 2


@pytest.mark.parametrize("headers", [
    [("Transfer-Encoding", "chunked")], [("Content-Length", 3), ("Transfer-Encoding", "identity")],
    [("Content-Length", 3), ("Content-Encoding", "gzip")], [("Content-Length", 3), ("Content-Length", 3)],
    [("Content-Length", "-3")], [("Content-Length", "+3")], [("Content-Length", "1_0")], [("Content-Length", "3, 3")],
    [("Content-Length", "")], [("Content-Length", "9" * 19)], [],
])
def test_unsupported_framing_is_never_read(exchange, headers):
    assert exchange(Response(moved(BLOB)), Response(reply(200, headers)))[0] == job_log.INCOMPLETE
    # An API 403 with such a body cannot prove an auth failure; confirming headers still can.
    assert exchange(Response(reply(403, headers)))[0] == job_log.INCOMPLETE
    assert exchange(Response(reply(403, [("Retry-After", 1), *headers])))[0] == job_log.RATE_LIMITED


@pytest.mark.parametrize("fields", [
    b"From x\r\nContent-Length: 3", b"Content-Length: 3\r\nFrom x", b"broken\r\nContent-Length: 3",
    b"Content-Length: 3\r\nA: b\r\rTransfer-Encoding: chunked", b"Content-Length: 3\r\n 3",
    b"Content-Length: 3\r\nContent-Encoding: identity\r\n gzip", b"Content-Length: 3\r\nContent-Encoding: identity\xa0",
])
def test_malformed_framing_headers_are_never_read(exchange, fields):
    head = b" Fixture\r\n" + fields + b"\r\n\r\n"
    code, opened = exchange(Response(moved(BLOB)), Response(b"HTTP/1.1 200" + head))
    assert code == job_log.INCOMPLETE and len(opened) == 2
    code, opened = exchange(Response(b"HTTP/1.1 403" + head))
    assert code == job_log.INCOMPLETE and len(opened) == 1


@pytest.mark.parametrize("values", [
    ("0", "1"), ("1", "0"), ("1", "0", "1"), ("1", "2"), ("0, 1",), ("0 ",), ("00",), ("",), ("-1",), ("x",), ("1\r\n 0",),
])
def test_unclear_rate_limit_headers_never_request_credentials(exchange, values):
    fields = [("X-RateLimit-Remaining", value) for value in values]
    assert exchange(Response(sized(403, b"", *fields)))[0] == job_log.RATE_LIMITED


@pytest.mark.parametrize("values", [("4999",), ("10 ",), ("7", "7")])
def test_a_clear_remaining_quota_still_reports_missing_access(exchange, values):
    fields = [("x-ratelimit-remaining", value) for value in values]
    assert exchange(Response(sized(403, b"no", *fields), b"no"))[0] == job_log.FORBIDDEN


@pytest.mark.parametrize("status,code", [(401, job_log.UNAUTHORIZED), (429, job_log.RATE_LIMITED), (500, job_log.API_ERROR)])
def test_status_only_api_errors_are_closed_unread(exchange, status, code):
    assert exchange(Response(sized(status, b"x")))[0] == code


def test_download_errors_are_closed_unread(exchange):
    assert exchange(Response(moved(BLOB)), Response(sized(403, b"x")))[0] == job_log.DOWNLOAD_ERROR


@pytest.mark.parametrize("secrets", [{b"secret-token"}, {b"secret", b"secret-token", b"token=abc"}])
def test_redaction_is_exact_at_every_chunk_boundary(secrets):
    text = b"a secret-token, secretsecret-token token=abc secret-toke secret-token"
    pattern = re.compile(b"|".join(sorted(secrets, key=len, reverse=True)))
    for size in range(1, len(text) + 1):
        chunks = [text[i:i + size] for i in range(0, len(text), size)]
        assert b"".join(job_log.redact(chunks, secrets)) == pattern.sub(b"[REDACTED]", text)


@pytest.mark.parametrize("secrets,text,expected", [
    ({b"ABCDEF", b"DEF12345678901234"}, b"<ABCDEF12345678901234>", b"<[REDACTED]>"),
    ({b"abcd", b"cdef", b"efgh"}, b"<abcdefgh>abcd", b"<[REDACTED]>[REDACTED]"),
    ({b"abcdefgh", b"cd", b"ghij"}, b"<abcdefghij>", b"<[REDACTED]>"),
    ({b"aba"}, b"<ababa>", b"<[REDACTED]>"),
    ({b"ab", b"cd"}, b"<abcd>", b"<[REDACTED][REDACTED]>"),
])
def test_overlapping_secrets_are_fully_suppressed_at_every_chunk_boundary(secrets, text, expected):
    for size in range(1, len(text) + 1):
        chunks = [text[i:i + size] for i in range(0, len(text), size)]
        assert b"".join(job_log.redact(chunks, secrets)) == expected


def test_redaction_matches_an_independent_byte_mask():
    random = Random(15)
    for _ in range(3000):
        secrets = {bytes(random.choices(b"ab", k=random.randint(1, 6))) for _ in range(random.randint(1, 4))}
        text = bytes(random.choices(b"abc", weights=(4, 4, 1), k=random.randint(0, 40)))
        # Keep exactly the bytes that no occurrence of any secret covers.
        hidden = {i + n for s in secrets for i in range(len(text)) if text.startswith(s, i) for n in range(len(s))}
        chunks, rest = [], text
        while rest:
            size = random.randint(1, 9)
            chunks.append(rest[:size])
            rest = rest[size:]
        output = b"".join(job_log.redact(chunks, secrets))
        assert output.replace(b"[REDACTED]", b"") == bytes(b for i, b in enumerate(text) if i not in hidden)
        assert (b"[REDACTED]" in output) == bool(hidden)


def test_overlap_across_reads_and_the_tail_cut_leaves_no_suffix(exchange):
    # The token's end is the start of the echoed query, so the two secrets share bytes.
    token, query = TOKEN.encode(), f"{TOKEN[-5:]}=1&sig=short"
    joined = token[:-5] + query.encode()
    blob = f"https://logs1.blob.core.windows.net/x?{query}"
    for start in range(8192 - len(joined) - 1, 8194):  # crosses the first 8 KiB read
        for padding in (0, DIAGNOSTIC_LIMIT - 5, DIAGNOSTIC_LIMIT + 1):  # around and beyond the tail cut
            body = b"." * start + joined + b"." * padding
            record, _ = exchange(Response(moved(blob)), Response(ok(body), body))
            assert record[1:].strip(b".") in [b"[REDACTED]"[n:] for n in range(11)]
            assert record[:1] == (b"1" if len(body) > DIAGNOSTIC_LIMIT else b"0")


def test_only_bare_signatures_have_a_minimum_length():
    def forms(query, location="/log"):
        return job_log._signed_forms(location, "https://logs1.blob.core.windows.net/log" + query)
    url = b"https://logs1.blob.core.windows.net/log"
    assert forms("?sv=25&sig=abc") == {b"/log", url + b"?sv=25&sig=abc", b"sv=25&sig=abc"}
    assert forms("") == {b"/log", url}
    assert b"x" * 15 not in forms("?sig=" + "x" * 15) and b"x" * 16 in forms("?sig=" + "x" * 16)
    encoded = forms("?sig=" + "%2B" * 15)  # long as sent, short once decoded
    assert b"%2B" * 15 in encoded and b"+" * 15 not in encoded


def test_short_signed_query_echo_is_redacted(read):
    assert read(moved("https://logs1.blob.core.windows.net/x?sig=abc"), ok(b"sig=abc|abc")) == "[REDACTED]|abc"


def test_tail_cut_never_leaves_a_token_fragment(exchange):
    token = TOKEN.encode()
    for padding in range(DIAGNOSTIC_LIMIT - len(token) - 2, DIAGNOSTIC_LIMIT + 3):
        body = b"." * 9000 + token + b"." * padding
        record, _ = exchange(Response(moved(BLOB)), Response(ok(body), body))
        assert record[:1] == b"1" and len(record) <= job_log.RECORD_LIMIT
        assert record[1:].strip(b".") in [b"[REDACTED]"[n:] for n in range(11)]


# Proxy configuration

@pytest.fixture
def proxy_env(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)

    def forbidden(*args):
        pytest.fail("consulted OS proxy settings")
    for name in ("getproxies_macosx_sysconf", "proxy_bypass_macosx_sysconf"):
        monkeypatch.setattr(urllib.request, name, forbidden, raising=False)
    connections = []

    def https_open(handler, request):
        connections.append((request.host, request._tunnel_host))
        return Response(ok(b""), b"")
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", https_open)

    def connect(**env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        job_log.download(TOKEN, "/" + PATH)
        return connections[-1]
    connect.connections = connections
    return connect


@pytest.mark.parametrize("env,expected", [
    ({}, ("api.github.com", None)),
    ({"ALL_PROXY": "http://ignored:1"}, ("api.github.com", None)),
    ({"HTTPS_PROXY": "http://proxy.test:3128/"}, ("proxy.test:3128", "api.github.com")),
    ({"HTTPS_PROXY": "http://proxy.test"}, ("proxy.test:80", "api.github.com")),
    ({"HTTPS_PROXY": "http://user:p%40ss@[::1]:3128"}, ("[::1]:3128", "api.github.com")),
    ({"HTTPS_PROXY": "http://[::ffff:127.0.0.1]"}, ("[::ffff:127.0.0.1]:80", "api.github.com")),
    ({"HTTPS_PROXY": "http://[::1]:1", "NO_PROXY": "*"}, ("api.github.com", None)),
    ({"HTTPS_PROXY": "http://upper:1", "https_proxy": "http://lower:2"}, ("lower:2", "api.github.com")),
    ({"HTTPS_PROXY": "http://upper:1", "https_proxy": ""}, ("api.github.com", None)),
    ({"HTTPS_PROXY": "http://proxy:1", "NO_PROXY": "github.com"}, ("api.github.com", None)),
    ({"HTTPS_PROXY": "http://proxy:1", "NO_PROXY": "*", "no_proxy": "other.test"}, ("proxy:1", "api.github.com")),
])
def test_proxy_selection_uses_only_the_environment(proxy_env, env, expected):
    assert proxy_env(**env) == expected


@pytest.mark.parametrize("bypass", ["", "*"])
@pytest.mark.parametrize("proxy", [
    "https://proxy:1", "socks5://proxy:1", "proxy:1", "http://", "http://:1", "http://proxy:0", "http://proxy:65536",
    "http://proxy:x", "http://proxy:1/path", "http://proxy:1?q", "http://proxy:1#f", "http://pro\nxy:1", "http://proxy:1\n",
    "http://a..b:1", "http://a@b@proxy:1", "http://[::::]:3128", "http://u:p@[1::2::3]:1", "http://[12345::]:1",
    "http://[1.2.3.4]:1", "http://[:]", "http://[::ffff:1.2.3.999]:1", "http://[::1:1", "http://::1:1",
    "http://u:%ZZ@proxy:1", "http://u:%@proxy:1", "http://u:%1@proxy:1", "http://%4x:p@proxy:1", "http://u:%%41@proxy:1",
    "http://u:p%2@[::1]:1", "http://u:\udcff@proxy:1", "http://pro%78y:1",
    "http://u:%FF@proxy:1", "http://u:%C3%28@proxy:1", "http://%FE:p@proxy:1", "http://%FF@proxy:1",
    "http://%C3:%A9@proxy:1", "http://u:%ED%A0%80@proxy:1", "http://u:%C0%AF@[::1]:1", "http://u:\u00e9%A9@proxy:1",
])
def test_unsupported_proxies_fail_even_when_bypassed(proxy_env, proxy, bypass):
    with pytest.raises(job_log.Failure) as raised:
        proxy_env(HTTPS_PROXY=proxy, NO_PROXY=bypass)
    assert raised.value.code == job_log.CONNECTION and proxy_env.connections == []


@pytest.mark.parametrize("bypass,api,blob", [
    ("", True, True),
    ("api.github.com:443", True, True),  # API requests never carry a port
    ("api.github.com", False, True),
    ("API.GitHub.com", False, True),
    (".github.com", False, True),
    ("logs1.blob.core.windows.net", True, False),
    ("*", False, False),
])
@pytest.mark.parametrize("location", [
    "/next", "//api.github.com:443/next", "https://api.github.com/next", "https://api.github.com:443/next",
    "https://API.GITHUB.COM/next", "HTTPS://Api.GitHub.com:443/next",
])
def test_every_api_hop_takes_the_route_of_the_host_it_requests(proxy_env, monkeypatch, location, bypass, api, blob):
    routes = []
    replies = [moved(location), moved("later?a=1"), moved(BLOB), ok(b"")]

    def https_open(handler, request):
        routes.append((request.host, request._tunnel_host, request.has_header("Authorization")))
        return Response(replies[len(routes) - 1], b"")
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", https_open)
    proxy_env.connections.append(None)
    proxy_env(HTTPS_PROXY="http://proxy:1", NO_PROXY=bypass)

    def route(host, proxied, token):
        return ("proxy:1", host, token) if proxied else (host, None, token)
    assert routes == [route("api.github.com", api, True)] * 3 + [
        route("logs1.blob.core.windows.net", blob, False)]


@pytest.mark.parametrize("bypass,proxied", [
    ("logs1.blob.core.windows.net:443", True), ("LOGS1.blob.core.windows.net", False)])
def test_blob_bypass_uses_the_blob_authority_as_sent(proxy_env, monkeypatch, bypass, proxied):
    routes = []
    replies = [moved(BLOB), moved(BLOB.replace(".net/", ".net:443/")), ok(b"")]

    def https_open(handler, request):
        routes.append(request.host == "proxy:1")
        return Response(replies[len(routes) - 1], b"")
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", https_open)
    proxy_env.connections.append(None)
    proxy_env(HTTPS_PROXY="http://proxy:1", NO_PROXY=bypass)
    # Only the second download hop spells out the port that the first entry names.
    assert routes == [True, proxied, False]


def test_child_keeps_the_proxy_after_an_api_redirect_names_the_port(read, relay):
    assert read(moved("https://API.github.com:443/next"), moved(BLOB), ok(b"log"), NO_PROXY=API_HOST) == "log"
    assert relay.connects == [API_HOST, API_HOST, BLOB_HOST]


@pytest.mark.parametrize("userinfo,sent", [
    ("us%C3%A9r:p%C3%A4%25%3A%40ss", "us\u00e9r:p\u00e4%:@ss"),
    ("%F0%9F%94%91:%E2%82%ac", "\U0001f511:\u20ac"),
    ("us\u00e9r:p%C3%A4", "us\u00e9r:p\u00e4"),
    ("u:%25FF", "u:%FF"),
])
def test_valid_proxy_credentials_reach_the_proxy_exactly(read, relay, userinfo, sent):
    assert read(moved(BLOB), ok(b"log"), HTTPS_PROXY=relay.url.replace("//", f"//{userinfo}@")) == "log"
    assert [b64decode(auth).decode() for auth in relay.proxy_auth] == [sent] * 2


@pytest.mark.parametrize("bypass", ["", "*"])
def test_child_refuses_undecodable_proxy_credentials(read, relay, bypass):
    proxy = relay.url.replace("//", "//u:%FF@")
    assert blocked(read, HTTPS_PROXY=proxy, NO_PROXY=bypass) == failure(job_log.CONNECTION)
    assert relay.connects == []
