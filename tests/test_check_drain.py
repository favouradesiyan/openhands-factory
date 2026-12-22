"""Timed-out checks need explicit drain, including legacy and published repairs."""
import copy
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from oh_factory.delivery import Delivery
from oh_factory.errors import ConfigError, StageBlocked
from test_delivery import delivery, new_head, submit
from test_feedback import finding, publish, repair, restart
from test_lease_recovery import attest

JOB = "demo:issue-3"


@pytest.fixture
def timed_check(delivery, tmp_path):
    ready = tmp_path / "check-ready"
    script = tmp_path / "check.py"
    script.write_text("from pathlib import Path\nimport time\n"
                      "print('check evidence before timeout', flush=True)\n"
                      f"if not Path({str(ready)!r}).exists(): time.sleep(60)\n")
    project = delivery[0].projects["demo"]
    project.checks = [shlex.join([sys.executable, str(script)])]
    project.check_timeout = 1
    return ready


@pytest.mark.parametrize("mode", ["zero-budget", "enrolled", "published"])
def test_timeout_survives_restart_and_resumes_only_after_drain(delivery, timed_check, mode):
    if mode == "enrolled":
        delivery[0].projects["demo"].initial_max_repairs = 5
    if mode == "published":
        timed_check.touch()
        publish(delivery)
        delivery[2].findings = [finding(delivery)]
        repair(delivery)
        timed_check.unlink()
    failed = submit(delivery)
    assert failed["error_code"] == "WorkspaceDrainRequired", failed
    prior = copy.deepcopy(failed["checks"])
    assert prior["timed_out"] and prior["status"] == "failed"
    assert "check evidence before timeout" in prior["results"][0]["stdout"]
    calls = list(delivery[3].calls)
    pushes = delivery[2].pushes
    stages = delivery[1].stages(JOB)
    policy = copy.deepcopy(failed.get("initial_repair"))

    delivery = restart(delivery)
    for _ in range(2):
        assert submit(delivery)["error_code"] == "WorkspaceDrainRequired"
        assert delivery[1].delivery(JOB)["checks"] == prior
    assert delivery[3].calls == calls
    assert delivery[2].pushes == pushes
    assert delivery[1].stages(JOB) == stages
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = factory.reconcile_interrupted(JOB)
    assert manifest["items"] == [{"checks": True, "timed_out": True,
                                  **{k: prior[k] for k in ("run_id", "sha", "commands")}}]
    with pytest.raises(ConfigError, match="explicit evidence"):
        factory.reconcile_interrupted(JOB, manifest)
    recovered = factory.reconcile_interrupted(JOB, attest(manifest))
    assert recovered["recovery"]["checks"] == prior
    assert recovered["checks"]["status"] == "interrupted"
    assert "timed_out" not in recovered["checks"]
    if policy:
        assert recovered["initial_repair"] == {**policy, "drain_required": False}
    # A receipt does not allow a different checkout to use the old drain evidence.
    dirty = Path(recovered["workspace"]) / "late-write"
    dirty.write_text("unaccounted for")
    assert submit(delivery)["error_code"] == "WorkspaceDrainRequired"
    assert delivery[3].calls == calls
    dirty.unlink()
    timed_check.touch()
    result = submit(delivery)
    assert result["status"] == ("published" if mode == "published" else "dry-run"), result
    assert result["checks"]["status"] == "passed"
    assert result["checks"]["run_id"] != prior["run_id"]
    assert result["checks"]["sha"] == prior["sha"]
    assert delivery[3].calls == calls + ["diff_reviewer"]
    histories = submit(delivery)["recoveries"]
    assert histories[-1]["checks"] == prior
    if policy:
        assert result["initial_repair"]["receipts"] == policy["receipts"]
        assert result["initial_repair"]["limit"] == policy["limit"]


@pytest.mark.parametrize("mutation", ["timeout-marker", "run-id", "commands", "sha"])
def test_stale_timeout_manifest_cannot_settle_checks(delivery, timed_check, mutation):
    submit(delivery)
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = attest(factory.reconcile_interrupted(JOB))
    item = manifest["items"][0]
    if mutation == "timeout-marker":
        del item["timed_out"]  # Same identity as a plan taken before the timeout.
    elif mutation == "run-id":
        item["run_id"] = "stale"
    elif mutation == "commands":
        item["commands"] = ["true"]
    else:
        item["sha"] = "0" * 40
    before = delivery[1].delivery(JOB)
    with pytest.raises((ConfigError, StageBlocked)):
        factory.reconcile_interrupted(JOB, manifest)
    assert delivery[1].delivery(JOB) == before


@pytest.mark.parametrize("change", ["dirty", "head", "lease"])
def test_timeout_reconciliation_refuses_unsafe_workspace(delivery, timed_check, change):
    failed = submit(delivery)
    workspace = Path(failed["workspace"])
    factory = Delivery(delivery[-1], "demo", delivery[2])
    if change == "dirty":
        (workspace / "writer-output").write_text("preserve me")
    elif change == "head":
        new_head(workspace)
    else:
        delivery[1].claim(JOB, "still-alive", 3600)
    manifest = attest(factory.reconcile_interrupted(JOB))
    before = delivery[1].delivery(JOB)
    with pytest.raises(StageBlocked):
        factory.reconcile_interrupted(JOB, manifest)
    assert delivery[1].delivery(JOB) == before


def test_repeated_timeout_receipts_retain_failure_without_recursive_history(delivery, timed_check):
    snapshots = []
    for _ in range(2):
        failed = submit(delivery)
        assert failed["error_code"] == "WorkspaceDrainRequired"
        snapshots.append(copy.deepcopy(failed["checks"]))
        factory = Delivery(delivery[-1], "demo", delivery[2])
        result = factory.reconcile_interrupted(JOB, attest(factory.reconcile_interrupted(JOB)))
        assert result["recovery"]["checks"] == snapshots[-1]
        assert "reconciled" not in result["recovery"]["checks"]
        json.dumps(result)
    assert snapshots[0]["run_id"] != snapshots[1]["run_id"]
    assert result["recoveries"][-1]["checks"] == snapshots[0]
    timed_check.touch()
    assert submit(delivery)["status"] == "dry-run"


def test_detached_writer_proxy_blocks_successor_until_explicit_drain(delivery, timed_check, tmp_path):
    failed = submit(delivery)
    workspace = Path(failed["workspace"])
    written = workspace / "detached-output"
    # A pytest-owned separate session models a descendant that escaped killpg.
    # Keeping it our direct child lets the fixture reliably terminate AND reap it.
    script = f"from pathlib import Path; import time; Path({str(written)!r}).write_text('late write'); time.sleep(60)"
    child = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
    try:
        deadline = time.monotonic() + 5
        while not written.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert written.exists() and child.poll() is None
        calls = list(delivery[3].calls)
        assert submit(delivery)["error_code"] == "WorkspaceDrainRequired"
        assert delivery[3].calls == calls and written.read_text() == "late write"
    finally:
        child.terminate()
        child.wait(timeout=5)
    # Preserve late output outside the checkout, then inspect and attest the drained state.
    written.rename(tmp_path / "preserved-late-output")
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = attest(factory.reconcile_interrupted(JOB))
    manifest["worker_drain"]["evidence"] = f"fixture writer PID {child.pid} terminated and reaped; output preserved"
    factory.reconcile_interrupted(JOB, manifest)
    timed_check.touch()
    assert submit(delivery)["status"] == "dry-run"
