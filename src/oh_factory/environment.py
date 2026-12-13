"""Control the ambient environment inherited by SDK subprocesses."""

import os
from contextlib import contextmanager
from ipaddress import ip_network
from threading import RLock
from urllib.parse import urlsplit

_LOCK = RLock()

# Checks get process basics, toolchains and certificates, never ambient login agents.
CHECK_ENV_NAMES = frozenset("""
PATH HOME USER LOGNAME SHELL TMPDIR TMP TEMP LANG LANGUAGE TZ TERM
VIRTUAL_ENV CONDA_PREFIX PYENV_ROOT PYTHONPATH PYTHONUTF8 JAVA_HOME GOROOT GOPATH
CARGO_HOME RUSTUP_HOME NVM_DIR NODE_PATH
SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE NODE_EXTRA_CA_CERTS
""".split())
PROXY_NAMES = frozenset({"NO_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                         "no_proxy", "http_proxy", "https_proxy", "all_proxy"})


def check_environment(env, secret_values):
    result = {}
    for name, value in env.items():
        if value in secret_values:
            continue
        if name in PROXY_NAMES:
            try:
                bypass = name.lower() == "no_proxy"
                for entry in value.split(",") if bypass else [value]:
                    if bypass:
                        entry = entry.strip()
                        if not entry:
                            continue
                        if "@" in entry:
                            raise ValueError
                        try:
                            ip_network(entry, strict=False)
                            continue
                        except ValueError:
                            pass
                        if "://" in entry or entry.startswith("//"):
                            raise ValueError
                    proxy = urlsplit(entry if "://" in entry or entry.startswith("//") else "//" + entry)
                    if (not proxy.hostname or "@" in proxy.netloc or proxy.query or proxy.fragment
                            or proxy.path not in (("",) if bypass else ("", "/"))
                            or any(c.isspace() for c in proxy.netloc)):
                        raise ValueError
                    proxy.port  # Validate non-numeric and out-of-range ports.
            except ValueError:
                continue
        elif name not in CHECK_ENV_NAMES and not name.startswith("LC_"):
            continue
        result[name] = value
    return result


def gitlab_environment(env):
    # Apply the same checkout boundary to agents, checks, and trusted Git reads.
    result = {k: v for k, v in env.items() if not k.startswith("GIT_") and k != "SSH_ASKPASS"}
    result.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_SYSTEM=os.devnull,
                  GIT_CONFIG_GLOBAL=os.devnull)
    return result


@contextmanager
def agent_environment(env):
    # The SDK merges os.environ even when per-conversation secrets are supplied.
    with _LOCK:
        target = dict(env)
        original = dict(os.environ)
        os.environ.clear()
        os.environ.update(target)
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(original)
