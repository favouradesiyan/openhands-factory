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
    for line in re.findall(r"^Depends on:([^\r\n]*)", body, re.MULTILINE | re.IGNORECASE):
        if not re.fullmatch(r"[ \t]*#[1-9][0-9]*(?:(?:[ \t]*,[ \t]*|[ \t]+(?:and[ \t]+)?)#[1-9][0-9]*)*[ \t]*",
                            line, re.IGNORECASE):
            raise StageBlocked("malformed Depends on line; use positive same-repository references "
                               "such as Depends on: #42, #43", "AmbiguousDependency")
    numbers = []
    def capture(number):
        numbers.append(int(number))
        return True
    GitHubRepository.dependencies_complete(
        SimpleNamespace(completed_dependency=capture), {"body": body},
    )
    return list(dict.fromkeys(numbers))
