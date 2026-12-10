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


def test_github_example_has_delivery_defaults():
    from pathlib import Path
    cfg = load_config(Path(__file__).parents[1] / "examples" / "github.toml")
    assert [s.role for s in cfg.projects["sandbox"].stages] == [
        "planner", "plan_reviewer", "implementer", "diff_reviewer"]
    assert cfg.projects["sandbox"].publication == "dry-run"


@pytest.mark.parametrize("variable", ["GH_TOKEN", "FACTORY_GITHUB_TOKEN", "GITLAB_TOKEN", "GL_TOKEN"])
def test_publisher_variables_cannot_be_agent_keys(tmp_path, variable):
    from pathlib import Path
    text = (Path(__file__).parents[1] / "examples" / "github.toml").read_text()
    text = text.replace('api_key_env = "REVIEWER_API_KEY"', f'api_key_env = "{variable}"')
    p = tmp_path / "factory.toml"
    p.write_text(text)
    with pytest.raises(ConfigError, match="publisher token variables"):
        load_config(p)


@pytest.mark.parametrize("line,replacement", [
    ('checks = ["python -m pytest"]', 'checks = []'),
    ('checks = ["python -m pytest"]', 'checks = [" "]'),
    ('branch_prefix = "factory/"', 'branch_prefix = "codex/"'),
    ('repo = "owner/sandbox"', 'repo = "https://github.com/owner/sandbox"'),
])
def test_invalid_delivery_config(tmp_path, line, replacement):
    from pathlib import Path
    text = (Path(__file__).parents[1] / "examples" / "github.toml").read_text()
    p = tmp_path / "factory.toml"
    p.write_text(text.replace(line, replacement))
    with pytest.raises(ConfigError):
        load_config(p)
