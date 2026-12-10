import pytest

from oh_factory.config import AcpProfile, ApiProfile, load_config
from oh_factory.errors import ConfigError


def test_mixed_config_validates(mixed_config):
    cfg = load_config(mixed_config)
    assert isinstance(cfg.profiles["codex"], AcpProfile)
    assert isinstance(cfg.profiles["internal"], ApiProfile)
    roles = cfg.projects["demo"].roles
    assert roles["implement"].profile == "codex"
    assert roles["review"].model == "claude-review-model"


def test_default_command_comes_from_sdk_preset(tmp_path):
    from openhands.sdk.settings.acp_providers import ACP_PROVIDERS

    p = tmp_path / "c.toml"
    p.write_text(
        '[profiles.c]\nkind="acp"\nprovider="codex"\n'
        '[projects.x]\n[projects.x.roles]\nimplement="c"\nreview="c"\n'
    )
    prof = load_config(p).profiles["c"]
    assert prof.argv == list(ACP_PROVIDERS["codex"].default_command)


@pytest.mark.parametrize(
    "snippet, message",
    [
        ('kind="acp"\nprovider="nope"', "unknown ACP provider"),
        ('kind="acp"\nprovider="codex"\ncommand=[]', "non-empty argv"),
        ('kind="acp"\nprovider="codex"\ncommand="npx codex"', "valid list"),
        ('kind="acp"\nprovider="kimi-code"\nauth="api_key"', "has no API key variable"),
        ('kind="api"\nmodel="m"\napi_key="sk-inline-secret"', "api_key"),
    ],
)
def test_bad_profiles_rejected(tmp_path, snippet, message):
    p = tmp_path / "c.toml"
    p.write_text(
        f"[profiles.c]\n{snippet}\n"
        '[projects.x]\n[projects.x.roles]\nimplement="c"\nreview="c"\n'
    )
    with pytest.raises(ConfigError, match=message):
        load_config(p)


def test_unknown_profile_and_unassigned_role(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[profiles.c]\nkind="api"\nmodel="m"\n'
        '[projects.x]\n[projects.x.roles]\nimplement="ghost"\nreview="c"\n'
    )
    with pytest.raises(ConfigError, match="unknown profile 'ghost'"):
        load_config(p)
    p.write_text(
        '[profiles.c]\nkind="api"\nmodel="m"\n'
        '[projects.x]\n[projects.x.roles]\nimplement="c"\n'
    )
    with pytest.raises(ConfigError, match="role 'review' with no assignment"):
        load_config(p)


def test_projects_assign_roles_independently(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[profiles.a]\nkind="api"\nmodel="m"\n[profiles.b]\nkind="api"\nmodel="n"\n'
        '[projects.one.roles]\nimplement="a"\nreview="b"\n'
        '[projects.two.roles]\nimplement="b"\nreview="a"\n'
    )
    cfg = load_config(p)
    assert cfg.projects["one"].roles["implement"].profile == "a"
    assert cfg.projects["two"].roles["implement"].profile == "b"


def test_missing_file():
    with pytest.raises(ConfigError, match="not found"):
        load_config("/nonexistent/factory.toml")
