import pytest

from oh_factory.auth import check_profile
from oh_factory.config import AcpProfile, ApiProfile
from oh_factory.errors import StageBlocked


def test_codex_native_login_present(fake_env):
    check_profile("codex", AcpProfile(kind="acp", provider="codex"), fake_env)


def test_codex_missing_login_is_actionable(tmp_path):
    with pytest.raises(StageBlocked) as e:
        check_profile("codex", AcpProfile(kind="acp", provider="codex"),
                      {"CODEX_HOME": str(tmp_path)})
    assert e.value.code == "ACPAuthRequired"
    assert "Codex" in str(e.value) and "codex login" in str(e.value)


def test_codex_expired_login_without_refresh_token(tmp_path):
    (tmp_path / "auth.json").write_text('{"auth_mode": "chatgpt", "tokens": {}}')
    with pytest.raises(StageBlocked, match="codex login"):
        check_profile("codex", AcpProfile(kind="acp", provider="codex"),
                      {"CODEX_HOME": str(tmp_path)})


def test_claude_api_key_required():
    prof = AcpProfile(kind="acp", provider="claude-code", auth="api_key")
    with pytest.raises(StageBlocked, match="ANTHROPIC_API_KEY"):
        check_profile("claude", prof, {})
    check_profile("claude", prof, {"ANTHROPIC_API_KEY": "x"})


def test_api_profile_key_env():
    prof = ApiProfile(kind="api", model="m", api_key_env="K")
    with pytest.raises(StageBlocked, match="K is not set"):
        check_profile("internal", prof, {})
    check_profile("internal", prof, {"K": "v"})


def test_claude_api_key_blocked_when_oauth_token_would_override_it():
    prof = AcpProfile(kind="acp", provider="claude-code", auth="api_key")
    with pytest.raises(StageBlocked) as e:
        check_profile("claude", prof, {"ANTHROPIC_API_KEY": "k", "CLAUDE_CODE_OAUTH_TOKEN": "t"})
    assert e.value.code == "AuthConflict"


def test_claude_native_login_via_credentials_file(tmp_path, monkeypatch):
    monkeypatch.setattr("oh_factory.auth.claude_keychain_login", lambda: False)
    prof = AcpProfile(kind="acp", provider="claude-code", auth="native")
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path)}
    with pytest.raises(StageBlocked, match="no native sign-in"):
        check_profile("claude", prof, env)
    (tmp_path / ".credentials.json").write_text("{}")
    check_profile("claude", prof, env)
    check_profile("claude", prof, {"CLAUDE_CODE_OAUTH_TOKEN": "t"})


def test_empty_oauth_variable_still_conflicts_with_api_key():
    prof = AcpProfile(kind="acp", provider="claude-code", auth="api_key")
    with pytest.raises(StageBlocked) as e:
        check_profile("claude", prof, {"ANTHROPIC_API_KEY": "k", "CLAUDE_CODE_OAUTH_TOKEN": ""})
    assert e.value.code == "AuthConflict"


def test_codex_api_key_blocked_when_chatgpt_login_would_win(fake_env):
    prof = AcpProfile(kind="acp", provider="codex", auth="api_key")
    with pytest.raises(StageBlocked) as e:
        check_profile("codex", prof, {**fake_env, "OPENAI_API_KEY": "k"})
    assert e.value.code == "AuthConflict" and "CODEX_HOME" in str(e.value)
    check_profile("codex", prof, {"OPENAI_API_KEY": "k", "CODEX_HOME": "/nonexistent-dir"})


def test_claude_native_login_via_keychain(tmp_path, monkeypatch):
    prof = AcpProfile(kind="acp", provider="claude-code", auth="native")
    monkeypatch.setattr("oh_factory.auth.claude_keychain_login", lambda: True)
    check_profile("claude", prof, {"CLAUDE_CONFIG_DIR": str(tmp_path)})
