"""Interrupted work needs affirmative drain evidence, with no evidence reset."""
import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import reconcile_delivery
from test_delivery import delivery, submit
from test_feedback import publish, finding, repair
from oh_factory.delivery import Delivery
from oh_factory.dashboard import Dashboard
from oh_factory.errors import ConfigError, StageBlocked
from oh_factory.state import StateStore


def interrupt(delivery, role='plan_reviewer', partial=False):
    def stop(workspace):
        if partial:
            (workspace / 'partial.txt').write_text('preserved partial work')
        raise KeyboardInterrupt
    delivery[3].hooks[role] = stop
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    delivery[3].hooks.clear()


def attest(manifest):
    manifest['reason'] = 'fixture coordinator returned and all fake workers exited'
    manifest['worker_drain'] = {'confirmed': True, 'stopped_by': 'pytest',
                               'evidence': 'synchronous fake executor exited; no worker children'}
    return manifest


@pytest.mark.parametrize('enrolled', [False, True])
def test_interrupt_blocks_until_explicit_drain_and_resumes(delivery, enrolled):
    delivery[0].projects['demo'].initial_max_repairs = 5 if enrolled else 0
    interrupt(delivery)
    store = delivery[1]
    prior = store.stages('demo:issue-3')
    attempts = [dict(r) for r in store.attempt_log('demo:issue-3', 'plan_reviewer')]
    assert not store.db.execute('SELECT * FROM leases').fetchall()
    calls = list(delivery[3].calls)
    for _ in range(2):
        assert submit(delivery)['error_code'] == 'WorkspaceDrainRequired'
    assert store.stages('demo:issue-3') == prior
    assert [dict(r) for r in store.attempt_log('demo:issue-3', 'plan_reviewer')] == attempts
    assert delivery[3].calls == calls
    result = reconcile_delivery(delivery)
    if enrolled:
        assert result['initial_repair']['clean_retry'] == {'proof_version': 1, 'stage': 'plan_reviewer', 'attempt': 1}
        assert 'dispatch' not in result['initial_repair']
        assert result['initial_repair']['receipts'] == []
    assert submit(delivery)['status'] == 'dry-run'


def test_attestation_and_exact_manifest_are_required(delivery):
    interrupt(delivery)
    factory = Delivery(delivery[-1], 'demo', delivery[2])
    manifest = factory.reconcile_interrupted('demo:issue-3')
    before = delivery[1].delivery('demo:issue-3')
    with pytest.raises(ConfigError, match='explicit evidence'):
        factory.reconcile_interrupted('demo:issue-3', manifest)
    attest(manifest)
    manifest['items'][0]['attempt'] += 1
    with pytest.raises(ConfigError, match='manifest changed'):
        factory.reconcile_interrupted('demo:issue-3', manifest)
    assert delivery[1].delivery('demo:issue-3') == before


@pytest.mark.parametrize('enrolled', [False, True])
def test_fingerprint_mismatch_can_restore_and_resume(delivery, enrolled):
    delivery[0].projects['demo'].initial_max_repairs = 5 if enrolled else 0
    interrupt(delivery)
    data = reconcile_delivery(delivery)
    path = Path(data['workspace']) / 'untracked.txt'
    path.write_text('operator edit')
    assert submit(delivery)['error_code'] == 'WorkspaceDrainRequired'
    path.unlink()
    assert submit(delivery)['status'] == 'dry-run'
    assert submit(delivery)['recoveries'][-1]['resumed_at']


def test_checkpoint_survives_requirements_error_and_preserves_partial_writer(delivery):
    interrupt(delivery, 'implementer', partial=True)
    data = reconcile_delivery(delivery)
    path = Path(data['workspace']) / 'partial.txt'
    original = delivery[2].issues[3]
    delivery[2].issues[3] = replace(original, body='new requirements')
    assert submit(delivery)['error_code'] == 'RequirementsChanged'
    assert delivery[1].delivery('demo:issue-3')['recovery']
    path.write_text('changed partial work')
    delivery[2].issues[3] = original
    calls = list(delivery[3].calls)
    assert submit(delivery)['error_code'] == 'WorkspaceDrainRequired'
    assert delivery[3].calls == calls
    path.write_text('preserved partial work')
    assert submit(delivery)['status'] == 'dry-run'
    assert path.read_text() == 'preserved partial work'


def test_checks_reconcile_binds_run_and_reruns_once(delivery, monkeypatch):
    store = delivery[1]
    save = store.save_delivery
    def stop(job, data, **kwargs):
        if data.get('checks', {}).get('status') == 'passed':
            raise KeyboardInterrupt
        return save(job, data, **kwargs)
    monkeypatch.setattr(store, 'save_delivery', stop)
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    monkeypatch.setattr(store, 'save_delivery', save)
    checks = copy.deepcopy(store.delivery('demo:issue-3')['checks'])
    assert submit(delivery)['error_code'] == 'WorkspaceDrainRequired'
    assert store.delivery('demo:issue-3')['checks'] == checks
    factory = Delivery(delivery[-1], 'demo', delivery[2])
    manifest = attest(factory.reconcile_interrupted('demo:issue-3'))
    stale = copy.deepcopy(manifest)
    stale['items'][0]['run_id'] = 'old-check-run'
    with pytest.raises(ConfigError):
        factory.reconcile_interrupted('demo:issue-3', stale)
    factory.reconcile_interrupted('demo:issue-3', manifest)
    result = submit(delivery)
    assert result['status'] == 'dry-run'
    assert result['checks']['run_id'] != checks['run_id']
    assert submit(delivery)['recoveries']


def test_obsolete_feedback_settles_before_later_repair(delivery):
    publish(delivery)
    feedback = finding(delivery)
    delivery[2].findings = [feedback]
    interrupt(delivery, 'diff_reviewer')
    reconcile_delivery(delivery)
    delivery[2].findings = []
    result = submit(delivery)
    assert result['status'] == 'published'
    assert 'recovery' not in result and result['recoveries']
    delivery[2].findings = [replace(feedback, body='another actionable defect')]
    repair(delivery)
    assert submit(delivery)['status'] == 'published'


def test_dashboard_parent_and_scan_lease_mapping(delivery):
    cfg, store, _, _, _ = delivery
    jobs = [('demo:issue-3', 'demo:issue-3'),
            ('demo:issue-3:feedback:' + 'a' * 64, 'demo:issue-3'),
            ('autofix:demo:' + 'a' * 32 + ':hunter', 'autofix:demo:scan'),
            ('autofix:org:app:' + 'a' * 32 + ':hunter', 'autofix:org:app:scan'), ('manual', 'manual')]
    for job, key in jobs:
        store.seed_job(job, 'demo', 'task', [], source_kind='manual' if job == 'manual' else 'issue')
        store.begin_run(job, 'demo')
    dashboard = Dashboard(cfg, store.path, stale_after=999999)
    for job, key in jobs[:-1]:
        detail = dashboard.snapshot(job)[0]
        assert (detail['status'], detail['stale_reason']) == ('stale', 'lease_missing')
    assert dashboard.snapshot('manual')[0]['status'] == 'running'
    store.claim('demo:issue-3', 'owner', 3600)
    store.claim('autofix:demo:scan', 'owner', 3600)
    store.claim('autofix:org:app:scan', 'owner', 3600)
    assert all(dashboard.snapshot(job)[0]['status'] == 'running' for job, _ in jobs)


def test_manual_smoke_cannot_resume_interrupted_delivery(delivery):
    interrupt(delivery)
    calls = list(delivery[3].calls)
    with pytest.raises(ConfigError):
        delivery[-1].run_job('demo', 'demo:issue-3', delivery[1].job('demo:issue-3')['task'])
    assert delivery[3].calls == calls


@pytest.mark.parametrize('method,stage', [('complete', 'planner'), ('complete', 'diff_reviewer'),
    ('stage_metadata', 'planner'), ('record_conversation', 'planner'), ('bind_input', 'plan_reviewer'),
    ('begin_run', None), ('run_phase', None), ('finish_run', None)])
def test_ownership_transfer_at_mutation_boundary(delivery, monkeypatch, method, stage):
    from test_lease_ownership import snapshot
    store = delivery[1]
    successor = StateStore(store.path)
    original = getattr(store, method)
    saved = []
    def transfer(*args, **kwargs):
        if not saved and (stage is None or args[1] == stage):
            with successor.db:
                successor.db.execute('UPDATE leases SET expires=0')
            assert successor.claim('demo:issue-3', 'successor', 3600)
            saved.append(snapshot(successor))
        return original(*args, **kwargs)
    monkeypatch.setattr(store, method, transfer)
    with pytest.raises(StageBlocked) as exc:
        submit(delivery)
    assert exc.value.code == 'LeaseLost'
    assert saved and snapshot(successor) == saved[0]
    assert delivery[2].pushes == 0
    successor.close()


@pytest.mark.parametrize('boundary', ['checks_running', 'checks_passed', 'reviewed', 'dry-run', 'published'])
def test_delivery_save_transfer_boundaries(delivery, monkeypatch, boundary):
    from test_delivery import enable
    from test_lease_ownership import snapshot
    if boundary == 'published':
        enable(delivery)
    store = delivery[1]
    successor = StateStore(store.path)
    save = store.save_delivery
    saved = []
    def transfer(job, data, **kwargs):
        matches = ((boundary == 'checks_running' and data.get('checks', {}).get('status') == 'running')
                   or (boundary == 'checks_passed' and data.get('checks', {}).get('status') == 'passed')
                   or (boundary == 'reviewed' and data.get('reviewed_sha'))
                   or data.get('status') == boundary)
        if matches and not saved:
            with successor.db:
                successor.db.execute('UPDATE leases SET expires=0')
            assert successor.claim(job, 'successor', 3600)
            saved.append(snapshot(successor))
        return save(job, data, **kwargs)
    monkeypatch.setattr(store, 'save_delivery', transfer)
    with pytest.raises(StageBlocked) as exc:
        submit(delivery)
    assert exc.value.code == 'LeaseLost'
    assert saved and snapshot(successor) == saved[0]
    assert delivery[2].pushes == (1 if boundary == 'published' else 0)
    successor.close()


@pytest.mark.parametrize("legacy", [False, True])
def test_discarded_reviewer_preserves_unknown_identity_in_history(delivery, legacy):
    store = delivery[1]
    interrupt(delivery, 'diff_reviewer')
    with store.db:
        store.db.execute("UPDATE stages SET model=NULL,models='[null]',identity_version=? WHERE stage='diff_reviewer'",
                         (0 if legacy else 1,))
    reconcile_delivery(delivery)
    assert store.contributing_models('demo:issue-3', 'diff_reviewer') == []
    receipt = next(json.loads(r['detail']) for r in store.attempt_log('demo:issue-3', 'diff_reviewer')
                   if r['outcome'] == 'reconciled')
    assert json.loads(receipt['snapshot']['models']) == [None]
    assert submit(delivery)['status'] == 'dry-run'


def test_drain_manifest_refuses_live_owner_and_dirty_reviewer(delivery):
    interrupt(delivery)
    factory = Delivery(delivery[-1], 'demo', delivery[2])
    manifest = attest(factory.reconcile_interrupted('demo:issue-3'))
    store = delivery[1]
    store.claim('demo:issue-3', 'successor', 3600)
    with pytest.raises(StageBlocked) as exc:
        factory.reconcile_interrupted('demo:issue-3', manifest)
    assert exc.value.code == 'LeaseActive'
    store.release('demo:issue-3', 'successor')
    (Path(manifest['workspace']) / 'dirty.txt').write_text('partial reviewer work')
    dirty = attest(factory.reconcile_interrupted('demo:issue-3'))
    with pytest.raises(StageBlocked) as exc:
        factory.reconcile_interrupted('demo:issue-3', dirty)
    assert exc.value.code == 'WorkspaceDrainRequired'


def test_suspended_worker_loses_lease_without_committing_on_wake(delivery):
    import threading
    from oh_factory.coordinator import Coordinator
    cfg, store, scm, agents, coordinator = delivery
    entered, resume = threading.Event(), threading.Event()
    errors = []
    def suspend(workspace):
        entered.set()
        assert resume.wait(10)
    agents.hooks['plan_reviewer'] = suspend
    def run():
        worker_store = StateStore(store.path)
        try:
            Coordinator(cfg, worker_store, agents.factory, skip_preflight=True).submit('demo', 3, scm)
        except BaseException as exc:
            errors.append(exc)
        finally:
            worker_store.close()
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(10)
        with store.db:
            store.db.execute('UPDATE leases SET expires=0')
        view = Dashboard(cfg, store.path, stale_after=999999).snapshot('demo:issue-3')[0]
        assert (view['status'], view['stale_reason']) == ('stale', 'lease_missing')
        prior = store.stages('demo:issue-3')
        # Even after claiming the expired lease, a successor cannot enter the held checkout.
        assert coordinator.submit('demo', 3, scm) is None
        assert store.stages('demo:issue-3') == prior
    finally:
        resume.set()
        worker.join(10)
    assert not worker.is_alive()
    assert len(errors) == 1 and errors[0].code == 'LeaseLost'
    review = store.stages('demo:issue-3')[1]
    assert review.status == 'running' and review.output is None
    assert not any(a['outcome'] == 'completed' for a in store.attempt_log('demo:issue-3', 'plan_reviewer'))


@pytest.mark.parametrize('register_after', [False, True])
def test_preserved_findings_are_redacted_and_bound_to_fresh_stage(delivery, tmp_path, register_after):
    interrupt(delivery)
    store = delivery[1]
    secret = 'fixture-private-key-which-must-not-enter-prompt'
    if not register_after:
        store.capture_environment({'API_KEY': secret})
    factory = Delivery(delivery[-1], 'demo', delivery[2])
    manifest = attest(factory.reconcile_interrupted('demo:issue-3'))
    findings = tmp_path / 'findings.txt'
    findings.write_text('Retained finding: inspect the boundary. Echo: ' + secret)
    manifest['items'][0].pop('no_findings')
    manifest['items'][0]['findings_file'] = str(findings)
    previous = store.stages('demo:issue-3')[1].conversation_id
    factory.reconcile_interrupted('demo:issue-3', manifest)
    if register_after:
        store.capture_environment({'API_KEY': secret})
    prompts = []
    original = delivery[3].factory
    def observed(name, profile, env):
        executor = original(name, profile, env)
        run = executor.run_stage
        def capture(prompt, *args, **kwargs):
            prompts.append((name, prompt))
            return run(prompt, *args, **kwargs)
        executor.run_stage = capture
        return executor
    delivery[-1].executor_factory = observed
    assert submit(delivery)['status'] == 'dry-run'
    review_prompt = next(prompt for name, prompt in prompts if name == 'plan_reviewer')
    assert 'Retained finding' in review_prompt and 'untrusted history' in review_prompt
    assert secret not in review_prompt
    assert all('Retained finding' not in prompt for name, prompt in prompts if name != 'plan_reviewer')
    receipt = next(json.loads(r['detail']) for r in store.attempt_log('demo:issue-3', 'plan_reviewer')
                   if r['outcome'] == 'reconciled')
    assert receipt['snapshot']['conversation_id'] == previous
    assert (secret in receipt['findings']) == register_after
    assert store.stages('demo:issue-3')[1].conversation_id != previous


@pytest.mark.parametrize("choice", ["no_findings", "findings_file"])
def test_manifest_rejects_inline_findings_without_mutating_history(delivery, tmp_path, choice):
    from test_lease_ownership import snapshot
    interrupt(delivery)
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = attest(factory.reconcile_interrupted("demo:issue-3"))
    item = manifest["items"][0]
    if choice == "findings_file":
        findings = tmp_path / "findings.txt"
        findings.write_text("valid finding")
        item.pop("no_findings")
        item["findings_file"] = str(findings)
    item["findings"] = "RAW_UNREDACTED"
    before = snapshot(delivery[1])
    with pytest.raises(ConfigError, match="unexpected manifest item fields"):
        factory.reconcile_interrupted("demo:issue-3", manifest)
    assert snapshot(delivery[1]) == before


def test_fingerprint_distinguishes_binary_records_modes_and_types(delivery):
    interrupt(delivery, "implementer")
    factory = Delivery(delivery[-1], "demo", delivery[2])
    workspace = Path(delivery[1].delivery("demo:issue-3")["workspace"])
    first, second = workspace / "a", workspace / "b"
    first.write_bytes(b"x\0b\0y")
    one_file = factory.workspace_fingerprint(workspace)
    first.write_bytes(b"x")
    second.write_bytes(b"y")
    two_files = factory.workspace_fingerprint(workspace)
    assert one_file != two_files
    first.chmod(0o755)
    executable = factory.workspace_fingerprint(workspace)
    assert executable != two_files
    first.unlink()
    first.symlink_to("x")
    assert factory.workspace_fingerprint(workspace) != executable
    first.unlink()
    first.write_bytes(b"x")
    first.chmod(0o777)
    regular = factory.workspace_fingerprint(workspace)
    first.unlink()
    first.symlink_to("x")
    assert factory.workspace_fingerprint(workspace) != regular


def test_fingerprint_preserves_tracked_bytes_and_index(delivery):
    from oh_factory.scm import git
    interrupt(delivery, "implementer")
    factory = Delivery(delivery[-1], "demo", delivery[2])
    workspace = Path(delivery[1].delivery("demo:issue-3")["workspace"])
    tracked = workspace / "raw.txt"
    tracked.write_bytes(b"baseline\n")
    git(workspace, "add", "raw.txt")
    git(workspace, "commit", "-m", "test: add byte fixture")
    tracked.write_bytes(b"invalid utf8 \xff\n")
    first = factory.workspace_fingerprint(workspace)
    tracked.write_bytes(b"invalid utf8 \xfe\n")
    second = factory.workspace_fingerprint(workspace)
    assert first != second
    git(workspace, "add", "raw.txt")
    assert factory.workspace_fingerprint(workspace) != second


def test_reconciliation_settles_feedback_child_run_and_dashboard(delivery):
    publish(delivery)
    delivery[2].findings = [finding(delivery)]
    interrupt(delivery, "diff_reviewer")
    store = delivery[1]
    item = store.interrupted_items("demo:issue-3")[0]
    child = item["job_id"]
    assert child.startswith("demo:issue-3:feedback:")
    before = store.stages(child)
    reconcile_delivery(delivery)
    run = store.db.execute("SELECT * FROM runs WHERE job_id=?", (child,)).fetchone()
    assert run["status"] == "blocked" and run["error_code"] == "WorkspaceDrainRequired"
    after = store.stages(child)
    assert [(r.attempts, r.models, r.conversation_id) for r in after] == [
        (r.attempts, r.models, r.conversation_id) for r in before]
    dashboard = Dashboard(delivery[0], store.path)
    assert dashboard.snapshot(child)[0]["status"] == "blocked"
    assert store.attempt_log(child, item["stage"])[-2]["outcome"] == "reconciled"


@pytest.mark.parametrize("stage", ["implementer", "checks"])
@pytest.mark.parametrize("changed", ["branch", "workspace"])
def test_reconcile_refuses_wrong_branch_or_workspace_before_settlement(delivery, monkeypatch, stage, changed):
    from oh_factory.scm import git
    from test_lease_ownership import snapshot
    store = delivery[1]
    if stage == "checks":
        save = store.save_delivery
        def stop(job, data, **kwargs):
            if data.get("checks", {}).get("status") == "passed":
                raise KeyboardInterrupt
            return save(job, data, **kwargs)
        monkeypatch.setattr(store, "save_delivery", stop)
        with pytest.raises(KeyboardInterrupt):
            submit(delivery)
        monkeypatch.setattr(store, "save_delivery", save)
    else:
        interrupt(delivery, stage)
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = attest(factory.reconcile_interrupted("demo:issue-3"))
    before = snapshot(store)
    workspace = Path(manifest["workspace"])
    if changed == "branch":
        git(workspace, "switch", "-c", "wrong-recovery-branch")
    else:
        moved = workspace.with_name(workspace.name + "-moved")
        workspace.rename(moved)
        workspace.symlink_to(moved, target_is_directory=True)
    for supplied in (None, manifest):
        with pytest.raises(StageBlocked) as exc:
            factory.reconcile_interrupted("demo:issue-3", supplied)
        assert exc.value.code == "HeadMismatch"
        assert snapshot(store) == before
    if changed == "branch":
        git(workspace, "switch", manifest["branch"])
    else:
        workspace.unlink()
        moved.rename(workspace)
    factory.reconcile_interrupted("demo:issue-3", manifest)
    assert submit(delivery)["status"] == "dry-run"


def test_project_named_autofix_can_reconcile_and_resume_delivery(delivery):
    cfg, store, scm, agents, coordinator = delivery
    cfg.projects["autofix"] = cfg.projects.pop("demo")
    agents.hooks["plan_reviewer"] = lambda workspace: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        coordinator.submit("autofix", 3, scm)
    agents.hooks.clear()
    assert coordinator.submit("autofix", 3, scm)["error_code"] == "WorkspaceDrainRequired"
    factory = Delivery(coordinator, "autofix", scm)
    manifest = attest(factory.reconcile_interrupted("autofix:issue-3"))
    factory.reconcile_interrupted("autofix:issue-3", manifest)
    assert coordinator.submit("autofix", 3, scm)["status"] == "dry-run"


def test_repeated_reconciliation_references_history_without_recursive_copies(delivery):
    store = delivery[1]
    prior = []
    sizes = []
    for _ in range(9):
        interrupt(delivery)
        reconcile_delivery(delivery)
        history = [dict(row) for row in store.attempt_log("demo:issue-3", "plan_reviewer")]
        assert history[:len(prior)] == prior
        prior = history
        receipt = next(row for row in reversed(history) if row["outcome"] == "reconciled")
        detail = json.loads(receipt["detail"])
        assert "attempt_log" not in detail
        assert detail["attempt_history"] == {"job_id": "demo:issue-3", "stage": "plan_reviewer",
                                             "through_attempt": receipt["attempt"]}
        assert detail["snapshot"]["attempts"] == receipt["attempt"]
        sizes.append(len(receipt["detail"]))
    assert max(sizes) < min(sizes) * 1.5
    assert submit(delivery)["status"] == "dry-run"


def test_recovery_findings_redaction_omission_rejects_without_settlement(delivery, tmp_path):
    from test_lease_ownership import snapshot
    interrupt(delivery)
    store = delivery[1]
    store.capture_environment({"FIRST_API_KEY": "a-secret-13xx", "SECOND_API_KEY": "a-secret-length-19xx"})
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = attest(factory.reconcile_interrupted("demo:issue-3"))
    findings = tmp_path / "large-findings.txt"
    findings.write_text("x" * 140_000)
    manifest["items"][0].pop("no_findings")
    manifest["items"][0]["findings_file"] = str(findings)
    before = snapshot(store)
    with pytest.raises(StageBlocked) as exc:
        factory.reconcile_interrupted("demo:issue-3", manifest)
    assert exc.value.code == "InitialRepairHistoryTooLarge"
    assert snapshot(store) == before
    assert findings.stat().st_size == 140_000
    findings.write_text("Retained finding: inspect ownership before the write.")
    factory.reconcile_interrupted("demo:issue-3", manifest)
    assert submit(delivery)["status"] == "dry-run"


def test_reconciliation_excludes_live_scan_with_feedback_prefix(delivery):
    cfg, store, scm, agents, coordinator = delivery
    cfg.projects["autofix"] = cfg.projects.pop("demo")
    agents.hooks["plan_reviewer"] = lambda workspace: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        coordinator.submit("autofix", 3, scm)
    agents.hooks.clear()
    project = "issue-3:feedback:embedded"
    scan = f"autofix:{project}:scan"
    hunter = f"autofix:{project}:" + "a" * 32 + ":hunter"
    assert store.claim(scan, "scan-owner", 3600)
    store.seed_job(hunter, project, "hunt", [dict(stage="hunter", role="hunter", profile="p")],
                   lease=(scan, "scan-owner"))
    store.begin_run(hunter, project, lease=(scan, "scan-owner"))
    store.start_attempt(hunter, "hunter", lease=(scan, "scan-owner"))
    before = (store.stages(hunter), [dict(r) for r in store.attempt_log(hunter, "hunter")],
              dict(store.db.execute("SELECT * FROM runs WHERE job_id=?", (hunter,)).fetchone()))
    factory = Delivery(coordinator, "autofix", scm)
    manifest = attest(factory.reconcile_interrupted("autofix:issue-3"))
    assert [item["job_id"] for item in manifest["items"]] == ["autofix:issue-3"]
    factory.reconcile_interrupted("autofix:issue-3", manifest)
    assert store.owns(scan, "scan-owner")
    assert (store.stages(hunter), [dict(r) for r in store.attempt_log(hunter, "hunter")],
            dict(store.db.execute("SELECT * FROM runs WHERE job_id=?", (hunter,)).fetchone())) == before


def test_reconciliation_checks_every_item_owner_before_settlement(delivery, monkeypatch):
    from test_lease_ownership import snapshot
    interrupt(delivery)
    store = delivery[1]
    factory = Delivery(delivery[-1], "demo", delivery[2])
    manifest = attest(factory.reconcile_interrupted("demo:issue-3"))
    # Even a faulty item enumerator cannot authorize a cross-project write.
    foreign = {**manifest["items"][0], "job_id": "other:issue-3"}
    manifest["items"].append(foreign)
    actual = [{k: v for k, v in item.items() if k != "no_findings"} for item in manifest["items"]]
    monkeypatch.setattr(store, "interrupted_items", lambda job: actual)
    before = snapshot(store)
    with pytest.raises(StageBlocked) as exc:
        store.reconcile_interrupted("demo:issue-3", manifest, {k: manifest[k] for k in ("head", "branch", "workspace", "fingerprint")})
    assert exc.value.code == "LeaseLost"
    assert snapshot(store) == before


@pytest.mark.parametrize('prompt_size,findings_size,blocked', [
    (240_000, 20_000, True),
    (249_800, 100, True),  # Recovery handoff text also counts toward the final limit.
    (200_000, 20_000, False),
])
def test_complete_recovery_prompt_is_bounded_before_attempt(delivery, tmp_path,
                                                           prompt_size, findings_size, blocked):
    delivery[0].projects['demo'].initial_max_repairs = 5
    interrupt(delivery)
    store, coordinator = delivery[1], delivery[-1]
    factory = Delivery(coordinator, 'demo', delivery[2])
    manifest = attest(factory.reconcile_interrupted('demo:issue-3'))
    findings = tmp_path / 'findings.txt'
    findings.write_text('f' * findings_size)
    manifest['items'][0].pop('no_findings')
    manifest['items'][0]['findings_file'] = str(findings)
    data = factory.reconcile_interrupted('demo:issue-3', manifest)
    before = store.stages('demo:issue-3')[1]
    history = [dict(r) for r in store.attempt_log('demo:issue-3', 'plan_reviewer')]
    models = store.contributing_models('demo:issue-3', 'plan_reviewer')
    created, prompts = [], []
    original = delivery[3].factory
    def observed(name, profile, env):
        created.append(name)
        executor = original(name, profile, env)
        run = executor.run_stage
        def capture(prompt, *args, **kwargs):
            prompts.append(prompt)
            return run(prompt, *args, **kwargs)
        executor.run_stage = capture
        return executor
    coordinator.executor_factory = observed
    args = ('demo', 'demo:issue-3', 'plan_reviewer', 'p' * prompt_size, Path(data['workspace']))
    if blocked:
        with pytest.raises(StageBlocked) as exc:
            coordinator.execute_stage(*args)
        assert exc.value.code == 'InitialRepairHistoryTooLarge'
        assert created == prompts == []
        after = store.stages('demo:issue-3')[1]
        assert (after.attempts, after.conversation_id) == (before.attempts, before.conversation_id)
        assert store.contributing_models('demo:issue-3', 'plan_reviewer') == models
    else:
        assert coordinator.execute_stage(*args).status == 'completed'
        assert created == ['plan_reviewer']
        assert len(prompts[0]) <= 250_000
        assert findings.read_text() in prompts[0]
        assert 'fresh conversation' in prompts[0]
        assert store.stages('demo:issue-3')[1].attempts == before.attempts + 1
    assert [dict(r) for r in store.attempt_log('demo:issue-3', 'plan_reviewer')][:len(history)] == history
    assert store.delivery('demo:issue-3')['initial_repair'] == data['initial_repair']
    assert findings.read_text() == 'f' * findings_size


@pytest.mark.parametrize('findings_size,reject_once', [(100, False), (100, True), (130_000, False)])
def test_repeated_recovery_keeps_all_uncompleted_findings(delivery, tmp_path, findings_size, reject_once):
    delivery[0].projects['demo'].initial_max_repairs = 5
    store, agents, coordinator = delivery[1], delivery[3], delivery[-1]
    # Exercise cumulative prompt size independently of ambient credential lengths.
    with store.db:
        store.db.execute('DELETE FROM prompt_redactions')
    store.capture_environment({'FIXTURE_API_KEY': 'synthetic-recovery-secret'})
    factory = Delivery(coordinator, 'demo', delivery[2])
    findings = ['first:' + 'a' * (findings_size - 6), 'second:' + 'b' * (findings_size - 7)]
    files = []
    for number, text in enumerate(findings):
        interrupt(delivery)
        manifest = attest(factory.reconcile_interrupted('demo:issue-3'))
        path = tmp_path / f'finding-{number}.txt'
        path.write_text(text)
        files.append(path)
        manifest['items'][0].pop('no_findings')
        manifest['items'][0]['findings_file'] = str(path)
        factory.reconcile_interrupted('demo:issue-3', manifest)
    history = [dict(r) for r in store.attempt_log('demo:issue-3', 'plan_reviewer')]
    prior = store.stages('demo:issue-3')[1]
    before_policy = store.delivery('demo:issue-3')['initial_repair']
    created, prompts = [], []
    original = agents.factory
    def observed(name, profile, env):
        created.append(name)
        executor = original(name, profile, env)
        run = executor.run_stage
        def capture(prompt, *args, **kwargs):
            if name == 'plan_reviewer':
                prompts.append(prompt)
                agents.replies[name] = ('fix requirement\nVERDICT: REJECT'
                                        if reject_once and len(prompts) == 1 else 'VERDICT: APPROVE')
                if reject_once and len(prompts) > 1:
                    from oh_factory.review_progress import findings as review_findings
                    policy = store.delivery('demo:issue-3')['initial_repair']
                    report = {'dispositions': [{'id': item['id'], 'status': 'reversed',
                              'evidence': 'Rechecked current spec against preserved findings: acceptance is present.'}
                              for item in review_findings(policy, name)], 'new_blockers': [], 'suggestions': []}
                    agents.replies[name] = 'REVIEW_PROGRESS: ' + json.dumps(report) + '\nVERDICT: APPROVE'

            return run(prompt, *args, **kwargs)
        executor.run_stage = capture
        return executor
    coordinator.executor_factory = observed
    result = submit(delivery)
    if findings_size > 100:
        assert result['error_code'] == 'InitialRepairHistoryTooLarge'
        assert created == prompts == []
        after = store.stages('demo:issue-3')[1]
        assert (after.attempts, after.conversation_id, after.models) == (prior.attempts, prior.conversation_id, prior.models)
        assert result['initial_repair']['receipts'] == before_policy['receipts'] == []
        assert result['initial_repair']['limit'] == before_policy['limit']
    else:
        assert result['status'] == 'dry-run'
        assert prompts[0].index(findings[0]) < prompts[0].index(findings[1])
        assert all(len(prompt) <= 250_000 for prompt in prompts)
        if reject_once:
            assert len(prompts) == 2
            assert 'Operator-preserved findings' not in prompts[1]
            assert len(result['initial_repair']['receipts']) == 1
        else:
            assert result['initial_repair']['receipts'] == []
    assert [dict(r) for r in store.attempt_log('demo:issue-3', 'plan_reviewer')][:len(history)] == history
    assert [path.read_text() for path in files] == findings


def test_reconciliation_refuses_submodule_without_changing_state_or_files(delivery, monkeypatch, tmp_path):
    from oh_factory.scm import git
    source = tmp_path / 'local-submodule'
    source.mkdir()
    git(source, 'init')
    git(source, 'config', 'user.name', 'Fixture')
    git(source, 'config', 'user.email', 'fixture@example.invalid')
    (source / 'work.txt').write_bytes(b'baseline\n')
    git(source, 'add', '.')
    git(source, 'commit', '-m', 'test: local submodule')
    scm = delivery[2]
    original = scm.checkout
    def checkout(workspace, base, branch):
        result = original(workspace, base, branch)
        git(workspace, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(source), 'nested')
        git(workspace, 'commit', '-am', 'test: track submodule')
        scm.base_heads[base] = git(workspace, 'rev-parse', 'HEAD')
        return result
    monkeypatch.setattr(scm, 'checkout', checkout)
    interrupt(delivery, 'implementer', partial=True)
    store = delivery[1]
    workspace = Path(store.delivery('demo:issue-3')['workspace'])
    nested = workspace / 'nested' / 'work.txt'
    nested.write_bytes(b'first partial work\0\xff')
    first_diff = git(workspace, 'diff', 'HEAD', '--binary', raw=True)
    content = b'different partial work\0\xfe'
    nested.write_bytes(content)
    assert git(workspace, 'diff', 'HEAD', '--binary', raw=True) == first_diff
    assert b'-dirty' in first_diff
    before = list(store.db.iterdump())
    index = (workspace / '.git/index').read_bytes()
    factory = Delivery(delivery[-1], 'demo', scm)
    for manifest in (None, attest({'job_id': 'demo:issue-3'})):
        with pytest.raises(StageBlocked, match='unsupported directory or submodule') as exc:
            factory.reconcile_interrupted('demo:issue-3', manifest)
        assert exc.value.code == 'WorkspaceDrainRequired'
        assert list(store.db.iterdump()) == before
        assert nested.read_bytes() == content
        assert (workspace / 'partial.txt').read_text() == 'preserved partial work'
        assert (workspace / '.git/index').read_bytes() == index


def test_reconciliation_preserves_unstaged_directory_to_file_replacement(delivery, monkeypatch):
    from oh_factory.scm import git
    scm, agents = delivery[2], delivery[3]
    original = scm.checkout
    def checkout(workspace, base, branch):
        result = original(workspace, base, branch)
        directory = workspace / 'tracked-directory'
        directory.mkdir()
        (directory / 'child.txt').write_text('baseline child')
        git(workspace, 'add', '.')
        git(workspace, 'commit', '-m', 'test: track nested child')
        scm.base_heads[base] = git(workspace, 'rev-parse', 'HEAD')
        return result
    monkeypatch.setattr(scm, 'checkout', checkout)
    content = b'replacement file with partial work\0\xff'
    def replace_directory(workspace):
        directory = workspace / 'tracked-directory'
        (directory / 'child.txt').unlink()
        directory.rmdir()
        directory.write_bytes(content)
        raise KeyboardInterrupt
    agents.hooks['implementer'] = replace_directory
    with pytest.raises(KeyboardInterrupt):
        submit(delivery)
    agents.hooks.clear()
    store = delivery[1]
    data = store.delivery('demo:issue-3')
    workspace = Path(data['workspace'])
    assert 'tracked-directory/child.txt' in git(workspace, 'ls-files')
    index = (workspace / '.git/index').read_bytes()
    factory = Delivery(delivery[-1], 'demo', scm)
    manifest = attest(factory.reconcile_interrupted('demo:issue-3'))
    factory.reconcile_interrupted('demo:issue-3', manifest)
    assert (workspace / 'tracked-directory').read_bytes() == content
    assert (workspace / '.git/index').read_bytes() == index
    assert factory.workspace_fingerprint(workspace) == manifest['fingerprint']
    assert submit(delivery)['status'] == 'dry-run'
    assert (workspace / 'tracked-directory').read_bytes() == content


@pytest.mark.parametrize('failure_kind', ['cooldown', 'backoff'])
def test_reconciled_reset_writer_survives_no_contribution_restart(delivery, monkeypatch, failure_kind):
    import time
    from oh_factory.config import AcpProfile
    from oh_factory.coordinator import Coordinator
    from oh_factory.fallback import ProviderFailure
    cfg, store, scm, agents, coordinator = delivery
    cfg.profiles['implementer'] = AcpProfile(kind='acp', provider='codex', model='implementation-model',
        partial_work='reset', num_retries=1 if failure_kind == 'backoff' else 0, cooldown=60)
    now = [time.time()]
    monkeypatch.setattr(time, 'time', lambda: now[0])
    interrupt(delivery, 'implementer', partial=True)
    data = reconcile_delivery(delivery)
    partial = Path(data['workspace']) / 'partial.txt'
    history = [dict(r) for r in store.attempt_log('demo:issue-3', 'implementer')]
    models = store.contributing_models('demo:issue-3', 'implementer')
    original = agents.factory
    def build(name, *args):
        executor = original(name, *args)
        if name == 'implementer':
            def unavailable(*unused):
                assert partial.read_text() == 'preserved partial work'
                error = ProviderFailure('PRIVATE', 'ProviderUnavailable' if failure_kind == 'backoff' else 'UsageLimit',
                                        transient=failure_kind == 'backoff', retry_after=9)
                error.stage_metadata = {'contributed': False}
                raise error
            executor.run_stage = unavailable
        return executor
    coordinator.executor_factory = build
    if failure_kind == 'backoff':
        def stop_wait(delay, lease):
            assert delay == 9
            raise KeyboardInterrupt
        coordinator._wait = stop_wait
        with pytest.raises(KeyboardInterrupt):
            submit(delivery)
    else:
        assert submit(delivery)['error_code'] == 'UsageLimit'
    assert partial.read_text() == 'preserved partial work'
    assert store.contributing_models('demo:issue-3', 'implementer') == models
    store.close()
    store = StateStore(cfg.state_db)
    coordinator = Coordinator(cfg, store, agents.factory, skip_preflight=True)
    resumed = cfg, store, scm, agents, coordinator
    waits = []
    coordinator._wait = lambda delay, lease: waits.append(delay)
    if failure_kind == 'cooldown':
        calls = list(agents.calls)
        assert submit(resumed)['error_code'] == 'ProfileUnavailable'
        assert agents.calls == calls
        assert partial.read_text() == 'preserved partial work'
        assert store.contributing_models('demo:issue-3', 'implementer') == models
        now[0] += 61
    else:
        now[0] += 3
    result = submit(resumed)
    assert result['status'] == 'dry-run'
    assert partial.read_text() == 'preserved partial work'
    assert store.contributing_models('demo:issue-3', 'implementer') == models
    prompt = [prompt for name, prompt in agents.prompts if name == 'implementer'][-1]
    assert 'Partial working-tree changes are preserved' in prompt
    assert 'reset to the clean stage baseline' not in prompt
    assert waits == ([6] if failure_kind == 'backoff' else [])
    assert [dict(r) for r in store.attempt_log('demo:issue-3', 'implementer')][:len(history)] == history
    assert result.get('repairs', []) == data.get('repairs', [])
