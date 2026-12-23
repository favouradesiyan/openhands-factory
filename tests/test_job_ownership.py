"""One durable owner per job ID, through the real CLI, SQLite and feature scheduler with local fakes."""

import json

import pytest

from conftest import reconcile_manual
from oh_factory import cli, manual
from oh_factory.coordinator import Coordinator
from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked
from test_delivery import Agents, delivery
from test_feature import ParallelAgents, feature, spec


@pytest.fixture
def smoke(delivery, tmp_path, monkeypatch):
    """The manual config shares the delivery database; the CLI gets local SCM and executor fakes."""
    cfg, store, scm, agents, _ = delivery
    root = tmp_path / "manual"
    root.mkdir()
    manual_cfg = cfg.model_copy(deep=True)
    manual_cfg.projects["demo"].scm = None
    manual_cfg.projects["demo"].workspace = str(root)
    monkeypatch.setattr(cli, "load_config", {"delivery": cfg, "manual": manual_cfg}.get)
    monkeypatch.setattr(cli, "Coordinator", lambda config, state: Coordinator(
        config, state, agents.factory, scms={"demo": scm}, skip_preflight=True))
    yield manual_cfg
    store.close()


def occupy(cfg, store, job, state):
    """Leave a manual job from before IDs were reserved in one of its durable states."""
    stages = [dict(stage=s.name, role=s.role, profile=s.role) for s in cfg.projects["demo"].stages]
    store.seed_job(job, "demo", "task", stages)
    store.start_attempt(job, "planner")
    store.stage_metadata(job, "planner", {"contributed": False})
    store.block(job, "planner", "ACPAuthRequired", "historical failure")
    if state == "legacy":
        return
    if state == "retired":
        plan = manual.reconcile(cfg, store, "demo", job, retire=True)
        plan.update(reason="fixture", worker_drain=dict(confirmed=True, stopped_by="pytest", evidence="no children"))
        manual.reconcile(cfg, store, "demo", job, plan)
        return
    reconcile_manual(cfg, store, job)
    if state == "receipt":
        return

    def fail(*args):
        raise StageBlocked("uncertain constructor", "ACPSpawnError")
    factory = fail if state == "operation" else Agents().factory
    Coordinator(cfg, store, factory, skip_preflight=True).run_job("demo", job, "task")
    assert bool(store.manual(job)["operation"]) == (state == "operation")
    assert all(r.status == "completed" for r in store.stages(job)) == (state == "completed")


def command(name, config, job="demo:issue-3", *extra):
    return cli.main([name, "-c", config, "--project", "demo", "--job-id", job, *extra])


@pytest.mark.parametrize("entry", [["submit", "--issue", "3"], ["tick"]])
@pytest.mark.parametrize("state", ["legacy", "operation", "receipt", "retired", "completed"])
def test_delivery_refuses_manual_id_and_recovery_survives(delivery, smoke, tmp_path, capsys, entry, state):
    cfg, store, scm, agents, _ = delivery
    job = "demo:issue-3"
    occupy(smoke, store, job, state)
    before = store.manual(job), store.manual_snapshot(job)
    assert cli.main([entry[0], "-c", "delivery", "--project", "demo", *entry[1:]]) == 2
    assert "belongs to an existing manual job" in capsys.readouterr().err
    assert (store.manual(job), store.manual_snapshot(job)) == before
    assert store.delivery(job) is None and not agents.calls
    assert not (tmp_path / ".oh-factory-workspaces").exists()
    assert store.claim(job, "next", 0)  # The refused delivery released its lease.
    if state in ("retired", "completed"):
        return
    assert command("reconcile-interrupted", "delivery", job, "--plan", "--retire") == 0
    assert json.loads(capsys.readouterr().out)["action"] == "retire"
    if state != "receipt":
        assert command("reconcile-interrupted", "manual", job, "--plan") == 0
        plan = json.loads(capsys.readouterr().out)
        plan.update(reason="fixture", worker_drain=dict(confirmed=True, stopped_by="pytest", evidence="no children"))
        if plan["action"] == "bind":
            plan["historical_workspace"] = True
        manifest = tmp_path / "plan.json"
        manifest.write_text(json.dumps(plan))
        assert command("reconcile-interrupted", "manual", job, "--manifest", str(manifest)) == 0
    command("smoke", "manual", job, "--task", "task")
    # Independent review can still stop later: reconciliation keeps an uncertain author unknown.
    planner = store.stages(job)[0]
    assert planner.status == "completed" and planner.attempts == before[1]["stages"][0]["attempts"] + 1


def test_tick_continues_past_manual_id(delivery, smoke, capsys):
    cfg, store, scm, agents, _ = delivery
    occupy(smoke, store, "demo:issue-3", "operation")
    scm.issues[4] = scm.issues[3].__class__(4, "Add answer", "Create answer.txt containing 42.",
                                            "https://github.com/owner/repo/issues/4", ("factory:ready",))
    assert cli.main(["tick", "-c", "delivery", "--project", "demo"]) == 0
    assert "demo:issue-4 dry-run" in capsys.readouterr().out


@pytest.mark.parametrize("state", ["legacy", "operation"])
def test_supplied_reservation_cannot_take_manual_id(delivery, smoke, tmp_path, capsys, state):
    cfg, store, scm, agents, coordinator = delivery
    job, owner = "demo:issue-3", "supplied-reservation"
    occupy(smoke, store, job, state)
    before = store.manual(job), store.manual_snapshot(job)
    assert store.claim(job, owner, 600, project="demo", global_limit=cfg.max_active,
                       project_limit=cfg.projects["demo"].max_active)
    with pytest.raises(StageBlocked) as refused:
        Delivery(coordinator, "demo", scm).submit(3, reservation=(job, owner))
    assert refused.value.code == "JobOwnershipConflict"
    assert (store.manual(job), store.manual_snapshot(job)) == before
    assert store.delivery(job) is None and not agents.calls
    assert not (tmp_path / ".oh-factory-workspaces").exists()
    assert not store.owns(job, owner)
    assert command("reconcile-interrupted", "manual", job, "--plan", "--retire") == 0
    assert json.loads(capsys.readouterr().out)["action"] == "retire"


def test_new_smoke_cannot_take_delivery_id(delivery, smoke, capsys):
    cfg, store, scm, agents, _ = delivery
    assert command("smoke", "manual", "demo:issue-3", "--task", "task") == 2
    assert "reserved" in capsys.readouterr().err
    assert not store.job("demo:issue-3") and not store.manual("demo:issue-3") and not agents.calls
    assert cli.main(["submit", "-c", "delivery", "--project", "demo", "--issue", "3"]) == 0
    assert command("smoke", "manual", "demo:issue-3", "--task", "task") == 2
    assert command("smoke", "manual", "demo:issue-3-notes", "--task", "task") == 0


def test_feature_child_waits_and_manual_owner_keeps_recovery(feature, smoke, tmp_path):
    cfg, store, scm, _, c, factory = feature
    occupy(smoke, store, "demo:issue-42", "operation")
    before = store.manual_snapshot("demo:issue-42")
    c.publisher_env.update(INTERVAL_LOG=str(tmp_path / "intervals"), FAKE_ACP_LOG=str(tmp_path / "acp"))
    c.executor_factory = ParallelAgents().factory
    factory.import_spec("f", spec({"key": "a", "repo": "owner/repo", "issue": 42},
                                  {"key": "b", "repo": "owner/repo", "issue": 43}))
    result = factory.tick("f")
    assert result["status"] == "waiting"
    assert result["tasks"]["a"]["error_code"] == "JobOwnershipConflict"
    assert result["tasks"]["b"]["status"] == "dry-run"
    assert store.delivery("demo:issue-42") is None and store.manual_snapshot("demo:issue-42") == before
    reconcile_manual(smoke, store, "demo:issue-42")
    rows = Coordinator(smoke, store, Agents().factory, skip_preflight=True).run_job("demo", "demo:issue-42", "task")
    assert rows[0].status == "completed" and rows[0].attempts == 3
