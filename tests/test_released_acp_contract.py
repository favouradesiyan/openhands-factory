"""Opt-in, credential-free real adapter contract; see docs/provider-failure-contract-plan.md."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
from types import SimpleNamespace

import pytest
from acp.exceptions import RequestError

from test_delivery import delivery, submit
from oh_factory.config import AcpProfile
from oh_factory.coordinator import Coordinator
from oh_factory.executors import AcpExecutor
from oh_factory.state import StateStore

REVISION = "d2dce1d8d893bb89d0a12002a5958f0ad75eadc5"
SOURCE = os.getenv("OH_FACTORY_ACP_CONTRACT_SOURCE")
pytestmark = pytest.mark.skipif(SOURCE is None, reason="prepared ACP checkout not requested")


class ContractDeadline(BaseException):
    """Escape SDK/provider retry handlers while still unwinding their cleanup."""


def structured_error(error):
    pending, seen = [error], set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, RequestError):
            return current
        pending.extend(getattr(current, attr, None)
                       for attr in ("__cause__", "__context__", "original_exception"))
    pytest.fail("SDK did not preserve a structured ACP error")


@pytest.fixture
def released_adapter(tmp_path, monkeypatch):
    source = Path(SOURCE).resolve()
    node = shutil.which("node")
    assert node, "Node.js is required for the requested adapter contract"
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip() == REVISION
    assert not subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=source)
    assert json.loads((source / "package.json").read_text())["version"] == "2.16.2"
    assert json.loads((source / "node_modules/@openai/codex/package.json").read_text())["version"] == "0.179.0"
    for name in ("home", "tmp", "agent-home", "persist"):
        (tmp_path / name).mkdir()
    # Same plugin guard used by upstream's writeCodexHomeConfig fixture.
    (tmp_path / "agent-home/config.toml").write_text('features.plugins = false\nweb_search = "disabled"\n')
    env = {
        "HOME": str(tmp_path / "home"), "TMPDIR": str(tmp_path / "tmp"),
        "CODEX_HOME": str(tmp_path / "agent-home"),
        "PATH": os.pathsep.join([str(Path(node).parent), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]),
        "INITIAL_AGENT_MODE": "read-only", "LITELLM_LOCAL_MODEL_COST_MAP": "true",
        "LITELLM_MODE": "PRODUCTION", "PYTHON_DOTENV_DISABLED": "1",
        "OPENHANDS_SUPPRESS_BANNER": "1",
    }
    # Coordinator merges ambient variables, so sanitize before constructing it too.
    for key in list(os.environ):
        monkeypatch.delenv(key)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    loader = str(source / "node_modules/tsx/dist/loader.mjs")
    assert hasattr(signal, "setitimer"), "this process integration requires POSIX timers"
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    def deadline(*_):
        raise ContractDeadline("released adapter contract exceeded 120 seconds")
    previous = signal.signal(signal.SIGALRM, deadline)
    signal.setitimer(signal.ITIMER_REAL, 120)
    try:
        yield source, node, loader, env
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize("scenario", ["transient", "unknown", "quoted", "rejected"])
def test_released_adapter_preserves_review_failure_boundary(
    delivery, released_adapter, tmp_path, monkeypatch, scenario,
):
    source, node, loader, env = released_adapter
    ready, evidence = tmp_path / "ready.json", tmp_path / "requests.json"
    launcher = Path(__file__).parent / "fixtures/released_acp_provider.mjs"
    log = (tmp_path / "provider.log").open("w")
    mock = subprocess.Popen([node, "--import", loader, str(launcher), str(source), scenario,
                             str(ready), str(evidence)], env=env, stdout=log, stderr=log)
    try:
        deadline = time.monotonic() + 15
        while not ready.exists() and mock.poll() is None and time.monotonic() < deadline:
            time.sleep(.05)
        assert ready.exists(), (tmp_path / "provider.log").read_text()
        url = json.loads(ready.read_text())["baseUrl"]
        assert url.startswith("http://127.0.0.1:")
        env["CODEX_CONFIG"] = json.dumps({
            "model_provider": "fixture", "model": "gpt-5.5", "web_search": "disabled",
            "features": {"plugins": False},
            "model_providers": {"fixture": {"name": "Fixture", "base_url": url,
                "wire_api": "responses", "requires_openai_auth": False,
                "request_max_retries": 0, "stream_max_retries": 0}},
        })
        cfg, store, scm, agents, _ = delivery
        cfg.projects["demo"].initial_max_repairs = 5
        cfg.profiles["plan_reviewer"] = AcpProfile(
            kind="acp", provider="codex", model="gpt-5.5",
            command=[node, "--import", loader, str(source / "src/index.ts")],
            fallback=["backup"], startup_timeout=30, prompt_timeout=30,
        )
        cfg.profiles["backup"] = AcpProfile(kind="acp", provider="codex", model="backup-fixture")
        calls, failures = [], []

        def factory(name, profile, environment):
            calls.append(name)
            assert name != "backup", "unproven worker shutdown must prevent replacement"
            if name != "plan_reviewer":
                return agents.factory(name, profile, environment)
            executor = AcpExecutor(name, profile, environment)
            run = executor.run_stage

            def observe(*args, **kwargs):
                try:
                    return run(*args, **kwargs)
                except Exception as exc:
                    failures.append(exc)
                    raise
            executor.run_stage = observe
            return executor

        # Retain SDK retry ownership/count, but avoid 50 seconds of fixture backoff.
        sleeps = []
        def retry_sleep(delay):
            if delay in (5, 15, 30):
                sleeps.append(delay)
            else:
                time.sleep(delay)
        monkeypatch.setattr("openhands.sdk.agent.acp_agent.time",
                            SimpleNamespace(sleep=retry_sleep, time=time.time, monotonic=time.monotonic))
        coordinator = Coordinator(cfg, store, factory, env=env, skip_preflight=True)
        if scenario == "rejected":
            reserve = store.start_initial_repair
            def stop_after_reservation(*args, **kwargs):
                reserve(*args, **kwargs)
                raise KeyboardInterrupt
            monkeypatch.setattr(store, "start_initial_repair", stop_after_reservation)
            with pytest.raises(KeyboardInterrupt):
                submit((cfg, store, scm, agents, coordinator))
            first = {"job_id": "demo:issue-3", **store.delivery("demo:issue-3")}
        else:
            first = submit((cfg, store, scm, agents, coordinator))
        row = next(r for r in store.stages(first["job_id"]) if r.stage == "plan_reviewer")
        if scenario in ("transient", "unknown"):
            assert len(failures) == 1
            wire = structured_error(failures[0])
            assert wire.code == -32603
            assert wire.data["message"] == "Codex turn failed."
            if scenario == "transient":
                assert wire.data["codexErrorInfo"] == {"httpConnectionFailed": {"httpStatusCode": 503}}
            else:
                assert wire.data["codexErrorInfo"] == "modelNotFound"
            assert failures[0].code == ("ProviderUnavailable" if scenario == "transient" else "Blocked")
            assert first["error_code"] == ("WorkspaceDrainRequired" if scenario == "transient" else "Blocked")
            assert first["initial_repair"]["receipts"] == []
            assert "clean_retry" not in first["initial_repair"]
            if scenario == "transient":
                assert first["initial_repair"]["drain_required"]
            assert row.status != "completed" and row.attempts == 1
            assert row.model == "gpt-5.5"
            assert sleeps == [5, 15, 30]
            assert bool(store.circuits()) is (scenario == "transient")
            history = store.attempt_log(first["job_id"], "plan_reviewer")
            assert not any(a["outcome"] == "completed" for a in history)
            before = list(calls)
            store.close()
            store = StateStore(cfg.state_db)
            coordinator = Coordinator(cfg, store, factory, env=env, skip_preflight=True)
            again = submit((cfg, store, scm, agents, coordinator))
            assert again["error_code"] == "WorkspaceDrainRequired" and calls == before
            assert again["initial_repair"]["receipts"] == []
            assert store.attempt_log(first["job_id"], "plan_reviewer") == history
        else:
            assert not failures and not store.circuits()
            if scenario == "quoted":
                assert row.status == "completed"
                assert first["status"] == "dry-run"
                assert first["initial_repair"]["receipts"] == []
                assert "routing discovery failed" in row.output
            else:
                receipts = first["initial_repair"]["receipts"]
                assert len(receipts) == 1
                assert receipts[0]["snapshots"]["plan_reviewer"]["status"] == "completed"
                assert "VERDICT: REJECT" in receipts[0]["input"]["output"]
        assert scm.pushes == scm.creates == 0
        store.close()
    finally:
        mock.terminate()
        try:
            mock.wait(timeout=10)
        except subprocess.TimeoutExpired:
            mock.kill()
            mock.wait(timeout=5)
        log.close()
    observed = json.loads(evidence.read_text())
    assert observed["requests"] and observed["unexpected"] == 0
    assert all(r.get("model") == "gpt-5.5" for r in observed["requests"])
