"""Exact in-process GitHub request routes; never falls through to the network."""
import pytest
from oh_factory._vendor import github_client


class GitHubRouter:
    def __init__(self, monkeypatch):
        self.routes = {}
        self.calls = []
        monkeypatch.setattr(github_client, "github_request", self.request)

    def add(self, path, body, params=None, headers=None):
        self.routes[("GET", path, frozenset((params or {}).items()))] = (body, headers or {})
        return self

    def request(self, token, method, path, params=None, **kwargs):
        params = dict(params or {})
        self.calls.append((token, method, path, params))
        key = method, path, frozenset(params.items())
        if key not in self.routes:
            pytest.fail(f"Unexpected GitHub request: {key}")
        body, headers = self.routes[key]
        if callable(body):
            body = body()
        if isinstance(body, Exception):
            raise body
        return body, headers
