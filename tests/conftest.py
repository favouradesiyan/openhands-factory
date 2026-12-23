import http.client
import json
import os
import socket
import sys
import uuid
from pathlib import Path

import pytest

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"
os.environ["LITELLM_MODE"] = "PRODUCTION"
from openhands.sdk import Message, TextContent
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import MessageEvent

os.environ.setdefault("OPENHANDS_SUPPRESS_BANNER", "1")

FIXTURE = Path(__file__).parent / "fixtures" / "fake_acp_server.py"


def fixture_command(*extra: str) -> list[str]:
    return [sys.executable, str(FIXTURE), *extra]


@pytest.fixture
def acp_log(tmp_path, monkeypatch):
    path = tmp_path / "acp.log"
    monkeypatch.setenv("FAKE_ACP_LOG", str(path))

    def read() -> list[dict]:
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    return read


@pytest.fixture
def fake_env(tmp_path):
    """Environment that satisfies every profile's preflight without real secrets."""
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text(
        json.dumps({"auth_mode": "chatgpt", "tokens": {"refresh_token": "not-a-real-token"}})
    )
    return {
        "CODEX_HOME": str(codex_home),
        "ANTHROPIC_API_KEY": "placeholder",
        "INTERNAL_LLM_API_KEY": "placeholder",
    }


class StubConversation:
    """Stands in for the SDK conversation on the API side (no LLM call)."""

    prompts: list[str] = []

    def __init__(self, agent=None, workspace=None, persistence_dir=None, reply="api-stub reply"):
        self.agent, self.workspace, self.reply = agent, workspace, reply
        self.id = uuid.uuid4()
        self.events = []
        self.execution_status = ConversationExecutionStatus.IDLE

    @property
    def state(self):
        return self

    def send_message(self, text):
        StubConversation.prompts.append(text)

    def run(self):
        from litellm import ModelResponse
        self.agent.llm.telemetry.log_llm_call(ModelResponse(model=self.agent.llm.model), cost=None)
        self.execution_status = ConversationExecutionStatus.FINISHED
        self.events.append(
            MessageEvent(
                source="agent",
                llm_message=Message(role="assistant", content=[TextContent(text=self.reply)]),
            )
        )

    def close(self):
        pass


MIXED_TOML = """
state_db = "{db}"

[profiles.codex]
kind = "acp"
provider = "codex"
command = {codex_cmd}

[profiles.claude]
kind = "acp"
provider = "claude-code"
auth = "api_key"
command = {claude_cmd}

[profiles.internal]
kind = "api"
model = "openai/internal-model"
base_url = "https://llm.internal.example/v1"
api_key_env = "INTERNAL_LLM_API_KEY"

[projects.demo]
workspace = "{ws}"

[projects.demo.roles]
implement = "codex"
review = {{ profile = "claude", model = "claude-review-model" }}
verify = "internal"

[[projects.demo.stages]]
name = "implement"
role = "implement"
prompt = "IMPLEMENT: {{task}}"

[[projects.demo.stages]]
name = "review"
role = "review"
prompt = "REVIEW of [{{previous_output}}]"

[[projects.demo.stages]]
name = "verify"
role = "verify"
prompt = "VERIFY after {{previous_stage}}: {{previous_output}}"
"""


@pytest.fixture
def mixed_config(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    path = tmp_path / "factory.toml"
    path.write_text(
        MIXED_TOML.format(
            db=tmp_path / "state.db",
            ws=ws,
            codex_cmd=json.dumps(fixture_command()),
            claude_cmd=json.dumps(fixture_command()),
        )
    )
    return path


def reconcile_delivery(delivery, job_id='demo:issue-3'):
    """The synchronous fixture executor has exited; no production worker is touched."""
    from oh_factory.delivery import Delivery
    factory = Delivery(delivery[-1], 'demo', delivery[2])
    manifest = factory.reconcile_interrupted(job_id)
    manifest['reason'] = 'fixture interrupted executor has exited'
    manifest['worker_drain'] = {'confirmed': True, 'stopped_by': 'pytest',
                               'evidence': 'synchronous fake executor returned; no executor children exist'}
    return factory.reconcile_interrupted(job_id, manifest)


@pytest.fixture(autouse=True)
def block_external_network(request, monkeypatch):
    if request.node.get_closest_marker("live"):
        return
    create_connection = socket.create_connection
    http_connect = http.client.HTTPConnection.connect
    https_connect = http.client.HTTPSConnection.connect

    def check(host):
        if host not in ("127.0.0.1", "::1", "localhost"):
            pytest.fail(f"network access to {host}")

    def connect(address, *args, **kwargs):
        check(address[0])
        return create_connection(address, *args, **kwargs)

    def guarded_http(self):
        check(self.host)
        return http_connect(self)

    def guarded_https(self):
        check(self.host)
        return https_connect(self)

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", guarded_http)
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", guarded_https)


@pytest.fixture
def github_router(monkeypatch):
    from github_router import GitHubRouter
    return GitHubRouter(monkeypatch)


def reconcile_manual(cfg, store, job="j", **edits):
    """Synchronous fake executor has returned and no children remain."""
    from oh_factory.manual import reconcile
    plan = reconcile(cfg, store, "demo", job)
    plan.update(reason="resume retained fixture", worker_drain={
        "confirmed": True, "stopped_by": "pytest", "evidence": "fixture and descendants stopped"})
    if plan["action"] == "bind":
        plan["historical_workspace"] = True
    plan.update(edits)
    return reconcile(cfg, store, "demo", job, plan)
