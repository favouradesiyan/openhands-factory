"""Control the ambient environment inherited by SDK subprocesses."""

import os
from contextlib import contextmanager
from threading import RLock

_LOCK = RLock()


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
