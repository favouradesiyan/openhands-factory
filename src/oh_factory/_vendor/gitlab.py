"""GitLab transport extracted from OpenHands extensions; see NOTICE.md."""

import json
import urllib.request
from urllib.parse import quote, unquote, urlencode, urlsplit


def origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


class _OriginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib forwards PRIVATE-TOKEN on redirects unless we reject them first.
        if origin(req.full_url) != origin(newurl) or urlsplit(newurl).username is not None:
            raise ValueError("GitLab redirect must remain on the configured HTTPS origin")
        path = unquote(urlsplit(req.full_url).path)
        if "/projects/" in path or path.endswith("/personal_access_tokens/self"):
            raise ValueError("GitLab project and token identity requests must not follow endpoint-changing redirects")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _request(url, method="GET", body=None, headers=None, raw_limit=None):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})}, method=method,
    )
    with urllib.request.build_opener(_OriginRedirect()).open(req, timeout=30) as response:
        if raw_limit is not None:
            # Job traces are plain text; retain only a bounded tail while streaming.
            tail = b""
            while chunk := response.read(8192):
                tail = (tail + chunk)[-raw_limit:]
            return tail
        raw = response.read()
        return json.loads(raw) if raw.strip() else None


class GitLab:
    def __init__(self, base, token):
        self.base = base
        self.headers = {"PRIVATE-TOKEN": token}

    def request(self, method, path, params=None, body=None, raw_limit=None):
        suffix = "?" + urlencode(params) if params else ""
        return _request(self.base + path + suffix, method, body, self.headers, raw_limit)

    def pages(self, path, params=None):
        page = 1
        while True:
            data = self.request("GET", path, {**(params or {}), "per_page": 100, "page": page})
            if not isinstance(data, list):
                raise ValueError(f"Expected a list from {path}")
            yield from data
            if len(data) < 100:
                return
            page += 1

    @staticmethod
    def path(project, suffix):
        return f"/projects/{quote(project, safe='')}/{suffix}"
