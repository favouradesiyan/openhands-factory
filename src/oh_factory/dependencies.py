"""Adapter to the unmodified OpenHands dependency parser (see _vendor/README.md)."""

import re
from types import SimpleNamespace

from ._vendor.github_client import GitHubRepository
from .errors import StageBlocked


def dependency_numbers(body):
    # Upstream loses repository qualifiers. Reject them instead of silently
    # binding owner/other#42 to the source repository; use manifest edges instead.
    if re.search(r"^Depends on:\s*[^\n]*(?:[\w./-]#\d+|https?://)", body, re.MULTILINE | re.IGNORECASE):
        raise StageBlocked("qualified textual dependency is ambiguous; use manifest depends_on",
                           "AmbiguousDependency")
    numbers = []
    def capture(number):
        numbers.append(int(number))
        return True
    GitHubRepository.dependencies_complete(
        SimpleNamespace(completed_dependency=capture), {"body": body},
    )
    return list(dict.fromkeys(numbers))
