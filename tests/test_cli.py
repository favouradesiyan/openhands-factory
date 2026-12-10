from oh_factory.cli import main


def test_validate(mixed_config, capsys):
    assert main(["validate", "-c", str(mixed_config)]) == 0
    out = capsys.readouterr().out
    assert "3 profiles" in out and "demo.review -> claude model=claude-review-model" in out


def test_validate_reports_config_error(tmp_path, capsys):
    bad = tmp_path / "bad.toml"
    bad.write_text("[profiles.x]\nkind='acp'\nprovider='nope'\n[projects]\n")
    assert main(["validate", "-c", str(bad)]) == 2
    assert "unknown ACP provider" in capsys.readouterr().err


def test_doctor_flags_missing_sign_in(mixed_config, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "none"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("INTERNAL_LLM_API_KEY", raising=False)
    assert main(["doctor", "-c", str(mixed_config)]) == 1
    out = capsys.readouterr().out
    assert out.count("BLOCKED") == 3 and "codex login" in out


def test_smoke_runs_fixture_roles_and_status(mixed_config, fake_env, monkeypatch, capsys):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    for k, v in fake_env.items():
        monkeypatch.setenv(k, v)
    # Only the two ACP roles are exercised here; the API role would need a live endpoint.
    import re
    text = mixed_config.read_text()
    text = re.sub(r'\[\[projects.demo.stages\]\]\nname = "verify".*', "", text, flags=re.S)
    mixed_config.write_text(text)
    assert main(["smoke", "-c", str(mixed_config), "--project", "demo",
                 "--job-id", "s1", "--task", "hi"]) == 0
    assert main(["status", "-c", str(mixed_config), "--job-id", "s1"]) == 0
    out = capsys.readouterr().out
    assert out.count("completed") >= 2 and "profile=claude" in out


def test_doctor_rejects_unknown_project(mixed_config, capsys):
    assert main(["doctor", "-c", str(mixed_config), "--project", "nope"]) == 2
    assert "unknown project 'nope'" in capsys.readouterr().err
