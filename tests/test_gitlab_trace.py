"""GitLab job traces from wire bytes to feedback evidence, over simulated sockets only."""

import io
import json
import ssl
import urllib.request
from email.message import Message
from http.client import HTTPException, HTTPSConnection
from types import SimpleNamespace

import pytest

from oh_factory import gitlab as adapter
from oh_factory._vendor import gitlab as transport
from oh_factory.errors import StageBlocked
from oh_factory.feedback import DIAGNOSTIC_LIMIT

TOKEN = "sentinel"
FIXED = "GitLab request failed; check connectivity, response and same-origin redirects"
NOTICE = "[truncated; showing diagnostic tail]\n"
OK = b"HTTP/1.1 200 OK\r\n"
CHUNKED = OK + b"Transfer-Encoding: chunked\r\n\r\n"
CLEAN = OK + b"Content-Length: 9\r\n\r\nlog clean"
# A CONNECT reply that breaks every origin header rule, which urllib accepts.
ODD_CONNECT = b"HTTP/1.1 200 Connection established\nMissing-Colon\nX: y\rZ: z\r\n\r\n"


class Wire(io.BytesIO):
    """A socket stream that records body reads and allows only bounded ones."""

    def __init__(self, data, failure=None):
        super().__init__(data)
        self.reads, self.consumed, self.failure = [], 0, failure

    def readline(self, limit=-1):
        assert 0 < limit <= 65537
        line = super().readline(limit)
        self.consumed += len(line)
        return line

    def read(self, size=-1):
        assert 0 <= size <= 8192
        self.reads.append(size)
        data = super().read(size)
        self.consumed += len(data)
        if self.failure and len(data) < size:
            raise self.failure
        return data

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)


class Socket:
    def __init__(self, *streams):
        self.streams, self.sent = list(streams), b""

    def makefile(self, *args, **kwargs):
        return self.streams.pop(0)

    def sendall(self, data):
        self.sent += bytes(data)

    def close(self):
        pass


@pytest.fixture
def connect(monkeypatch):
    """Serve one socket through urllib's real opener; a second connection fails the test."""
    monkeypatch.setattr(urllib.request, "getproxies", urllib.request.getproxies_environment)
    for name in ("http", "https", "all", "no"):
        monkeypatch.delenv(f"{name}_proxy", raising=False)
        monkeypatch.delenv(f"{name.upper()}_PROXY", raising=False)

    def connect(*streams):
        sock, hosts = Socket(*streams), []

        def open_socket(connection):
            assert connection._context.verify_mode == ssl.CERT_REQUIRED and connection._context.check_hostname
            assert not hosts, "unexpected second connection"
            hosts.append(connection.host)
            connection.sock = sock
            if connection._tunnel_host:
                connection._tunnel()  # the real CONNECT exchange
        monkeypatch.setattr(HTTPSConnection, "connect", open_socket)
        return sock, hosts
    return connect


def client(token=TOKEN):
    gitlab = adapter.GitLab("group/repo", "PUBLISHER", "https://gitlab.example/api/v4", env={"PUBLISHER": token})
    gitlab._project_data = {"id": 42}
    return gitlab


@pytest.fixture
def poll(connect):
    """Run feedback() for one failed job whose trace reply is the given bytes."""
    def poll(wire, token=TOKEN, proxy=None, **job):
        stream = wire if isinstance(wire, Wire) else Wire(wire)
        _, hosts = connect(*([Wire(proxy)] if proxy else []), stream)
        gitlab = client(token)
        pipeline = {"id": 1, "sha": "head", "ref": "branch", "project_id": 42, "source": "push", "status": "failed"}
        failed = {"id": 9, "status": "failed", "commit": {"id": "head"}, "name": "unit", "stage": "test",
                  "failure_reason": None, "web_url": "https://gitlab.example/jobs/9", **job}

        def api(path, **kwargs):
            if path.endswith("/jobs"):
                return [failed]
            return [pipeline] if path.endswith("merge_requests/7/pipelines") else pipeline
        gitlab._api = api
        try:
            snapshot = gitlab.feedback(SimpleNamespace(number=7, sha="head", branch="branch"), {})
        finally:
            assert len(hosts) == 1
        (finding,) = snapshot.findings
        return finding.body
    return poll


@pytest.fixture
def trace(poll):
    return lambda wire, **kwargs: json.loads(poll(wire, **kwargs))["trace"]


@pytest.fixture
def refused(poll):
    """Require a fixed error and no snapshot, with nothing consumed past the first `limit` bytes."""
    def refused(wire, limit=None, message=FIXED, code="SCMFailed", **kwargs):
        stream = wire if isinstance(wire, Wire) else Wire(wire)
        with pytest.raises(StageBlocked) as raised:
            poll(stream, **kwargs)
        assert (str(raised.value), raised.value.code) == (message, code)
        if limit is not None:
            assert stream.consumed <= limit
        return stream
    return refused


@pytest.fixture
def refused_head(refused):
    def refused_head(head, **kwargs):
        assert refused(head + b"sentinel", len(head), **kwargs).reads == []
    return refused_head


@pytest.fixture
def redirects(monkeypatch):
    seen, original = [], transport._OriginRedirect.redirect_request

    def spy(self, req, fp, code, *args):
        seen.append(code)
        return original(self, req, fp, code, *args)
    monkeypatch.setattr(transport._OriginRedirect, "redirect_request", spy)
    return seen


def head(status, *lines):
    return b"\r\n".join([b"HTTP/1.1 " + status, *lines, b"", b""])


def fixed(body):
    return OK + b"Content-Length: %d\r\n\r\n" % len(body) + body


def chunks(body, size=137):
    parts = [body[i:i + size] for i in range(0, len(body), size)]
    return CHUNKED + b"".join(b"%x\r\n%b\r\n" % (len(p), p) for p in parts) + b"0\r\n\r\n"


def closed(body):
    return OK + b"\r\n" + body


# Redaction happens before the tail is cut

@pytest.mark.parametrize("frame", [fixed, chunks, closed])
@pytest.mark.parametrize("token,filler", [
    ("fixture-publisher-" + "0123456789abcdefghij" * 12, "."),
    # Multibyte text keeps more of the byte tail, so even a short token leaked.
    ("glpat-fixture0123456789abc", "é"),
])
def test_token_split_by_the_tail_cut_leaves_no_fragment(trace, frame, token, filler):
    filler = filler.encode()
    kept = len(token) // 2  # bytes of the token that the last DIAGNOSTIC_LIMIT + 1 bytes still hold
    rest = filler * ((DIAGNOSTIC_LIMIT + 1 - kept) // len(filler))
    output = trace(frame(b"x" * 100 + token.encode() + rest), token=token)
    assert output.startswith(NOTICE) and len(output) <= DIAGNOSTIC_LIMIT
    assert not any(token[i:i + 6] in output for i in range(len(token) - 5))
    assert output.endswith(filler.decode() * 100)


@pytest.mark.parametrize("body,token,expected", [
    (b"a" * 8188 + b"sentinelz", TOKEN, "a" * 8188 + "[REDACTED]z"),  # crosses a read
    (b"x aabaabaa y", "aabaa", "x [REDACTED] y"),
    (b"a REDACTED b", "REDACTED", "a [REDACTED] b"),
    (b"a trace b", "trace", "a [REDACTED] b"),
    (b"[REDACTED] x", TOKEN, "[REDACTED] x"),
    (b"\xff sentinel", TOKEN, "\ufffd [REDACTED]"),
], ids=["read-boundary", "overlap", "token-REDACTED", "token-trace", "literal-marker", "invalid-utf8"])
def test_trace_redaction_is_exact(trace, body, token, expected):
    assert trace(fixed(body), token=token) == expected


def test_multibyte_character_split_by_the_tail_cut(trace):
    assert trace(fixed("é".encode() * 20_000)) == NOTICE + "\ufffd" + "é" * (DIAGNOSTIC_LIMIT // 2)


@pytest.mark.parametrize("body,token", [
    (b"longsentineltoken" * 1000, "longsentineltoken"),
    (b"ab" * 3000, "ab"),
    # The expanded bytes pass the limit, but the kept tail has fewer characters than that.
    (b"ab" * 1400 + "é".encode() * 3000, "ab"),
], ids=["redaction-shrinks", "redaction-expands", "multibyte-expands"])
def test_truncation_notice_survives_a_size_change(trace, body, token):
    output = trace(fixed(body), token=token)
    assert output.startswith(NOTICE) and len(output) <= DIAGNOSTIC_LIMIT and token not in output[len(NOTICE):]


@pytest.mark.parametrize("size", [DIAGNOSTIC_LIMIT, DIAGNOSTIC_LIMIT + 1])
def test_truncation_notice_starts_past_the_limit(trace, size):
    assert trace(fixed(b"a" * size)).startswith(NOTICE) == (size > DIAGNOSTIC_LIMIT)


# Header lines and structure

@pytest.mark.parametrize("reply", [
    head(b"200 OK", b"X: y\rContent-Length: 5"),
    head(b"401 No", b"X: y\rContent-Length: 0"),
    head(b"403 No", b"X: y\rContent-Length: 0"),
    head(b"302 Found", b"X: y\rLocation: /n"),
    head(b"200 O\rK"),
    head(b"100 Continue", b"X: y\rZ: z") + OK + b"Content-Length: 8\r\n\r\n",
    head(b"100 Continue") + head(b"200 OK", b"X: y\rContent-Length: 5"),
    OK + b"X: y\r\r\nContent-Length: 8\r\n\r\n",
    OK + b"X: y\nContent-Length: 8\r\n\r\n",
], ids=["200", "401", "403", "302", "status-line", "in-100", "after-100", "cr-crlf", "bare-lf"])
def test_odd_line_endings_are_refused(refused_head, redirects, reply):
    refused_head(reply)
    assert redirects == []


def test_headers_cut_off_before_the_blank_line_are_refused(refused):
    assert refused(OK + b"X: y\r\n").reads == []


@pytest.mark.parametrize("status", [b"200 OK", b"302 Found", b"401 No", b"403 No", b"404 No", b"500 No"])
def test_header_without_a_colon_is_refused_before_its_status_is_used(refused_head, redirects, status):
    refused_head(head(status, b"Location: /n", b"Missing-Colon", b"Content-Length: 8"))
    assert redirects == []


@pytest.mark.parametrize("line", [b"Missing-Colon", b": v", b"X : y", b"From x", b" x: y"],
                         ids=["no-colon", "empty-name", "space-before-colon", "from-line", "continuation"])
@pytest.mark.parametrize("interim", [False, True], ids=["401", "in-100"])
def test_malformed_first_header_is_refused(refused_head, line, interim):
    if interim:
        refused_head(head(b"100 Continue", line) + head(b"200 OK", b"Content-Length: 8"))
    else:
        refused_head(head(b"401 No", line, b"Content-Length: 8"))


@pytest.mark.parametrize("reply", [
    head(b"401 No", b"A: b", b"From x", b"C: d"),
    head(b"401 No", b"A: b", b"From x"),
    head(b"100 Continue") + head(b"100 Continue", b"Missing-Colon") + head(b"200 OK", b"Content-Length: 8"),
], ids=["from-middle", "from-last", "second-100"])
def test_malformed_later_header_is_refused(refused_head, reply):
    refused_head(reply)


@pytest.mark.parametrize("status", [b"200", b"302", b"401", b"403", b"100"])
@pytest.mark.parametrize("prefix,cut", [(b"0", 0), (b"+", 0), (b"0_", 0), (b"_", 1)],
                         ids=["zero", "plus", "zero-underscore", "inner-underscore"])
def test_status_must_be_exactly_three_digits(refused_head, redirects, status, prefix, cut):
    code = status[:cut] + prefix + status[cut:]
    if status == b"100":
        refused_head(head(code + b" Continue") + head(b"200 OK", b"Content-Length: 8"))
    else:
        refused_head(head(code + b" X", b"Location: /n", b"Content-Length: 8"))
    assert redirects == []


@pytest.mark.parametrize("later", [b"0100 Continue", b"0200 OK"])
def test_status_after_an_interim_reply_is_checked_too(refused_head, later):
    refused_head(head(b"100 Continue") + head(later, b"Content-Length: 8") + head(b"200 OK", b"Content-Length: 8"))


@pytest.mark.parametrize("extra", [(), (b"Content-Type: multipart/mixed",)], ids=["plain", "multipart"])
@pytest.mark.parametrize("status", [b"401 No", b"403 No"])
def test_well_formed_denial_is_an_auth_failure(refused_head, status, extra):
    refused_head(head(status, *extra, b"Content-Length: 8"), code="SCMAuthRequired",
                 message="GitLab access denied; check token expiry, api scope and project role")


@pytest.mark.parametrize("status", [404, 500])
def test_other_well_formed_errors_keep_their_message(refused_head, status):
    refused_head(head(b"%d No" % status, b"Content-Length: 8"),
                 message=f"GitLab HTTP {status}; check instance URL, resource ID and permissions")


def test_well_formed_redirect_reaches_the_redirect_policy(refused_head, redirects):
    refused_head(head(b"302 Found", b"Location: /n"))
    assert redirects == [302]


@pytest.mark.parametrize("lines", [
    [b"Content-Range: bytes 0-7/9", b"Content-Length: 8"],
    [b"Content-Encoding: gzip", b"Content-Length: 8"],
    [b"Content-Type: multipart/mixed", b"Content-Length: 8"],
    [b"Content-Length: -1"], [b"Content-Length: +8"], [b"Content-Length: 0_8"], [b"Content-Length: 8, 8"],
    [b"Content-Length:"], [b"Content-Length: x"], [b"Content-Length: " + b"0" * 18 + b"8"],
    [b"Content-Length: 8", b"Content-Length: 8"],
    [b"Transfer-Encoding: chunked", b"Content-Length: 8"],
    [b"Transfer-Encoding: chunked", b"Transfer-Encoding: chunked"],
    [b"Transfer-Encoding: gzip, chunked"], [b"Transfer-Encoding: identity"], [b"Transfer-Encoding: chunked "],
    [b"A: b"] * 101,
], ids=["range", "gzip", "multipart", "negative", "signed", "underscore", "list", "empty", "word", "19-digits",
        "two-lengths", "chunked-and-length", "two-codings", "gzip-chunked", "identity", "chunked-space", "too-many"])
def test_unsupported_success_is_refused_unread(refused_head, lines):
    refused_head(head(b"200 OK", *lines))


@pytest.mark.parametrize("reply", [head(b"204 X", b"Content-Length: 8"), head(b"206 X", b"Content-Length: 8"),
                                   b"JUNK\r\n\r\n", head(b"abc")], ids=["204", "206", "not-http", "word"])
def test_unsupported_status_is_refused_unread(refused_head, reply):
    refused_head(reply)


# Body framing

@pytest.mark.parametrize("before,line", [
    (b"", b"-1\r\n"), (b"", b"-9000\r\n"), (b"4\r\ntest\r\n", b"-9000\r\n"), (b"", b"+4\r\n"), (b"", b"-0\r\n"),
    (b"", b"0x4\r\n"), (b"", b"0_4\r\n"), (b"", b"zz\r\n"), (b"", b"\r\n"), (b"", b"4\n"), (b"", b"0" * 65537),
    (b"", b"4 \r\n"), (b"", b"4\t\r\n"), (b"4\r\ntest\r\n", b"0 \r\n"), (b"", b"4;a\rb\r\n"),
], ids=["negative", "large-negative", "later-negative", "plus", "negative-zero", "0x", "underscore", "word", "empty",
        "bare-lf", "over-long", "space", "tab", "final-space", "extension-cr"])
def test_invalid_chunk_size_is_refused_before_its_payload(refused, before, line):
    start = CHUNKED + before + line
    refused(start + b"sentinel\r\n0\r\n\r\n", len(start))


@pytest.mark.parametrize("body", [
    b"4\r\ntestXX0\r\n\r\n", b"4\r\ntest\n0\r\n\r\n",
    b"4\r\nte", b"4\r\ntest", b"4\r\ntest\r\n", b"4\r\ntest\r\n0", b"4\r\ntest\r\n0\r\n",
    b"4\r\ntest\r\n0\r\nX: ", b"4\r\ntest\r\n0\r\nX: y\r\n",
    b"2000\r\n" + b"a" * 8192 + b"XX0\r\n\r\n", b"9c40\r\n" + b"a" * 40_000 + b"\r\n",
], ids=["delimiter", "lf-delimiter", "eof-payload", "eof-delimiter", "eof-size", "eof-after-zero", "eof-final-line",
        "eof-in-trailer", "eof-after-trailer", "full-tail-delimiter", "full-tail-no-terminator"])
def test_damaged_chunks_are_refused(refused, body):
    refused(CHUNKED + body)


def trailers(*lines):
    return CHUNKED + b"4\r\ntest\r\n0\r\n" + b"".join(line + b"\r\n" for line in lines) + b"\r\n"


@pytest.mark.parametrize("lines", [
    [b"Missing-Colon"], [b"X: y", b"Missing-Colon"], [b"From x"], [b": v"], [b"X : y"], [b"X\t: y"], [b"X Y: z"],
    [b"X(: y"], [b"X\x01: y"], [b"\xe9: y"], [b"X: a\x00b"], [b"X: a\x1bb"], [b"X: a\x0bb"], [b"X: a\x7fb"],
    [b"X: y\rZ: z"], [b"X: y\r"], [b"X: y\nZ: z"],
    [b"X: y", b" z"], [b"X: y", b"\tz"], [b"X: y", b" Z: z"], [b" z"], [b"X: y", b" "], [b"X: " + b"a" * 65535],
], ids=["no-colon", "later-no-colon", "from-line", "empty-name", "space-name", "tab-name", "inner-space",
        "delimiter-name", "control-name", "non-ascii-name", "nul", "esc", "vt", "del", "inner-cr", "cr-crlf",
        "bare-lf", "fold-space", "fold-tab", "fold-colon", "fold-first", "whitespace-line", "over-long"])
def test_malformed_or_folded_trailers_are_refused(refused, lines):
    refused(trailers(*lines))


@pytest.mark.parametrize("lines", [
    [], [b"X: y"], [b"X: y", b"Z: z"], [b"X:"], [b"X:y"], [b"X:\ty\t"], [b"X: a:b"], [b"X: \xe9"],
    [b"!#$%&'*+-.^_`|~09AZaz: y"], [b"X: " + b"a" * 65531],
], ids=["none", "one", "two", "empty-value", "no-space", "tabs", "colon-value", "obs-text", "every-symbol", "longest"])
def test_valid_trailers_are_accepted(trace, lines):
    assert trace(trailers(*lines)) == "test"


@pytest.mark.parametrize("wire,expected", [
    (CLEAN, "log clean"),
    (closed(b"log clean"), "log clean"),
    (head(b"200 OK", b"Content-Encoding: identity", b"Content-Length: 9") + b"log clean", "log clean"),
    (head(b"200 OK", b"X: a", b" b", b"Content-Length: 9") + b"log clean", "log clean"),
    (head(b"200", b"Content-Length: 9") + b"log clean", "log clean"),
    (head(b"100 Continue", b"X: y") + CLEAN, "log clean"),
    (head(b"100 Continue") * 2 + CLEAN, "log clean"),
    (fixed(b""), ""),
    (CHUNKED + b"0\r\n\r\n", ""),
    (CHUNKED + b"1\r\nx\r\n0\r\n\r\n", "x"),
    (CHUNKED + b"000A\r\n0123456789\r\n000\r\n\r\n", "0123456789"),
    (CHUNKED + b"4\r\n\r\n\r\n\r\n0\r\n\r\n", "\r\n\r\n"),
    (CHUNKED + b"4;a=b\r\ntest\r\n0\r\n\r\n", "test"),
    (CHUNKED + b"4 \t;a=b\r\ntest\r\n0 ;c\r\n\r\n", "test"),
], ids=["fixed", "close-delimited", "identity", "folded-header", "no-reason", "one-100", "two-100", "empty-fixed",
        "empty-chunked", "one-byte", "hex-and-zeros", "crlf-payload", "extension", "padded-extension"])
def test_valid_replies_are_accepted(trace, wire, expected):
    assert trace(wire) == expected


@pytest.mark.parametrize("wire", [OK + b"Content-Length: 9\r\n\r\nshort",
                                  OK + b"Content-Length: 40000\r\n\r\n" + b"a" * 30_000], ids=["short", "full-tail"])
def test_short_fixed_length_body_is_refused(refused, wire):
    refused(wire)


@pytest.mark.parametrize("failure", [TimeoutError("sentinel"), ConnectionResetError("sentinel")],
                         ids=["timeout", "reset"])
@pytest.mark.parametrize("start", [OK + b"Content-Length: 20000\r\n\r\n", CHUNKED + b"4e20\r\n", closed(b"")],
                         ids=["fixed", "chunked", "close-delimited"])
def test_failure_during_the_body_returns_no_partial_trace(refused, failure, start):
    stream = refused(Wire(start + b"partial sentinel" * 600, failure))
    assert len(stream.reads) == 2  # one full read, then the failed one


# Other requests keep the standard transport

def test_proxy_reply_is_untouched_and_the_origin_behind_it_is_guarded(trace, refused_head, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    assert trace(CLEAN, proxy=ODD_CONNECT) == "log clean"
    refused_head(head(b"401 No", b"Missing-Colon", b"Content-Length: 8"), proxy=ODD_CONNECT)


@pytest.mark.parametrize("method,body", [("GET", None), ("PUT", {"a": 1})])
def test_json_requests_keep_the_standard_response_parser(connect, method, body):
    # Bare LF endings: a trace reply like this is refused.
    sock, _ = connect(Wire(b'HTTP/1.1 200 OK\nX: y\nContent-Length: 8\n\n{"a": 1}'))
    assert client()._api("/x", method, body) == {"a": 1}
    assert sock.sent.startswith(method.encode() + b" /api/v4/x HTTP/1.1\r\n")
    assert sock.sent.endswith(b'{"a": 1}' if body else b"\r\n\r\n")


# Job metadata

@pytest.mark.parametrize("token,job,expected", [
    (TOKEN, {"name": {"detail": "x sentinel", "n": [1, 1.5, True, None, "sentinel"], "ksentinel": {}}},
     {"name": {"detail": "x [REDACTED]", "n": [1, 1.5, True, None, "[REDACTED]"], "k[REDACTED]": {}}}),
    (TOKEN, {"name": True, "stage": 7, "failure_reason": None}, {"name": True, "stage": 7, "failure_reason": None}),
    ('q"\\é', {"name": 'a q"\\é b'}, {"name": "a [REDACTED] b"}),
    ("REDACTED", {"name": "a REDACTED b"}, {"name": "a [REDACTED] b"}),
    ("trace", {"name": "a trace"}, {"name": "a [REDACTED]"}),
    ("name", {"name": "a name"}, {"name": "a [REDACTED]"}),
    ("true", {"stage": True}, {"stage": True}),
    (TOKEN, {"name": {"zsentinel": 2, "z[REDACTED]": 1}}, {"name": {"z[REDACTED]": 2}}),
], ids=["nested", "scalars", "escaped-token", "token-REDACTED", "token-trace", "token-name", "token-true", "colliding"])
def test_metadata_strings_are_redacted_and_types_kept(poll, token, job, expected):
    body = json.loads(poll(CLEAN, token=token, **job))
    assert set(body) == {"name", "stage", "failure_reason", "web_url", "trace"}
    # Compare as JSON, because True == 1 in Python.
    assert json.dumps({k: body[k] for k in expected}, sort_keys=True) == json.dumps(expected, sort_keys=True)


def test_deeply_nested_metadata_is_redacted(poll):
    value = TOKEN
    for _ in range(2500):
        value = [{"a": value}]
    body = poll(CLEAN, name=value)
    assert TOKEN not in body and "[REDACTED]" in body


def test_ordinary_finding_bytes_are_unchanged(poll):
    assert poll(CLEAN) == ('{"failure_reason": null, "name": "unit", "stage": "test", "trace": "log clean", '
                           '"web_url": "https://gitlab.example/jobs/9"}')


# States the wire cannot reach on every Python version

@pytest.mark.parametrize("size,left", [(-1, 4), (-9000, 4), (0, 4), (5, 4), (8193, 9000), (3, 0)])
def test_chunk_guard_refuses_an_unexpected_read_without_consuming(size, left):
    stream = Wire(b"test\r\n")
    with pytest.raises(HTTPException):
        adapter._ChunkGuard(SimpleNamespace(fp=stream, chunk_left=left)).read(size)
    assert stream.reads == []


class Ended:
    """A chunked response that ends normally, so only the completion check can refuse it."""
    status, chunked, length = 200, True, None

    def __init__(self, complete=True, closed=True, left=None):
        self.headers = Message()
        self.headers["Transfer-Encoding"] = "chunked"
        self.fp, self.final, self.closed, self.chunk_left = io.BytesIO(), complete, closed, left
        self.parts = [b"log clean", b""]

    def read(self, size):
        part = self.parts.pop(0)
        if not part:
            self.fp.complete = self.final  # _read_trace has replaced fp with its guard
        return part

    def isclosed(self):
        return self.closed


def test_completed_chunked_response_is_accepted():
    response = Ended()
    assert adapter._read_trace(response, TOKEN) == "log clean" and response.parts == []


@pytest.mark.parametrize("state", [{"complete": False}, {"closed": False}, {"left": 0}],
                         ids=["no-terminator", "still-open", "chunk-left"])
def test_each_completion_condition_is_required(state):
    response = Ended(**state)
    with pytest.raises(ValueError, match="incomplete GitLab trace response"):
        adapter._read_trace(response, TOKEN)
    assert response.parts == []


@pytest.mark.parametrize("name,value", [("chunked", False), ("length", 9)])
def test_framing_must_match_what_the_parser_decided(name, value):
    response = Ended()
    setattr(response, name, value)
    with pytest.raises(ValueError, match="unsupported GitLab trace response"):
        adapter._read_trace(response, TOKEN)
    assert len(response.parts) == 2
