"""Exercise the pinned Agent Server's real command timeout without a desktop or login."""

import asyncio
import json
import os
from pathlib import Path
import shlex
from subprocess import CompletedProcess
import sys

import pytest

from test_delivery import delivery  # Reuse the credential-free coordinator fixture.

WORKER = Path(__file__).parent.resolve() / "fixtures" / "automation_timeout_worker.py"


@pytest.mark.parametrize("phase", ["acp", "check"])
def test_agent_server_timeout_during_delivery(tmp_path, delivery, phase):
    pytest.importorskip("openhands.agent_server", reason="requires openhands-agent-server==1.67.0")
    from openhands.agent_server.bash_service import BashEventService
    from openhands.agent_server.models import BashOutput, ExecuteBashRequest

    cfg = delivery[0].model_dump(mode="json")
    writer = [sys.executable, str(WORKER), phase, str(tmp_path)]
    if phase == "acp":
        cfg["profiles"]["planner"] = {
            "kind": "acp", "provider": "codex", "model": "plan-model",
            "command": [*writer, "--delivery"], "prompt_timeout": 2,
        }
    else:
        cfg["projects"]["demo"]["checks"] = [shlex.join(writer)]
    (tmp_path / "runner.json").write_text(json.dumps(cfg))
    command = shlex.join([
        "env", "-i", "PATH=/usr/bin:/bin", f"HOME={tmp_path}", "OPENHANDS_SUPPRESS_BANNER=1",
        sys.executable, str(WORKER), "delivery", str(tmp_path),
    ])

    async def exercise_timeout():
        service = BashEventService(tmp_path / "events")
        try:
            started = asyncio.get_running_loop().time()
            cmd, task = await service.start_bash_command(
                ExecuteBashRequest(command="exec " + command, cwd=str(tmp_path), timeout=30)
            )

            async def wait_for_writer():
                while not task.done():
                    job = delivery[1].delivery("demo:issue-3")
                    if job and job.get("workspace"):
                        marker = Path(job["workspace"]) / "timeout-writes"
                        # ACP must outlive its two-second prompt timeout, not just start.
                        required = 21 if phase == "acp" else 0
                        if marker.is_file() and marker.stat().st_size > required:
                            return marker
                    await asyncio.sleep(0.05)
                pytest.fail(f"command returned before the {phase} writer was ready")

            # SDK imports and checkout startup share the command deadline; reserve time
            # for a ready writer instead of assuming startup always takes under 13 seconds.
            marker = await asyncio.wait_for(wait_for_writer(), timeout=20)
            await asyncio.wait_for(task, timeout=35)
            assert asyncio.get_running_loop().time() - started >= 30
            page = await service.search_bash_events(command_id__eq=cmd.id)
            assert any(isinstance(e, BashOutput) and e.exit_code == -1 for e in page.items)
            job = delivery[1].delivery("demo:issue-3")
            if phase == "acp":
                # Each byte represents at least 100 ms of active turn time.
                assert marker.stat().st_size > 21
            size_after_return = marker.stat().st_size
            for _ in range(40):
                await asyncio.sleep(0.05)
                if marker.stat().st_size > size_after_return:
                    break
            assert marker.stat().st_size > size_after_return, f"{phase} stopped writing at timeout"
            assert job["status"] != "published"
        finally:
            # A separate session may still be writing after Agent Server returns.
            (tmp_path / "stop").touch()
            await service.close()
            pid_file = tmp_path / "writer-pid"
            if pid_file.exists():
                pid = int(pid_file.read_text())
                for _ in range(50):
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    await asyncio.sleep(0.1)
                else:
                    pytest.fail(f"fixture {phase} writer survived test teardown")

    asyncio.run(exercise_timeout())


def test_workspace_cleanup_can_forget_a_running_container(monkeypatch):
    """A normal SDK cleanup return cannot authorize the next checkout writer."""
    docker = pytest.importorskip("openhands.workspace.docker.workspace")
    container_id = "a" * 64

    def start_fixture(workspace, image, context):
        workspace._container_id = container_id

    monkeypatch.setattr(docker.DockerWorkspace, "_start_container", start_fixture)
    workspace = docker.DockerWorkspace()
    attempted = []

    def failed_stop(argv):
        attempted.append(argv)
        return CompletedProcess(argv, 1, "", "daemon unavailable")

    monkeypatch.setattr(docker, "execute_command", failed_stop)
    workspace.cleanup()
    assert attempted == [["docker", "stop", container_id]]
    assert workspace._container_id is None
