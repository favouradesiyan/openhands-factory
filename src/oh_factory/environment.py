"""Control the ambient environment inherited by SDK subprocesses."""

import os
from contextlib import contextmanager
from threading import RLock

_LOCK = RLock()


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
