"""Disposable writer and delivery worker for the Agent Server timeout tests."""

import os
from pathlib import Path
import sys
import time

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"
os.environ["LITELLM_MODE"] = "PRODUCTION"


def write_until_stopped(root, progress=None):
    (root / "writer-pid").write_text(str(os.getpid()))
    # Always terminate, including if pytest itself is interrupted.
    with Path("timeout-writes").open("ab", buffering=0) as stream:
        for tick in range(450):
            if (root / "stop").exists():
                break
            if progress and tick % 5 == 0:
                try:
                    progress()
                except BrokenPipeError:
                    # A detached writer need not stop when its ACP reader exits.
                    progress = None
            stream.write(b"x")
            time.sleep(0.1)


def run_fixture(mode, root):
    if mode == "check":
        write_until_stopped(root)
        return
    if mode == "acp":
        import fake_acp_server

        def send_activity():
            fake_acp_server.send({
                "jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": "fake-session-1",
                    "update": {"sessionUpdate": "agent_message_chunk",
                               "content": {"type": "text", "text": "working"}},
                },
            })

        def on_message(entry):
            if entry.get("method") == "session/prompt":
                write_until_stopped(root, progress=send_activity)

        fake_acp_server.log = on_message
        fake_acp_server.main()
        return

    from oh_factory.config import FactoryConfig
    from oh_factory.coordinator import Coordinator
    from oh_factory.executors import AcpExecutor
    from oh_factory.state import StateStore

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from test_delivery import Agents, FakeSCM

    agents = Agents()

    def factory(name, profile, env):
        if profile.kind == "acp":
            return AcpExecutor(name, profile, env)
        return agents.factory(name, profile, env)

    cfg = FactoryConfig.model_validate_json((root / "runner.json").read_text())
    Coordinator(cfg, StateStore(cfg.state_db), factory, skip_preflight=True).submit(
        "demo", 3, FakeSCM()
    )


if __name__ == "__main__":
    run_fixture(sys.argv[1], Path(sys.argv[2]))
