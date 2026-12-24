"""Authoritative SCM feedback values, shared by GitHub and GitLab delivery."""

from dataclasses import asdict, dataclass
import hashlib
import json
import re


DIAGNOSTIC_LIMIT = 16_384


def diagnostic_text(text, token, *, truncated=False):
    """Keep bounded failure evidence, with the useful end of long job logs."""
    truncated = truncated or len(text) > DIAGNOSTIC_LIMIT
    text = text.replace(token, "[REDACTED]") if token else text
    truncated = truncated or len(text) > DIAGNOSTIC_LIMIT
    notice = "[truncated; showing diagnostic tail]\n"
    return notice + text[-(DIAGNOSTIC_LIMIT - len(notice)):] if truncated else text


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


@dataclass(frozen=True)
class Finding:
    repo: str
    draft_number: int
    sha: str
    source: str
    id: str
    body: str
    actor: str
    actor_id: int
    bot: bool

    @property
    def key(self):
        # Content edits and CI rerun attempts are distinct; replayed observations are not.
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()

    def trusted(self, draft, bots):
        if (self.repo != draft.repo or self.draft_number != draft.number
                or self.sha != draft.sha or not self.id or not self.body.strip()
                or type(self.actor_id) is not int or self.actor_id < 1):
            return False
        if self.source == "pr-agent":
            return self.bot is True and bots.get(self.actor) == self.actor_id
        return (self.source in {"github-check", "github-workflow", "gitlab-job", "gitlab-pipeline"}
                and self.bot is True)


@dataclass(frozen=True)
class FeedbackSnapshot:
    sha: str
    findings: tuple[Finding, ...]
    ci: str  # passed | failed | pending (always scoped to sha)


def bot_matches(actor, bots, *, gitlab=False):
    name = actor.get("username" if gitlab else "login")
    return bool(name in bots and type(actor.get("id")) is int and bots[name] == actor["id"]
                and (actor.get("bot") is True if gitlab else actor.get("type") == "Bot"))
