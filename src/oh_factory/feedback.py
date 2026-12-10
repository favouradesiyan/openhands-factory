"""Authoritative SCM feedback values, shared by GitHub and GitLab delivery."""

from dataclasses import asdict, dataclass
import hashlib
import json


DIAGNOSTIC_LIMIT = 16_384


def diagnostic_text(text, token, *, truncated=False):
    """Keep bounded failure evidence, with the useful end of long job logs."""
    truncated = truncated or len(text) > DIAGNOSTIC_LIMIT
    text = text.replace(token, "[REDACTED]") if token else text
    truncated = truncated or len(text) > DIAGNOSTIC_LIMIT
    notice = "[truncated; showing diagnostic tail]\n"
    return notice + text[-(DIAGNOSTIC_LIMIT - len(notice)):] if truncated else text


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
