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


def test_delivery_commands_dispatch_and_report(mixed_config, monkeypatch, capsys):
    calls = []
    class DeliveryCoordinator:
        def __init__(self, cfg, store):
            pass

        def tick(self, project):
            calls.append(("tick", project))
            return None

        def submit(self, project, number):
            calls.append(("submit", project, number))
            return {"job_id": "demo:issue-3", "status": "blocked", "error_code": "CheckFailed", "error": "check failed"}

    monkeypatch.setattr("oh_factory.cli.Coordinator", DeliveryCoordinator)
    assert main(["tick", "-c", str(mixed_config), "--project", "demo"]) == 0
    assert main(["submit", "-c", str(mixed_config), "--project", "demo", "--issue", "3"]) == 2
    assert calls == [("tick", "demo"), ("submit", "demo", 3)]
    assert "CheckFailed" in capsys.readouterr().out


def test_serve_defaults_options_and_shutdown(mixed_config, monkeypatch, capsys):
    from oh_factory.config import load_config
    from oh_factory.state import StateStore

    cfg = load_config(mixed_config)
    StateStore(cfg.state_db).close()
    calls = []

    class Server:
        server_address = ('127.0.0.1', 8080)

        def serve_forever(self):
            calls.append('served')
            raise KeyboardInterrupt

        def server_close(self):
            calls.append('closed')

    def make(dashboard, host, port, remote, notifications):
        calls.append((host, port, remote, notifications, dashboard.stale_after))
        return Server()

    monkeypatch.setattr('oh_factory.dashboard.make_server', make)
    assert main(['serve', '-c', str(mixed_config)]) == 0
    assert calls == [('127.0.0.1', 8080, False, True, 900), 'served', 'closed']
    calls.clear()
    assert main(['serve', '-c', str(mixed_config), '--host', '0.0.0.0', '--allow-remote',
                 '--port', '9000', '--stale-after', '30', '--no-notifications']) == 0
    assert calls[0] == ('0.0.0.0', 9000, True, False, 30)
    assert 'http://127.0.0.1:8080' in capsys.readouterr().out


def test_serve_missing_db_does_not_create_it(mixed_config, capsys):
    from oh_factory.config import load_config
    from pathlib import Path

    cfg = load_config(mixed_config)
    assert main(['serve', '-c', str(mixed_config)]) == 2
    assert not Path(cfg.state_db).exists()
    assert 'state database does not exist' in capsys.readouterr().err


def test_feature_commands_show_persisted_status_and_spec_errors(mixed_config, tmp_path, capsys):
    import json
    from oh_factory.config import load_config
    from oh_factory.state import StateStore
    store = StateStore(load_config(mixed_config).state_db)
    store.save_feature("f", {"feature_id": "f", "spec": {}, "tasks": {}, "status": "blocked",
                             "error_code": "DependencyCycle"})
    store.close()
    assert main(["feature-status", "-c", str(mixed_config), "--feature-id", "f"]) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "DependencyCycle"
    assert main(["feature-status", "-c", str(mixed_config), "--feature-id", "unknown"]) == 2
    assert "unknown feature" in capsys.readouterr().err
    assert main(["feature-import", "-c", str(mixed_config), "--feature-id", "f",
                 "--spec", str(tmp_path / "missing.json")]) == 2
    assert "cannot read feature spec" in capsys.readouterr().err
