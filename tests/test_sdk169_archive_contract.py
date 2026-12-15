"""Offline SDK archive observations. Run only as in docs/sdk-169-archive-lifecycle.md."""

import asyncio
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
import urllib.request
from uuid import uuid4

import pytest

try:
    SERVER = version("openhands-agent-server")
except PackageNotFoundError:
    SERVER = "absent"
PROBE_ENVS = {"1.69.0": "sdk169", "1.71.1": "sdk171"}
if SERVER not in PROBE_ENVS:
    pytest.skip(f"archive probe requires openhands-agent-server in {tuple(PROBE_ENVS)} (found {SERVER})",
                allow_module_level=True)


def _isolated():
    required = {
        "LITELLM_LOCAL_MODEL_COST_MAP": "true", "LITELLM_MODE": "PRODUCTION",
        "PYTHON_DOTENV_DISABLED": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    }
    paths = {"HOME": "home", "TMPDIR": "tmp", "OH_PERSISTENCE_DIR": "persist",
             "OPENHANDS_AGENT_SERVER_CONFIG_PATH": "absent.json"}
    allowed = {"ISSUE46_ROOT", "OPENHANDS_SUPPRESS_BANNER", "__CF_USER_TEXT_ENCODING",
               "LC_CTYPE", "PYTEST_VERSION"}
    root = Path(os.getenv("ISSUE46_ROOT", ".")).resolve()
    return (
        sys.flags.isolated and not ({"openhands", "litellm"} & sys.modules.keys())
        and not (os.environ.keys() - required.keys() - paths.keys() - allowed)
        and all(os.getenv(k) == v for k, v in required.items())
        and root.parent.parent == Path("/private/tmp")
        and root.parent.name.startswith("factory-issue46.") and root.name == "probe"
        and Path(sys.prefix).resolve() == root.parent / PROBE_ENVS[SERVER]
        and Path.cwd().resolve() == root / "work"
        and all(Path(os.getenv(k, ".")).resolve() == root / v for k, v in paths.items())
        and all((root / d).is_dir() for d in ("tmp", "persist", "home"))
        and not os.path.lexists(root / "absent.json")
    )


if not _isolated():
    pytest.exit("Unsafe archive probe environment. See docs/sdk-169-archive-lifecycle.md", 4)
for package in ("openhands-sdk", "openhands-tools", "openhands-workspace"):
    if version(package) != SERVER:
        pytest.exit(f"Archive probe requires all four OpenHands packages at {SERVER}", 4)

TIMEOUT = 10
STOP = ["docker", "stop", "A"]
FAILURE = "daemon refused to stop fixture A"


class DockerScript:
    """Script exact argv at the SDK command boundary. State here is simulated."""

    def __init__(self, unexpected):
        self.lock = threading.Lock()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.expected = []
        self.commands = []
        self.unexpected = unexpected
        self.built = []
        self.running = set()
        self.attempts = []
        self.stopped = []

    def build(self, cid):
        from openhands.agent_server.docker_runtime.registry import ConversationContainer

        with self.lock:
            generation = chr(ord("A") + len(self.built))
            self.built.append(generation)
            self.running.add(generation)
        return ConversationContainer("http://runtime.invalid", "", generation)

    def expect(self, argv, *, stdout="", error=""):
        with self.lock:
            self.expected.append(subprocess.CompletedProcess(argv, int(bool(error)), stdout, error))

    def execute(self, argv):
        with self.lock:
            if not self.expected or argv != self.expected[0].args:
                self.unexpected.append("unscripted Docker command")
                raise AssertionError("Unscripted Docker command")
            result = self.expected.pop(0)
            self.commands.append(argv)
            if argv[1] == "rm":
                self.running.discard(argv[-1])
            if argv[1] != "stop":
                return result
            self.attempts.append(argv[-1])
        self.entered.set()
        if not self.release.wait(TIMEOUT):
            with self.lock:
                self.unexpected.append("stop timeout")
            raise TimeoutError("Stop barrier was never released")
        with self.lock:
            if result.returncode == 0:
                self.running.discard(argv[-1])
                self.stopped.append(argv[-1])
        return result

    def snapshot(self, registry, cid):
        with self.lock:
            container = registry.get(cid)
            return dict(registered=[container.container_id] if container else [],
                        pending=registry.is_starting(cid), stopping=cid in registry._stopping,
                        built=self.built.copy(), running=sorted(self.running),
                        attempts=self.attempts.copy(), stopped=self.stopped.copy(),
                        unexpected=self.unexpected.copy())


@pytest.fixture(scope="session")
def offline():
    # Cover SDK, LiteLLM and default app imports, including gaps between tests.
    unexpected = []

    def refuse(operation):
        def blocked(*args, **kwargs):
            unexpected.append(operation)
            raise AssertionError(f"Unexpected operation: {operation}")
        return blocked

    with pytest.MonkeyPatch.context() as patch:
        for name in ("connect", "connect_ex", "sendto"):
            patch.setattr(socket.socket, name, refuse(name))
        for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr",
                     "getnameinfo"):
            patch.setattr(socket, name, refuse(name))
        # Keep Popen subscriptable for type annotations in MCP.
        patch.setattr(subprocess.Popen, "__init__", refuse("subprocess"))
        patch.setattr(os, "system", refuse("system"))
        patch.setattr(urllib.request, "urlopen", refuse("urlopen"))
        try:
            yield unexpected, refuse
        finally:
            assert not unexpected


@pytest.fixture
def docker(offline, monkeypatch):
    unexpected, refuse = offline
    script = DockerScript(unexpected)
    try:
        import httpx
        from openhands.agent_server.docker_runtime import registry, routers

        monkeypatch.setattr(registry, "execute_command", script.execute)
        monkeypatch.setattr(registry, "urlopen", refuse("urlopen"))
        monkeypatch.setattr(routers, "proxy_http", refuse("proxy"))
        monkeypatch.setattr(routers, "httpx", SimpleNamespace(
            AsyncClient=refuse("inner HTTP"), HTTPError=httpx.HTTPError))
        assert not script.unexpected
        yield script
    finally:
        assert not script.unexpected
        assert not script.expected


def _seed(registry, cid):
    from openhands.agent_server.models import StoredConversation
    from openhands.sdk import Agent, LLM
    from openhands.sdk.conversation.state import ConversationState
    from openhands.sdk.security.confirmation_policy import NeverConfirm
    from openhands.sdk.workspace import LocalWorkspace

    registry.provisioning.create(cid)
    directory = registry.conversation_dir(cid)
    directory.mkdir(parents=True)
    stored = StoredConversation(id=cid, workspace=LocalWorkspace(working_dir="/workspace"),
                                confirmation_policy=NeverConfirm())
    state = ConversationState(id=cid, agent=Agent(llm=LLM(model="test-model"), tools=[]),
                              workspace=stored.workspace, confirmation_policy=stored.confirmation_policy)
    (directory / "meta.json").write_text(stored.model_dump_json())
    (directory / "base_state.json").write_text(state.model_dump_json())


@asynccontextmanager
async def _server(config, cid, docker, *, restart=False):
    import httpx
    from fastapi import APIRouter, FastAPI
    from openhands.agent_server.api import add_domain_error_handler
    from openhands.agent_server.conversation_service import ConversationService
    from openhands.agent_server.docker_runtime.registry import DockerConversationRegistry
    from openhands.agent_server.persistence import ServerStores
    from openhands.agent_server.server_context import ServerContext, install_server_context

    stores = ServerStores.from_config(config)
    registry = DockerConversationRegistry(config, stores)
    registry._build_container = docker.build
    try:
        if not restart:
            _seed(registry, cid)
        async with ConversationService(conversations_dir=config.conversations_path) as service:
            registry.configure_service(service)
            app = FastAPI()
            add_domain_error_handler(app)
            install_server_context(app, ServerContext(config, stores, registry, service))
            routes = APIRouter()
            registry.add_execution_routes(routes)
            app.include_router(routes, prefix="/api")
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, trust_env=False,
                                         base_url="http://test") as client:
                yield SimpleNamespace(registry=registry, service=service, client=client,
                                      transport=transport, app=app)
    finally:
        # Shutdown also stops any generation retained by the scenario.
        if container := registry.get(cid):
            docker.expect(["docker", "stop", container.container_id])
        await asyncio.wait_for(registry.shutdown(), TIMEOUT)
        assert registry.get(cid) is None


@pytest.fixture
def run(docker, tmp_path, monkeypatch):
    from openhands.agent_server.config import Config
    from pydantic import SecretStr

    assert tmp_path.resolve().is_relative_to(Path(os.environ["TMPDIR"]).resolve())
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persist"))
    config = Config(
        conversation_runtime="docker", conversation_idle_ttl_seconds=None,
        secret_key=SecretStr(secrets.token_hex(32)), conversations_path=tmp_path / "conversations",
        workspace_path=tmp_path / "workspace", conversation_worktree_root=tmp_path / "worktrees",
        bash_events_dir=tmp_path / "bash", conversation_storage_retention_days=None,
        conversation_storage_disk_budget=None,
    )
    cid = uuid4()
    path = f"/api/conversations/{cid}"

    async def exercise(scenario):
        async with asyncio.timeout(3 * TIMEOUT), _server(config, cid, docker) as server:
            server.cid = cid
            server.path = path
            server.reprovision = path + "/runtime/reprovision"
            server.archive = path + "/archive"
            server.snapshot = lambda: docker.snapshot(server.registry, cid)
            server.marker = lambda: json.loads(
                (server.registry.conversation_dir(cid) / "meta.json").read_text()
            ).get("archived_at")
            assert (await server.client.post(server.reprovision)).status_code == 200
            assert server.snapshot()["built"] == ["A"] and server.marker() is None
            await scenario(server)

    return lambda scenario: asyncio.run(exercise(scenario))


def _report(case, **data):
    print(json.dumps(dict(case=case, **data)))


def _archived(response, server):
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(server.cid)
    assert body["archived_at"] and body["archived_at"] == server.marker()
    assert not ({"activation_id", "container_id", "generation", "stop_receipt",
                 "stopped", "shutdown_receipt"} & body.keys())
    return body["runtime_info"]


def test_normal_archive_and_late_requests(run, docker):
    async def normal(s):
        docker.expect(STOP)
        response = await s.client.post(s.archive)
        runtime = _archived(response, s)
        late = [(await s.client.post(s.reprovision)).status_code,
                (await s.client.get(s.path + "/run")).status_code,
                (await s.client.post("/api/conversations", json={"conversation_id": str(s.cid)})).status_code]
        state = s.snapshot()
        _report("H1", archive=response.status_code, runtime=runtime, late=late,
                archived_at=s.marker(), **state)
        assert late == [409, 409, 409] and state["built"] == ["A"]
        assert runtime == {"runtime_status": "missing", "can_resume": True, "runtime_error": None}
        assert state["attempts"] == state["stopped"] == ["A"]
        assert not state["running"] and not state["registered"]
    run(normal)


async def _race(s, docker, monkeypatch, *, during_stop):
    from openhands.agent_server.docker_runtime import routers

    docker.expect(STOP)
    refreshed, resume, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    checks = []
    check = routers._is_conversation_archived
    refresh = s.service.refresh_persisted_conversation

    def observe_marker(registry, cid):
        result = check(registry, cid)
        checks.append(result)
        return result

    async def pause_after_refresh(cid):
        await refresh(cid)
        refreshed.set()
        await asyncio.wait_for(resume.wait(), TIMEOUT)

    async def archive():
        response = await s.client.post(s.archive)
        snapshot = s.snapshot()
        return dict(status=response.status_code, runtime=_archived(response, s), **snapshot)

    if during_stop:
        docker.release.clear()
    else:
        monkeypatch.setattr(s.service, "refresh_persisted_conversation", pause_after_refresh)

    async with asyncio.timeout(2 * TIMEOUT), asyncio.TaskGroup() as tasks:
        archiving = tasks.create_task(archive())
        try:
            if during_stop:
                assert await asyncio.wait_for(asyncio.to_thread(docker.entered.wait, 5), 6)
                event = s.registry._stopping[s.cid]
                wait = event.wait

                async def observe_wait():
                    assert asyncio.current_task() is competing and not event.is_set()
                    waiting.set()
                    return await wait()

                monkeypatch.setattr(event, "wait", observe_wait)
            else:
                await asyncio.wait_for(refreshed.wait(), TIMEOUT)
                assert s.snapshot()["stopped"] == ["A"] and not s.snapshot()["stopping"]

            assert s.marker() is None
            monkeypatch.setattr(routers, "_is_conversation_archived", observe_marker)
            competing = tasks.create_task(s.client.post(s.reprovision))
            if during_stop:
                await asyncio.wait_for(waiting.wait(), 5)
                assert not competing.done() and not docker.release.is_set()
            else:
                await asyncio.wait_for(competing, 5)
                assert s.snapshot()["registered"] == ["B"] and s.marker() is None
            assert checks == [False] and not archiving.done()
        finally:
            docker.release.set()
            resume.set()

    at_return = archiving.result()
    settled = dict(competitor=competing.result().status_code, archived_at=s.marker(), **s.snapshot())
    _report("H2a" if during_stop else "H2b", checks=checks, waited=waiting.is_set(),
            at_archive_return=at_return, after_settle=settled)
    assert at_return["status"] == settled["competitor"] == 200
    assert not at_return["stopping"] and at_return["stopped"] == ["A"]
    if at_return["registered"] or not during_stop:
        assert at_return["registered"] == ["B"] and not at_return["pending"]
        assert at_return["runtime"]["runtime_status"] == "available"
    assert settled["registered"] == settled["running"] == ["B"]
    assert settled["built"] == ["A", "B"] and settled["archived_at"]
    assert settled["attempts"] == settled["stopped"] == ["A"]
    assert not settled["pending"] and not settled["stopping"]


def test_admission_during_stop(run, docker, monkeypatch):
    run(lambda s: _race(s, docker, monkeypatch, during_stop=True))


def test_admission_after_refresh_before_marker(run, docker, monkeypatch):
    run(lambda s: _race(s, docker, monkeypatch, during_stop=False))


def test_internal_registry_diagnostic(run, docker):
    async def direct(s):
        docker.expect(STOP)
        response = await s.client.post(s.archive)
        _archived(response, s)
        replacement = await s.registry.get_or_create(s.cid)
        state = s.snapshot()
        _report("H2c", internal=True, archived_at=s.marker(), **state)
        assert replacement.container_id == "B" and s.marker()
        assert state["registered"] == state["running"] == ["B"]
        assert state["stopped"] == ["A"]
    run(direct)


@pytest.mark.parametrize("listing_failed", [True, False], ids=["failed-list", "removed"])
def test_restart_cleanup(run, docker, caplog, listing_failed):
    async def restart(s):
        from openhands.agent_server.docker_runtime.registry import logger

        listing = ["docker", "ps", "-aq", "--filter",
                   f"label=ai.openhands.runtime-owner={s.registry.owner}"]
        removal = ["docker", "rm", "-f", "A"]
        if listing_failed:
            docker.expect(listing, error="fixture listing failure")
        else:
            docker.expect(listing, stdout="A\n")
            docker.expect(removal)

        async with _server(s.registry.config, s.cid, docker, restart=True) as second:
            registry = second.registry
            assert registry.owner == s.registry.owner and registry.get(s.cid) is None
            logger.addHandler(caplog.handler)
            try:
                await asyncio.wait_for(registry.start(), TIMEOUT)
            finally:
                logger.removeHandler(caplog.handler)
            warning = "Failed to list stale conversation containers" in caplog.messages
            response = await second.client.post(s.archive)
            runtime = _archived(response, s)
            state = docker.snapshot(registry, s.cid)
            _report("H3a" if listing_failed else "H3b", archive=response.status_code,
                    runtime=runtime, warning=warning, commands=docker.commands,
                    archived_at=s.marker(), **state)
            assert warning == listing_failed
            assert docker.commands == ([listing] if listing_failed else [listing, removal])
            assert not state["attempts"] and not state["registered"]
            assert state["running"] == (["A"] if listing_failed else [])
            assert s.registry.get(s.cid).container_id == "A"
            assert runtime == {"runtime_status": "missing", "can_resume": True, "runtime_error": None}
    run(restart)


def test_stop_failure(run, docker, monkeypatch):
    async def failure(s):
        errors = []
        stop = s.registry.stop

        async def observe_stop(cid):
            try:
                return await stop(cid)
            except RuntimeError as exc:
                errors.append(str(exc))
                raise

        monkeypatch.setattr(s.registry, "stop", observe_stop)
        docker.expect(STOP, error=FAILURE)
        response = await s.client.post(s.archive)
        assert errors == [f"Failed to stop conversation container: {FAILURE}"]
        assert response.status_code == 500 and s.marker() is None
        assert s.snapshot()["registered"] == ["A"]
        inspect = ["docker", "inspect", "-f", "{{.State.Running}}", "A"]
        docker.expect(inspect, stdout="true\n")
        retry = await s.client.post(s.reprovision)
        state = s.snapshot()
        _report("H4", archive=response.status_code, error=errors[0], archived_at=s.marker(),
                reprovision=retry.status_code, **state)
        assert docker.commands == [STOP, inspect] and retry.status_code == 200
        assert state["attempts"] == ["A"] and not state["stopped"]
        assert state["built"] == state["registered"] == state["running"] == ["A"]
    run(failure)


def test_lost_archive_response_and_retry(run, docker, monkeypatch):
    import httpx

    async def lost(s):
        completed = []
        send = s.transport.handle_async_request

        async def discard(request):
            response = await send(request)
            await response.aread()
            await response.aclose()
            completed.append(response)
            raise httpx.ReadError("fixture response loss", request=request)

        docker.expect(STOP)
        with monkeypatch.context() as patch:
            patch.setattr(s.transport, "handle_async_request", discard)
            with pytest.raises(httpx.ReadError, match="fixture response loss"):
                await s.client.post(s.archive)
        first, = completed
        runtime = _archived(first, s)
        marker = s.marker()
        before = s.snapshot()
        retry = await s.client.post(s.archive)
        assert _archived(retry, s) == runtime
        body = first.json()
        again = retry.json()
        _report("H5", server=first.status_code, client="ReadError", retry=retry.status_code,
                fields=sorted(body), runtime=runtime, marker_before=marker, marker_after=s.marker(),
                stops_before=before["stopped"], stops_after=s.snapshot()["stopped"])
        assert s.marker() == marker and before == s.snapshot()
        assert before["attempts"] == before["stopped"] == ["A"]
        assert set(runtime) == {"runtime_status", "can_resume", "runtime_error"}
        body.pop("updated_at")
        again.pop("updated_at")
        assert body == again
    run(lost)
