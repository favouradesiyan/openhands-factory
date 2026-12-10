"""Credential preflight for a profile. Reports the provider and how to unblock."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from collections.abc import Mapping

from openhands.sdk.agent.acp_file_credentials import (
    codex_auth_file,
    codex_auth_file_is_chatgpt,
)
from openhands.sdk.settings.acp_providers import ACP_PROVIDERS

from .config import AcpProfile, ApiProfile, Profile
from .errors import StageBlocked

CLAUDE_OAUTH_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"


def claude_keychain_login() -> bool:
    """True if macOS Keychain holds a Claude Code login (existence only; never read)."""
    if sys.platform != "darwin":
        return False
    try:
        return subprocess.run(
            ["security", "find-generic-password", "-s", CLAUDE_KEYCHAIN_SERVICE],
            capture_output=True, timeout=10,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def check_profile(
    name: str, profile: Profile, env: Mapping[str, str] | None = None
) -> None:
    """Raise StageBlocked with an actionable message if credentials are missing."""
    env = os.environ if env is None else env
    if isinstance(profile, ApiProfile):
        if profile.api_key_env and not env.get(profile.api_key_env):
            raise StageBlocked(
                f"Profile {name!r} (OpenHands API, model {profile.model}): "
                f"environment variable {profile.api_key_env} is not set. "
                f"Export it in the coordinator's environment and retry.",
                "ApiKeyMissing",
            )
        return

    display = ACP_PROVIDERS[profile.provider].display_name
    if profile.auth == "api_key":
        if profile.provider == "claude-code" and CLAUDE_OAUTH_ENV in env:
            raise StageBlocked(
                f"Profile {name!r} (Claude Code ACP): {CLAUDE_OAUTH_ENV} is set, and the SDK "
                f"then drops ANTHROPIC_API_KEY so Claude would run on the account session "
                f"instead of the API key. Unset {CLAUDE_OAUTH_ENV} for this coordinator.",
                "AuthConflict",
            )
        if profile.provider == "codex" and codex_auth_file_is_chatgpt(dict(env)):
            raise StageBlocked(
                f"Profile {name!r} (Codex ACP): auth = \"api_key\", but a ChatGPT sign-in "
                f"exists at {codex_auth_file(dict(env))} and the adapter would prefer it over "
                f"the key. Point CODEX_HOME at a directory without auth.json for this "
                f"coordinator (or run `codex logout`) so the configured key is used.",
                "AuthConflict",
            )
        var = profile.effective_api_key_env
        if not env.get(var):
            raise StageBlocked(
                f"Profile {name!r} ({display} ACP): API-key auth needs {var}, "
                f"which is not set. Export an organization-approved key and retry.",
                "ApiKeyMissing",
            )
        return

    if profile.provider == "codex":
        if not codex_auth_file_is_chatgpt(dict(env)):
            path = codex_auth_file(dict(env))
            raise StageBlocked(
                f"Profile {name!r} (Codex ACP): no ChatGPT sign-in found at {path}. "
                f"Run `codex login` on this host as the coordinator's user, then retry. "
                f"If the sign-in expired, run `codex login` again.",
                "ACPAuthRequired",
            )
    elif profile.provider == "claude-code":
        config_dir = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        if (
            not env.get(CLAUDE_OAUTH_ENV)
            and not (config_dir / ".credentials.json").is_file()
            and not claude_keychain_login()
        ):
            raise StageBlocked(
                f"Profile {name!r} (Claude Code ACP): no native sign-in found (looked for "
                f"{CLAUDE_OAUTH_ENV} and {config_dir / '.credentials.json'}). Sign in with "
                f"`claude` as the coordinator's user, or for unattended runs use "
                f"auth = \"api_key\" with an approved Anthropic API key.",
                "ACPAuthRequired",
            )
