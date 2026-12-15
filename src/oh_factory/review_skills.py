"""Pinned review guidance loaded by the SDK's existing skill mechanism."""

from pathlib import Path

from openhands.sdk import AgentContext
from openhands.sdk.skills import Skill


def code_review_context():
    skill = Skill.load(Path(__file__).parent / "_vendor/skills/factory-code-review/SKILL.md", skip_mcp=True)
    return AgentContext(skills=[skill], load_user_skills=False, load_public_skills=False,
                        load_project_skills=False)
