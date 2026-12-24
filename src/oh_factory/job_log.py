"""One-shot child that downloads one GitHub job log; see docs/security.md for its trust boundary.

Protocol: publisher token on stdin; on success exit 0 with one truncation byte ("0" or "1")
followed by the redacted tail; on failure a fixed exit code and no output.
"""

import re
import resource
import sys
from functools import partial
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from ipaddress import IPv6Address
from urllib.parse import unquote_to_bytes, urljoin, urlsplit
from urllib.request import (HTTPSHandler, OpenerDirector, ProxyHandler, Request,
                            getproxies_environment)

from ._vendor.github_client import github_request, same_api_origin
from .feedback import DIAGNOSTIC_LIMIT

ENV_NAMES = ("SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
RECORD_LIMIT = DIAGNOSTIC_LIMIT + 2  # truncation byte, then one byte more than diagnostics keep
SECRET_LIMIT = 8192
MAX_REDIRECTS = 5

UNAUTHORIZED, FORBIDDEN, RATE_LIMITED, API_ERROR, DOWNLOAD_ERROR, REDIRECT, CONNECTION, INCOMPLETE = range(10, 18)
FAILURES = {
    UNAUTHORIZED: ("GitHub job log read failed (HTTP 401); check publisher token", "SCMAuthRequired"),
    FORBIDDEN: ("GitHub job log read failed (HTTP 403); check token scope", "SCMAuthRequired"),
    RATE_LIMITED: ("GitHub job log read rate limited; retry later", "SCMFailed"),
    API_ERROR: ("GitHub job log is unavailable; it may have expired or been deleted", "SCMFailed"),
    DOWNLOAD_ERROR: ("GitHub job log download link was denied or expired; retry for a new link", "SCMFailed"),
    REDIRECT: ("GitHub job log redirect refused; check for a Factory update", "SCMFailed"),
    CONNECTION: ("GitHub job log connection failed; check connectivity, HTTPS_PROXY and CA settings", "SCMFailed"),
    INCOMPLETE: ("GitHub job log response was incomplete or unsupported; retry later", "SCMFailed"),
}

RATE_LIMIT = re.compile(rb"rate[ -]?limit", re.IGNORECASE)
_API_HOST = re.compile(r"api\.github\.com(:443)?", re.IGNORECASE | re.ASCII)
_DOWNLOAD_HOST = re.compile(
    r"(results-receiver\.actions\.githubusercontent\.com|[a-z0-9-]{1,63}\.blob\.core\.windows\.net)(:443)?",
    re.IGNORECASE | re.ASCII)
# RFC 3986 reference: a nonempty authority after "//", or a relative path with no scheme.
# urljoin would silently resolve https:next and https:///next against the current host.
_REFERENCE = re.compile(
    r"(?:(?:https:)?//[^/?#]+(?=[/?#]|\Z)|(?!//)(?![^/?#]*:))"
    r"(?:[a-z0-9._~!$&'()*+,;=:@/-]|%[0-9a-f]{2})*"
    r"(?:\?(?:[a-z0-9._~!$&'()*+,;=:@/?-]|%[0-9a-f]{2})*)?"
    r"(?:#(?:[a-z0-9._~!$&'()*+,;=:@/?-]|%[0-9a-f]{2})*)?",
    re.IGNORECASE | re.ASCII)
_PROXY = re.compile(
    r"http://((?:(?:[^\s@/?#\\%\x00-\x1f\x7f\ud800-\udfff]|%[0-9a-f]{2})*@)?"
    r"(?:[a-z0-9_-]{1,63}(?:\.[a-z0-9_-]{1,63})*|\[([0-9a-f:.]+)\]))(?::([0-9]{1,5}))?/?",
    re.IGNORECASE | re.ASCII)


class Failure(Exception):
    """Carries only a fixed exit code; no response or exception text leaves the child."""

    def __init__(self, code):
        self.code = code


def rate_limited(headers):
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    return headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers


def _malformed(headers):
    """The email parser drops an envelope line, and leaves lines it stopped before as a payload."""
    return bool(headers.defects or headers.get_unixfrom() or headers.get_payload())


def _limit_unclear(headers):
    """Repeated fields may disagree; only one positive count rules out a rate limit."""
    values = {v.strip(" \t") for v in headers.get_all("X-RateLimit-Remaining", [])}
    return len(values) > 1 or not all(re.fullmatch(r"0*[1-9][0-9]*", v) for v in values)


def _chunks(response, limit=None):
    """Yield a fixed-length body; http.client reports early EOF and odd framing as success."""
    headers = response.headers
    lengths = headers.get_all("Content-Length", [])
    if (_malformed(headers) or headers.get_all("Transfer-Encoding")
            or any(v.strip(" \t").lower() != "identity" for v in headers.get_all("Content-Encoding", []))
            or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,18}", lengths[0].strip(" \t"))):
        raise Failure(INCOMPLETE)
    remaining = int(lengths[0])
    if limit is not None:
        remaining = min(remaining, limit)
    while remaining:
        chunk = response.read(min(8192, remaining))
        if not chunk:
            raise Failure(INCOMPLETE)
        remaining -= len(chunk)
        yield chunk


def redact(chunks, secrets):
    """Replace every exact secret, merging overlapping ones, even when they span chunks."""
    pattern = re.compile(b"|".join(re.escape(s) for s in sorted(secrets, key=len, reverse=True)))
    hold = max(map(len, secrets)) - 1
    carry, covered = b"", 0  # covered: leading carry bytes that an emitted marker already replaced

    def process(data, limit, done):
        # A match may start only where the longest secret would be fully visible.
        parts, position = [], 0
        while (match := pattern.search(data, position)) and match.start() < limit:
            if match.start() >= done:
                parts += data[done:match.start()], b"[REDACTED]"
            done = max(done, match.end())
            position = match.start() + 1  # another secret may start inside this one
        return b"".join(parts) + data[done:limit], data[limit:], max(0, done - limit)

    for chunk in chunks:
        data = carry + chunk
        output, carry, covered = process(data, max(0, len(data) - hold), covered)
        yield output
    yield process(carry, len(carry), covered)[0]


def _receive(on_api, secrets, response):
    """Return (location, None) or (None, record). The caller closes the response before following."""
    status = response.status
    if 300 <= status < 400:
        locations = response.headers.get_all("Location", [])
        location = locations[0].strip(" \t") if len(locations) == 1 else ""
        # Malformed headers may have hidden another Location.
        if (_malformed(response.headers) or status not in (301, 302, 303, 307, 308)
                or not re.fullmatch(r"[!-~]{1,%d}" % SECRET_LIMIT, location)):
            raise Failure(REDIRECT)
        return location, None
    if status >= 400:
        if not on_api:
            raise Failure(DOWNLOAD_ERROR)
        if status == 401:
            raise Failure(UNAUTHORIZED)
        if status == 429 or status == 403 and (
                rate_limited(response.headers) or _limit_unclear(response.headers)):
            raise Failure(RATE_LIMITED)
        if status == 403:
            limited = RATE_LIMIT.search(b"".join(_chunks(response, 4096)))
            raise Failure(RATE_LIMITED if limited else FORBIDDEN)
        raise Failure(API_ERROR)
    if status != 200:
        raise Failure(INCOMPLETE)
    tail = b""
    for output in redact(_chunks(response), secrets):
        tail = (tail + output)[-(DIAGNOSTIC_LIMIT + 1):]
    # Redaction can shrink a long log below the limit, so report the verified original size.
    return None, (b"1" if int(response.headers["Content-Length"]) > DIAGNOSTIC_LIMIT else b"0") + tail


def _target(url, location, on_api):
    """Return (next URL, whether it is the API); refuse anything outside the documented hosts."""
    if not _REFERENCE.fullmatch(location):
        raise Failure(REDIRECT)
    try:
        target = urljoin(url, location)
        parts = urlsplit(target)
        if len(target) <= SECRET_LIMIT:
            if on_api and same_api_origin(target) and _API_HOST.fullmatch(parts.netloc):
                return target, True
            if parts.scheme == "https" and _DOWNLOAD_HOST.fullmatch(parts.netloc):
                return target, False
    except ValueError:
        pass
    raise Failure(REDIRECT)


def _signed_forms(location, url):
    """Known spellings of a signed URL. Short bare signatures are skipped so ordinary log text survives."""
    query = urlsplit(url).query
    forms = {location.encode(), url.encode(), url.partition("#")[0].encode(), query.encode()}
    for field in query.split("&"):
        name, _, value = field.partition("=")
        if unquote_to_bytes(name).lower() == b"sig":
            forms |= {sig for sig in (value.encode(), unquote_to_bytes(value)) if len(sig) >= 16}
    return forms - {b""}


def _proxies():
    """Environment settings only; urllib gives lowercase names precedence over uppercase."""
    proxies = getproxies_environment()
    if "https" in proxies:
        match = _PROXY.fullmatch(proxies["https"])
        port = int(match[3] or 80) if match else 0
        if not 1 <= port <= 65535:
            raise Failure(CONNECTION)
        try:
            unquote_to_bytes(match[1]).decode()  # urllib would replace invalid UTF-8 in credentials
            if match[2]:
                IPv6Address(match[2])
        except ValueError:
            raise Failure(CONNECTION) from None
        proxies["https"] = f"http://{match[1]}:{port}"  # urllib would default to 443 here
    return proxies


class _HeaderLines:
    """Response stream for http.client's header reads: every line must end in CRLF and hold no other CR or LF,
    and every status must be exactly three ASCII digits, which int() alone does not require."""

    def __init__(self, fp):
        self._fp, self._last, self.close = fp, b"", fp.close

    def readline(self, limit):
        line = self._fp.readline(limit)
        # A status line comes first, and again after the blank line that ends a skipped 100 reply.
        # http.client also splits it on bytes such as \xa0, so only spaces and tabs may precede the status.
        status = rb"[ \t]*[!-~]+[ \t]+[0-9]{3}(?:[ \t][^\r\n]*)?\r\n"
        expected = status if self._last in (b"", b"\r\n") else rb"[^\r\n]*\r\n"
        # http.client itself reports a connection that closed before sending anything.
        if (line or self._last) and not re.fullmatch(expected, line):
            raise HTTPException("malformed status or header line")
        self._last = line
        return line


class _Response(HTTPResponse):
    def begin(self):
        fp = self.fp
        self.fp = _HeaderLines(fp)
        try:
            super().begin()
        finally:
            if self.fp is not None:  # http.client clears it after closing the stream
                self.fp = fp


class _Connection(HTTPSConnection):
    response_class = _Response


class _Handler(HTTPSHandler):
    # The inherited https_open still supplies the default verifying TLS context.
    def do_open(self, http_class, req, **kwargs):
        return super().do_open(_Connection, req, **kwargs)


def _opener(proxies):
    # With no error or redirect handler, every status returns here with its body unread.
    # ProxyHandler applies NO_PROXY to the host each request really uses. It reads macOS
    # settings only when the environment names no proxy, and then this mapping is empty.
    opener = OpenerDirector()
    opener.add_handler(ProxyHandler({k: v for k, v in proxies.items() if k == "https"}))
    opener.add_handler(_Handler())
    return opener


def download(token, path):
    opener = _opener(_proxies())
    secrets = {token.encode()}
    url, on_api = "https://api.github.com" + path, True
    for _ in range(MAX_REDIRECTS + 1):
        read = partial(_receive, on_api, secrets)
        if on_api:
            parts = urlsplit(url)
            location, record = github_request(
                token, "GET", parts.path + ("?" + parts.query if parts.query else ""), opener=opener, read=read)
        else:
            with opener.open(Request(url), timeout=90) as response:
                location, record = read(response)
        if record is not None:
            return record
        url, on_api = _target(url, location, on_api)
        if not on_api:
            secrets |= _signed_forms(location, url)
    raise Failure(REDIRECT)


def main(path):
    resource.setrlimit(resource.RLIMIT_FSIZE, (RECORD_LIMIT, RECORD_LIMIT))
    token = sys.stdin.buffer.read(SECRET_LIMIT + 1)
    if not 0 < len(token) <= SECRET_LIMIT:
        sys.exit(1)
    try:
        record = download(token.decode(), path)
    except Failure as failure:
        sys.exit(failure.code)
    except OSError:
        sys.exit(CONNECTION)
    except HTTPException:
        sys.exit(INCOMPLETE)
    sys.stdout.buffer.write(record)
    sys.stdout.buffer.flush()
