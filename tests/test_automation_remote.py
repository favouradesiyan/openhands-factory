"""Credential-free checks of the SDK boundaries required by the desktop plan."""

import os
from pathlib import Path
import secrets
import shlex
import socket
import subprocess
import sys
import time

import httpx
import pytest

from conftest import fixture_command
from oh_factory.scm import git
from test_delivery import FakeSCM


@pytest.fixture(scope="module")
def remote_workspace(tmp_path_factory):
    pytest.importorskip("openhands.agent_server")
    from openhands.sdk.workspace import RemoteWorkspace

    root = tmp_path_factory.mktemp("agent-server")
    session_key = secrets.token_hex(24)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        workspace = RemoteWorkspace(host=f"http://127.0.0.1:{listener.getsockname()[1]}",
                                    working_dir=str(root), api_key=session_key)
        with (root / "server.log").open("w") as log:
            server = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "openhands.agent_server.api:api",
                 "--fd", str(listener.fileno()), "--ws", "wsproto"],
                pass_fds=(listener.fileno(),), stdout=log, stderr=subprocess.STDOUT, cwd=root,
                env={"HOME": str(root), "PATH": os.defpath, "OH_SESSION_API_KEYS_0": session_key,
                     "LITELLM_LOCAL_MODEL_COST_MAP": "true", "LITELLM_MODE": "PRODUCTION",
                     "OH_CONVERSATIONS_PATH": str(root / "history")},
            )
            try:
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline and server.poll() is None:
                    try:
                        if workspace.client.get("/server_info", timeout=1).is_success:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.1)
                else:
                    pytest.fail("Agent Server did not start: " + (root / "server.log").read_text()[-1500:])
                yield workspace
            finally:
                workspace.reset_client()
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


def test_remote_acp_aliases_and_retained_history(remote_workspace):
    from openhands.sdk import Conversation
    from openhands.sdk.agent import ACPAgent

    observed = []
    for requested in ("author-alias", "reviewer-alias"):
        agent = ACPAgent(acp_command=fixture_command("--reject-model"), acp_model=requested,
                         acp_prompt_timeout=10)
        conversation = Conversation(agent=agent, workspace=remote_workspace,
                                    delete_on_close=False, visualizer=None)
        path = f"/api/conversations/{conversation.id}"
        try:
            conversation.send_message("fixture model evidence")
            conversation.run()
            assert agent.current_model_id is None
            info = remote_workspace.client.get(path)
            info.raise_for_status()
            observed.append(info.json()["current_model_id"])
        finally:
            conversation.close()
        history = remote_workspace.client.get(path + "/events/search")
        history.raise_for_status()
        assert "fake-acp[fake-default]" in history.text
    assert observed == ["fake-default", "fake-default"]


def test_reviewed_bundle_crosses_remote_file_api(remote_workspace, tmp_path):
    checkout = Path(remote_workspace.working_dir) / "checkout"
    branch = "factory/issue-3"
    FakeSCM().checkout(checkout, "main", branch)
    reviewed = git(checkout, "rev-parse", "HEAD")
    remote_bundle = checkout.parent / "reviewed.bundle"
    command = shlex.join(["git", "bundle", "create", str(remote_bundle), branch])
    assert remote_workspace.execute_command(command, cwd=str(checkout)).exit_code == 0
    local_bundle = tmp_path / "received.bundle"
    transfer = remote_workspace.file_download(remote_bundle, local_bundle)
    assert transfer.success
    remote_bundle.unlink()
    git(tmp_path, "init", "--bare", "trusted.git")
    trusted = tmp_path / "trusted.git"
    git(trusted, "fetch", str(local_bundle), f"refs/heads/{branch}")
    assert git(trusted, "rev-parse", "FETCH_HEAD") == reviewed
