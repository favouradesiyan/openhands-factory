"""Black-box acceptance for the script specified in docs/automation-plan.md."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from threading import Thread

import pytest

from oh_factory.state import StateStore


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/oh-factory"
SCRIPT = PLUGIN / "scripts/run.py"
MANIFEST = PLUGIN / ".plugin/plugin.json"
RECIPES = ROOT / "examples/automation"
RUN_ID = "e84c9fde-e709-47b3-a803-dccd05570e7a"
EVENT = {"action": "labeled", "repository": {"full_name": "owner/sandbox"},
         "issue": {"number": 3, "labels": [{"name": "factory:ready"}]}}
ENVELOPE = {"trigger": "event", "trigger_payload": {"type": "event", "source": "github",
                                                   "on": "issues.labeled"},
            "automation_id": "automation-fixture", "automation_name": "fixture", "event": EVENT}
POLL = {"trigger": "cron", "trigger_payload": {"type": "cron", "schedule": "0 * * * *", "timezone": "UTC"},
        "automation_id": "automation-fixture", "automation_name": "fixture"}
IDLE = "No eligible unclaimed issue"


def _install(tmp_path, *, publication="dry-run", scm="github"):
    db = tmp_path / "state.db"
    checkout = tmp_path / "work"
    checkout.mkdir()
    config = tmp_path / "github.toml"
    config.write_text((ROOT / "examples/github.toml").read_text()
                      .replace('".oh-factory/state.db"', json.dumps(str(db)))
                      .replace('".oh-factory/work"', json.dumps(str(checkout)))
                      .replace('scm = "github"', f'scm = "{scm}"' if scm else "")
                      .replace('publication = "dry-run"', f'publication = "{publication}"'))
    config.chmod(0o600)
    # Echo the current CLI's no-claim result and record the argv it received.
    argv_file = tmp_path / "argv.json"
    cli = tmp_path / "oh-factory"
    _stub_cli(cli, argv_file)
    install = tmp_path / "config.json"
    install.write_text(json.dumps({
        "mode": "github-issue", "cli_path": str(cli), "config_path": str(config),
        "project": "sandbox", "state_db": str(db), "workspace": str(checkout),
        "repo": "owner/sandbox", "ready_label": "factory:ready"}))
    return config, install, argv_file


def _stub_cli(cli, argv_file, output=IDLE, exit_code=0):
    cli.write_text(
        f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
        f"Path({str(argv_file)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        f"Path('env.json').write_text(json.dumps(dict(os.environ)))\n"
        f"print({output!r})\nprint('child stderr fixture', file=sys.stderr)\n"
        f"sys.exit({exit_code})\n")
    cli.chmod(0o700)


def _update(install, **fields):
    install.write_text(json.dumps({**json.loads(install.read_text()), **fields}))


@contextmanager
def _refused_callback():
    # Binding without listening reserves a loopback port that refuses connections.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{reserved.getsockname()[1]}/callback"


def _run(tmp_path, install, *, envelope=ENVELOPE, callback_url="", extra_env=None, script=SCRIPT):
    return subprocess.run(
        [sys.executable, str(script)], cwd=tmp_path, timeout=30, capture_output=True, text=True,
        env={"PATH": os.defpath, "HOME": str(tmp_path), "AUTOMATION_CONFIG_PATH": str(install),
             "AUTOMATION_EVENT_PAYLOAD": json.dumps(envelope), "AUTOMATION_RUN_ID": RUN_ID,
             "AUTOMATION_CALLBACK_URL": callback_url, "AUTOMATION_CALLBACK_API_KEY": "callback-fixture",
             **(extra_env or {})},
    )


@contextmanager
def _receiver(status=200, headers=None, stall=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.command, self.path, self.headers["Authorization"], json.loads(body)))
            if stall is not None:
                stall.wait(timeout=30)
                return
            self.send_response(status)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()

        def do_GET(self):
            requests.append((self.command, self.path, self.headers["Authorization"], None))
            self.send_error(405)

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}/callback", requests
        finally:
            httpd.shutdown()
            thread.join()


def test_busy_submit_with_unavailable_callback_exits_nonzero(tmp_path):
    config, install, argv_file = _install(tmp_path)
    with _refused_callback() as url:
        result = _run(tmp_path, install, callback_url=url)
    assert json.loads(argv_file.read_text()) == ["submit", "-c", str(config),
                                                "--project", "sandbox", "--issue", "3"]
    assert result.returncode == 1


@pytest.mark.parametrize("mode,envelope", [("poll", POLL), ("github-issue", ENVELOPE)])
def test_enabled_publication_is_gated_before_dispatch(tmp_path, mode, envelope):
    config, install, argv_file = _install(tmp_path, publication="enabled")
    _update(install, mode=mode)
    config.write_text(config.read_text().replace('publication = "enabled"',
                                                 'publication = "enabled"\ndesktop_vm = true'))
    with _receiver() as (url, requests):
        result = _run(tmp_path, install, envelope=envelope, callback_url=url,
                      extra_env={"DESKTOP_VM": "true", "AUTOMATION_PUBLICATION": "dry-run"})
    assert not argv_file.exists()
    assert result.returncode == 3
    expected = ('unattended write-enabled execution is gated until issue #26 runtime teardown evidence '
                'and the pinned pilot are accepted; set publication = "dry-run" or use the trusted manual CLI')
    assert expected in result.stdout
    assert requests == [("POST", "/callback", "Bearer callback-fixture",
                         {"status": "FAILED", "run_id": RUN_ID, "error": expected})]


@pytest.mark.parametrize("mode,envelope", [("poll", POLL), ("github-issue", ENVELOPE)])
@pytest.mark.parametrize("scm", ["gitlab", None])
def test_non_github_project_with_matching_repo_and_label_is_rejected(tmp_path, mode, envelope, scm):
    _, install, argv_file = _install(tmp_path, scm=scm)
    _update(install, mode=mode)
    result = _run(tmp_path, install, envelope=envelope)
    assert not argv_file.exists()
    assert result.returncode == 2


@pytest.mark.parametrize(("mode", "envelope", "output", "cli_exit", "expected"), [
    ("poll", POLL, IDLE, 0, 0),
    ("poll", POLL, "SDK banner\nsandbox:issue-3 dry-run\nwarning footer", 0, 0),
    ("github-issue", ENVELOPE, "sandbox:issue-3 dry-run", 0, 0),
    ("github-issue", ENVELOPE, IDLE, 0, 1),
    ("github-issue", ENVELOPE, "sandbox:issue-3 waiting", 0, 1),
    ("github-issue", ENVELOPE, "sandbox:issue-3 blocked", 2, 1),
    ("github-issue", ENVELOPE, "sandbox:issue-3 published", 0, 1),
    ("github-issue", ENVELOPE, "sandbox:issue-4 dry-run", 0, 1),
    ("github-issue", ENVELOPE, "other:issue-3 dry-run", 0, 1),
    ("github-issue", ENVELOPE, "sandbox:issue-3 dry-run\nsandbox:issue-3 dry-run", 0, 1),
    ("github-issue", ENVELOPE, f"{IDLE}\nsandbox:issue-3 dry-run", 0, 1),
    ("github-issue", ENVELOPE, "sandbox:issue-3 dry-run", 9, 1),
    ("github-issue", ENVELOPE, "untrusted crash message", 9, 1),
])
@pytest.mark.parametrize("http_status", [200, 500, None])
def test_terminal_decision_matches_exit_and_callback(tmp_path, mode, envelope, output, cli_exit,
                                                     expected, http_status):
    config, install, argv_file = _install(tmp_path)
    # The trusted path can contain shell metacharacters and must still be one argv element.
    renamed = config.with_name("config $(touch injected).toml")
    config.rename(renamed)
    _update(install, mode=mode, config_path=str(renamed))
    _stub_cli(tmp_path / "oh-factory", argv_file, output, cli_exit)
    if http_status is None:
        with _refused_callback() as url:
            result = _run(tmp_path, install, envelope=envelope, callback_url=url)
    else:
        with _receiver(http_status) as (url, requests):
            result = _run(tmp_path, install, envelope=envelope, callback_url=url)
        [(method, path, auth, body)] = requests
        assert (method, path, auth) == ("POST", "/callback", "Bearer callback-fixture")
        assert body["run_id"] == RUN_ID
        assert body["status"] == ("FAILED" if expected else "COMPLETED")
        assert ("error" in body) == bool(expected)
    assert result.returncode == expected
    assert not (tmp_path / "injected").exists()
    leading = ["-c", str(renamed), "--project", "sandbox"]
    assert json.loads(argv_file.read_text()) == (
        ["tick", *leading] if mode == "poll" else ["submit", *leading, "--issue", "3"])
    assert len(result.stdout.splitlines()) == 1
    assert not result.stderr
    assert "untrusted crash message" not in result.stdout


def test_callback_never_follows_redirect(tmp_path):
    _, install, _ = _install(tmp_path)
    with _receiver() as (target, redirected):
        with _receiver(303, {"Location": target}) as (url, requests):
            result = _run(tmp_path, install, callback_url=url)
    assert result.returncode == 1
    assert len(requests) == 1
    assert not redirected


def test_busy_failure_survives_callback_timeout(tmp_path):
    from threading import Event

    release = Event()
    _, install, _ = _install(tmp_path)
    with _receiver(stall=release) as (url, requests):
        try:
            result = _run(tmp_path, install, callback_url=url)
        finally:
            release.set()
    assert result.returncode == 1
    assert len(requests) == 1
    assert requests[0][-1]["status"] == "FAILED"


@pytest.mark.parametrize("field,value", [
    ("cli_path", "relative"), ("cli_path", "/missing-cli"), ("cli_path", "/invalid\0cli"),
    ("config_path", "relative"), ("config_path", "/missing-config"),
    ("state_db", ":memory:"), ("state_db", "/different.db"),
    ("workspace", "relative"), ("workspace", "/different-workspace"),
    ("ready_label", "other"), ("repo", "another/sandbox"), ("project", "other"),
    ("mode", "shell"), ("pass_env", ["AUTOMATION_EVENT_PAYLOAD"]),
    ("pass_env", ["not-a-variable"]), ("pass_env", [0]), ("desktop_vm", True),
])
def test_invalid_install_settings_never_dispatch(tmp_path, field, value):
    _, install, argv_file = _install(tmp_path)
    _update(install, **{field: value})
    result = _run(tmp_path, install)
    assert result.returncode == 2, result.stdout
    assert not argv_file.exists()


@pytest.mark.parametrize("target,mode", [("config", 0o620), ("cli", 0o707), ("cli", 0o600)])
def test_writable_or_nonexecutable_files_never_dispatch(tmp_path, target, mode):
    config, install, argv_file = _install(tmp_path)
    (config if target == "config" else tmp_path / "oh-factory").chmod(mode)
    assert _run(tmp_path, install).returncode == 2
    assert not argv_file.exists()


@pytest.mark.parametrize("publication", ["unexpected", True, None])
def test_only_dry_run_and_its_default_dispatch(tmp_path, publication):
    config, install, argv_file = _install(tmp_path)
    line = f"publication = {json.dumps(publication)}" if publication is not None else ""
    config.write_text(config.read_text().replace('publication = "dry-run"', line))
    _update(install, mode="poll")
    assert _run(tmp_path, install, envelope=POLL).returncode == (0 if publication is None else 2)
    assert argv_file.exists() == (publication is None)


@pytest.mark.parametrize("db_error", ["relative", "memory", "missing parent", "directory"])
def test_invalid_factory_database_never_dispatches(tmp_path, db_error):
    config, install, argv_file = _install(tmp_path)
    db = tmp_path / "state.db"
    replacement = {"relative": "state.db", "memory": ":memory:",
                   "missing parent": str(tmp_path / "missing/state.db"),
                   "directory": str(tmp_path / "work")}[db_error]
    config.write_text(config.read_text().replace(str(db), replacement))
    _update(install, state_db=replacement)
    assert _run(tmp_path, install).returncode == 2
    assert not argv_file.exists()


@pytest.mark.parametrize("event", [
    None, [], {**EVENT, "action": "opened"}, {**EVENT, "repository": {"full_name": "Owner/sandbox"}},
    {**EVENT, "issue": {"number": 3, "labels": [{"name": "other"}]},
     "label": {"name": "factory:ready"}},
    {**EVENT, "issue": {"number": 3, "labels": {"name": "factory:ready"}}},
    *[{**EVENT, "issue": {**EVENT["issue"], "number": n}} for n in (True, 0, -1, "3", 3.0)],
])
def test_invalid_event_never_dispatches(tmp_path, event):
    _, install, argv_file = _install(tmp_path)
    result = _run(tmp_path, install, envelope={**ENVELOPE, "event": event})
    assert result.returncode == 2
    assert not argv_file.exists()


@pytest.mark.parametrize("mode,envelope", [
    ("github-issue", POLL), ("github-issue", {"trigger": "event"}), ("github-issue", EVENT),
    ("github-issue", {**ENVELOPE, "trigger_payload": {"type": "event", "source": "gitlab"}}),
    ("poll", ENVELOPE), ("poll", {**POLL, "event": None}), ("poll", []),
])
def test_envelope_must_match_the_mode(tmp_path, mode, envelope):
    _, install, argv_file = _install(tmp_path)
    _update(install, mode=mode)
    assert _run(tmp_path, install, envelope=envelope).returncode == 2
    assert not argv_file.exists()


def test_child_environment_strips_control_names_and_aliases(tmp_path):
    _, install, argv_file = _install(tmp_path)
    env = {
        "FACTORY_GITHUB_TOKEN": "publisher-fixture", "PROVIDER_KEY": "provider-fixture",
        "UNLISTED_KEY": "unlisted-fixture", "AUTOMATION_EXTRA": "automation-extra-fixture",
        "SESSION_API_KEY": "session-fixture", "OH_SESSION_API_KEYS_0": "server-fixture",
        "AGENT_SERVER_URL": "http://agent.invalid", "OPENHANDS_API_KEY": "control-fixture",
        "OPENHANDS_CLOUD_API_KEY": "cloud-control-fixture", "CLOUD_ALIAS": "cloud-control-fixture",
        "CODEX_PATH": "/trusted/codex", "CALLBACK_ALIAS": "callback-fixture",
        "CONTROL_ALIAS": "control-fixture", "EVENT_ALIAS": json.dumps(ENVELOPE),
    }
    _update(install, pass_env=["PROVIDER_KEY", "CALLBACK_ALIAS", "CONTROL_ALIAS", "CLOUD_ALIAS", "EVENT_ALIAS"])
    _stub_cli(tmp_path / "oh-factory", argv_file, "sandbox:issue-3 dry-run\n" + "\n".join(env.values()))
    result = _run(tmp_path, install, extra_env=env)
    assert result.returncode == 0
    child = json.loads((tmp_path / "env.json").read_text())
    passed = {"FACTORY_GITHUB_TOKEN", "PROVIDER_KEY", "CODEX_PATH"}
    assert {name: child[name] for name in passed} == {name: env[name] for name in passed}
    assert child.keys().isdisjoint(env.keys() - passed)
    for value in env.values():
        assert value not in result.stdout + result.stderr + argv_file.read_text()


def test_manifest_and_recipe_contract():
    from jsonschema import Draft202012Validator

    automation = json.loads(MANIFEST.read_text())["automation"]
    assert automation["schema_version"] == "openhands.automation.plugin.v1"
    assert automation["entrypoint"] == {"runner": "script", "command": "python3 scripts/run.py"}
    assert "runtime" not in automation
    schema = automation["config_schema"]
    assert schema["additionalProperties"] is False
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    for mode in ("poll", "github-issue"):
        recipe = json.loads((RECIPES / f"{mode}.json.in").read_text())
        assert recipe["plugin"] == {
            "source": "https://github.com/favouradesiyan/openhands-factory.git",
            "ref": "REPLACE_WITH_REVIEWED_40_HEX_SHA", "repo_path": "plugins/oh-factory",
        }
        assert recipe["timeout"] == 1800
        assert recipe["config"]["mode"] == mode
        validator.validate(recipe["config"])
        assert not validator.is_valid({**recipe["config"], "desktop_vm": True})
        trigger = recipe["trigger"]
        if mode == "poll":
            assert trigger == {"type": "cron", "schedule": "0 * * * *", "timezone": "UTC"}
        else:
            assert trigger == {"type": "event", "source": "github", "on": "issues.labeled",
                               "filter": "repository.full_name == 'owner/sandbox' && "
                                         "contains(issue.labels[].name || `[]`, 'factory:ready')"}


def test_sdk_fetch_uses_git_pin_with_cold_and_warm_cache(tmp_path, monkeypatch):
    from openhands.sdk.extensions.fetch import ExtensionFetchError, fetch_with_resolution

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "source"
    shutil.copytree(PLUGIN, repo / "plugins/oh-factory")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-b", "fixture")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("add", ".")
    git("commit", "-m", "test: seed pinned plugin fixture")
    pin = git("rev-parse", "HEAD")
    script = repo / "plugins/oh-factory/scripts/run.py"
    script.write_text("branch advanced\n")
    git("add", ".")
    git("commit", "-m", "test: advance the plugin fixture branch")
    script.write_text("dirty working tree\n")
    for mode in ("poll", "github-issue"):
        source = json.loads((RECIPES / f"{mode}.json.in").read_text())["plugin"]
        source.update(source=repo.as_uri(), ref=pin)
        cache = tmp_path / mode
        for _ in range(2):
            fetched, resolved = fetch_with_resolution(**source, cache_dir=cache)
            assert resolved == pin
            assert (fetched / "scripts/run.py").read_bytes() == SCRIPT.read_bytes()
            assert (fetched / ".plugin/plugin.json").read_bytes() == MANIFEST.read_bytes()
            with pytest.raises(ExtensionFetchError):
                fetch_with_resolution(**{**source, "ref": "0" * 40}, cache_dir=cache)
    _, resolved = fetch_with_resolution(source=str(repo), repo_path="plugins/oh-factory", ref=pin,
                                        cache_dir=tmp_path / "bare")
    assert resolved is None
    outside = tmp_path / "outside"
    outside.mkdir()
    _, install, _ = _install(outside)
    assert _run(outside, install, script=fetched / "scripts/run.py").returncode == 1


def test_wrapper_reclaims_expired_lease_and_replays_against_cli_database(tmp_path):
    config, install, _ = _install(tmp_path)
    roles = ("planner", "plan_reviewer", "implementer", "diff_reviewer")
    state, _, projects = config.read_text().partition("[projects.sandbox]")
    profiles = "".join(f'[profiles.{role}]\nkind = "api"\nmodel = "fixture-{role}"\n\n'
                       for role in roles)
    project = projects.replace("owner/sandbox", "owner/repo").replace(
        '"python -m pytest"', json.dumps('test "$(cat answer.txt)" = 42'))
    project = project.split("[projects.sandbox.roles]")[0]
    assignments = "".join(f'{role} = "{role}"\n' for role in roles)
    config.write_text(state.split("[profiles.")[0] + profiles + "[projects.sandbox]" +
                      project + "[projects.sandbox.roles]\n" + assignments)
    _update(install, repo="owner/repo")
    cli_path = tmp_path / "oh-factory"
    record = tmp_path / "scm.json"
    shim = ROOT / "tests/fixtures/automation_cli_shim.py"
    cli_path.write_text(
        f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(shim.parent)!r})\n"
        f"from automation_cli_shim import main\nsys.exit(main({str(record)!r}, sys.argv[1:]))\n")
    job_id = "sandbox:issue-3"
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "OPENHANDS_SUPPRESS_BANNER": "1"}
    envelope = {**ENVELOPE, "event": {**EVENT, "repository": {"full_name": "owner/repo"}}}
    store = StateStore(tmp_path / "state.db")

    def manual(args):
        return subprocess.run([str(cli_path), *args, "-c", str(config)], cwd=tmp_path,
                              env=env, capture_output=True, text=True, timeout=30, check=True)

    def deliver():
        with _receiver() as (url, requests):
            result = _run(tmp_path, install, envelope=envelope, callback_url=url)
        return result, requests[0][-1]

    try:
        assert store.claim(job_id, "other", 120)
        busy, outcome = deliver()
        assert busy.returncode == 1 and outcome["status"] == "FAILED"
        assert store.delivery(job_id) is None
        # Simulate the lease expiring after a worker died without releasing it.
        store.db.execute("UPDATE leases SET expires = 0 WHERE job_id = ?", (job_id,))
        store.db.commit()
        first, outcome = deliver()
        assert first.returncode == 0 and outcome["status"] == "COMPLETED", first.stdout
        attempts = [row.attempts for row in store.stages(job_id)]
        assert attempts == [1, 1, 1, 1]
        second, outcome = deliver()
        assert second.returncode == 0 and outcome["status"] == "COMPLETED", second.stdout
        assert [row.attempts for row in store.stages(job_id)] == attempts
        assert store.delivery(job_id)["status"] == "dry-run"
        assert not record.exists()
        assert "delivery dry-run" in manual(["status", "--job-id", job_id]).stdout

        config.write_text(config.read_text().replace('publication = "dry-run"', 'publication = "enabled"'))
        assert deliver()[0].returncode == 3
        args = ["submit", "--project", "sandbox", "--issue", "3"]
        assert f"{job_id} published" in manual(args).stdout
        published = json.loads(record.read_text())
        assert published["draft"]["number"] == 7
        assert published["draft"]["sha"] == store.delivery(job_id)["reviewed_sha"]
        assert published["pushes"] == published["creates"] == 1
        assert f"{job_id} published" in manual(args).stdout
        assert json.loads(record.read_text()) == published
        assert "delivery published" in manual(["status", "--job-id", job_id]).stdout
    finally:
        store.close()
