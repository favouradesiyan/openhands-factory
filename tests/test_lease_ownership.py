"""Every evidence write is fenced by the target's lease inside its transaction."""
import json

import pytest

from oh_factory.errors import StageBlocked, ConfigError
from oh_factory.state import StateStore, governing_lease


@pytest.mark.parametrize('job,key', [
    ('demo:issue-3', 'demo:issue-3'),
    ('demo:issue-3:feedback:' + 'a' * 64, 'demo:issue-3'),
    ('autofix:issue-3', 'autofix:issue-3'),
    ('autofix:issue-3:feedback:' + 'a' * 64, 'autofix:issue-3'),
    ('autofix:autofix:scan', 'autofix:autofix:scan'),
    ('autofix:issue-3:scan', 'autofix:issue-3:scan'),
    ('autofix:demo:' + 'a' * 32 + ':hunter', 'autofix:demo:scan'),
    ('autofix:demo:scan', 'autofix:demo:scan'),
    (('feature', 'f'), 'feature:f:scheduler'),
    ('manual', 'manual'),
])
def test_governing_lease(job, key):
    assert governing_lease(job) == key


def snapshot(store):
    return {r[0]: [tuple(row) for row in store.db.execute('SELECT * FROM "' + r[0] + '"')]
            for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if r[0] not in ('leases', 'capacity')}


MUTATIONS = {
    "seed_job": lambda s, l: s.seed_job('j', 'demo', 'task', [], lease=l),
    "begin_run": lambda s, l: s.begin_run('j', 'demo', lease=l),
    "run_phase": lambda s, l: s.run_phase('j', 'checks', lease=l),
    "finish_run": lambda s, l: s.finish_run('j', 'completed', lease=l),
    "block_run": lambda s, l: s.block_run('j', 'implementer', 'Failure', 'failure', lease=l),
    "block": lambda s, l: s.block('j', 'implementer', 'Failure', 'failure', lease=l),
    "retire_run": lambda s, l: s.retire_run('j', 'ObsoleteFinding', 'obsolete', lease=l),
    "reassign": lambda s, l: s.reassign('j', 'implementer', 'new', 'new-model', requested=('new', 'new-model'), lease=l),
    "start_attempt": lambda s, l: s.start_attempt('j', 'implementer', lease=l),
    "mark_interrupted": lambda s, l: s.mark_interrupted('j', 'implementer', lease=l),
    "record_conversation": lambda s, l: s.record_conversation('j', 'implementer', 'conversation', lease=l),
    "stage_metadata": lambda s, l: s.stage_metadata('j', 'implementer', {'model': 'reported'}, lease=l),
    "log_attempt": lambda s, l: s.log_attempt('j', 'implementer', 'retry', '{}', lease=l),
    "fallback": lambda s, l: s.fallback('j', 'implementer', 'p', 'unavailable', until=99999999999, code='ProviderUnavailable', lease=l),
    "trip_circuit": lambda s, l: s.trip_circuit('j', 'implementer', 'p', 'ProviderUnavailable', 99999999999, lease=l),
    "complete": lambda s, l: s.complete('j', 'implementer', 'done', {}, lease=l),
    "bind_input": lambda s, l: s.bind_input('j', 'implementer', 'sha', lease=l),
    "capture_baseline": lambda s, l: s.capture_baseline('j', 'implementer', 'sha', lease=l),
    "restore_baseline_models": lambda s, l: s.restore_baseline_models('j', 'implementer', '[]', lease=l),
    "reconcile_model_identity": lambda s, l: s.reconcile_model_identity('j', lease=l),
    "save_delivery": lambda s, l: s.save_delivery('j', {'status': 'pending'}, owner=l[1] if l else None),
}


@pytest.mark.parametrize('name,mutation', MUTATIONS.items())
@pytest.mark.parametrize('ownership', ['current', 'transferred', 'expired', 'absent', 'unowned_live'])
def test_atomic_mutation_matrix(tmp_path, name, mutation, ownership):
    store = StateStore(tmp_path / 'state.db')
    store.seed_job('j', 'demo', 'task', [dict(stage='implementer', role='implementer', profile='p')])
    store.start_attempt('j', 'implementer')
    other = StateStore(store.path)
    lease = None
    if ownership != 'absent':
        assert store.claim('j', 'old', 3600)
        lease = ('j', 'old')
    if ownership in ('transferred', 'expired'):
        with other.db:
            other.db.execute("UPDATE leases SET expires=0")
        if ownership == 'transferred':
            assert other.claim('j', 'new', 3600)
    before = snapshot(other)
    if ownership == 'unowned_live':
        lease = None
    if ownership in ('transferred', 'expired', 'unowned_live'):
        with pytest.raises(StageBlocked) as caught:
            mutation(store, lease)
        assert caught.value.code in ({'LeaseLost', 'LeaseActive'} if ownership == 'unowned_live' else {'LeaseLost'})
        assert snapshot(other) == before
    elif ownership == 'absent' and name == 'retire_run':
        with pytest.raises(StageBlocked):
            mutation(store, lease)
    else:
        mutation(store, lease)
    store.close()
    other.close()


@pytest.mark.parametrize('job,key', [('b', 'a'), ('x:issue-3:feedback:' + 'a' * 64, 'x:issue-4'),
                                     ('autofix:q:hunter', 'autofix:p:scan')])
def test_foreign_owner_cannot_seed(tmp_path, job, key):
    store = StateStore(tmp_path / 'state.db')
    store.claim(key, 'owner', 3600)
    before = snapshot(store)
    with pytest.raises(StageBlocked) as exc:
        store.seed_job(job, 'demo', 'task', [], lease=(key, 'owner'))
    assert exc.value.code == 'LeaseLost'
    assert snapshot(store) == before


@pytest.mark.parametrize('operation', ['save_scan', 'save_finding'])
def test_scan_key_is_bound(tmp_path, operation):
    store = StateStore(tmp_path / 'state.db')
    store.claim('autofix:p:scan', 'owner', 3600)
    before = snapshot(store)
    with pytest.raises(StageBlocked) as exc:
        if operation == 'save_scan':
            store.save_scan('q', {}, ('autofix:p:scan', 'owner'))
        else:
            store.save_finding({'project': 'q'}, ('autofix:p:scan', 'owner'))
    assert exc.value.code == 'LeaseLost'
    assert snapshot(store) == before


@pytest.mark.parametrize('job', ['demo:issue-3', 'demo:issue-3:feedback:' + 'a' * 64, 'autofix:demo:hunter'])
def test_manual_seed_refuses_coordinator_jobs(tmp_path, job):
    store = StateStore(tmp_path / 'state.db')
    store.save_delivery('demo:issue-3', {})
    before = snapshot(store)
    with pytest.raises(ConfigError):
        store.seed_job(job, 'demo', 'task', [], manual=True)
    assert snapshot(store) == before

from test_delivery import delivery
from test_feature import feature, spec


def test_preclaim_error_cannot_overwrite_successor_after_release(feature):
    _, store, _, _, _, factory = feature
    factory.import_spec('f', spec())
    stale = store.feature('f')
    store.claim('feature:f:scheduler', 'successor', 3600)
    current = store.feature('f')
    current['last_dispatched'] = 'successor-evidence'
    store.save_feature('f', current, lease=('feature:f:scheduler', 'successor'))
    store.release('feature:f:scheduler', 'successor')
    store.block_feature_if_current('f', stale, 'ConfigError', 'stale config')
    assert store.feature('f') == current
    saved = store.block_feature_if_current('f', current, 'ConfigError', 'current config')
    assert saved['last_dispatched'] == 'successor-evidence'
    assert saved['error'] == 'current config'


@pytest.mark.parametrize('combined', [False, True])
def test_mirror_token_cannot_settle_another_features_attempt(feature, combined):
    _, store, _, _, _, factory = feature
    factory.import_spec('f', spec())
    token = store.start_mirror('g', 'slot', 'target')
    store.claim('feature:f:scheduler', 'owner', 3600)
    current = store.feature('f')
    before = snapshot(store)
    with pytest.raises(StageBlocked) as exc:
        if combined:
            store.save_feature('f', {**current, 'last_dispatched': 'bad'},
                               lease=('feature:f:scheduler', 'owner'), mirror=(token, 'bound'))
        else:
            store.settle_mirror('f', token, 'bound', lease=('feature:f:scheduler', 'owner'))
    assert exc.value.code == 'LeaseLost'
    assert snapshot(store) == before
    own = store.start_mirror('f', 'slot', 'target', lease=('feature:f:scheduler', 'owner'))
    store.settle_mirror('f', own, 'bound', lease=('feature:f:scheduler', 'owner'))
    assert store.pending_mirror('f', 'slot') is None


@pytest.mark.parametrize('operation', ['save_feature', 'start_mirror', 'settle_mirror', 'save_feature_and_mirror'])
@pytest.mark.parametrize('state', ['transferred', 'expired', 'unowned_live'])
def test_feature_mutations_are_fenced(feature, operation, state):
    _, store, _, _, _, factory = feature
    factory.import_spec('f', spec())
    data = store.feature('f')
    token = store.start_mirror('f', 'slot', 'target')
    store.claim('feature:f:scheduler', 'old', 3600)
    if state != 'unowned_live':
        with store.db:
            store.db.execute('UPDATE leases SET expires=0')
        if state == 'transferred':
            store.claim('feature:f:scheduler', 'new', 3600)
    lease = None if state == 'unowned_live' else ('feature:f:scheduler', 'old')
    before = snapshot(store)
    with pytest.raises(StageBlocked):
        if operation == 'save_feature':
            store.save_feature('f', data, lease=lease)
        elif operation == 'start_mirror':
            store.start_mirror('f', 'new', 'target', lease=lease)
        elif operation == 'save_feature_and_mirror':
            store.save_feature('f', {**data, 'last_dispatched': 'bad'}, lease=lease,
                               mirror=(token, 'bound'))
        else:
            store.settle_mirror('f', token, 'bound', lease=lease)
    assert snapshot(store) == before


@pytest.mark.parametrize('combined', [False, True])
def test_public_mirror_settlement_requires_owner_and_commits_atomically(feature, combined):
    _, store, _, _, _, factory = feature
    factory.import_spec('f', spec())
    token = store.start_mirror('f', 'slot', 'target')
    assert not hasattr(store, 'finish_mirror')
    assert store.claim('feature:f:scheduler', 'owner', 3600)
    lease = ('feature:f:scheduler', 'owner')
    if combined:
        store.save_feature('f', {**store.feature('f'), 'last_dispatched': 'accepted'},
                           lease=lease, mirror=(token, 'bound', 'confirmed target'))
        assert store.feature('f')['last_dispatched'] == 'accepted'
    else:
        store.settle_mirror('f', token, 'confirmed-unsent', 'operator checked target', lease=lease)
    row = store.db.execute('SELECT status, evidence FROM mirror_attempts WHERE token=?', (token,)).fetchone()
    assert tuple(row) == (('bound', 'confirmed target') if combined else
                          ('confirmed-unsent', 'operator checked target'))
    assert not store.db.in_transaction


@pytest.mark.parametrize('method', ['scan', 'finding', 'retire'])
def test_required_owner_cannot_be_none(tmp_path, method):
    store = StateStore(tmp_path / 'state.db')
    before = snapshot(store)
    with pytest.raises(StageBlocked) as exc:
        if method == 'scan':
            store.save_scan('demo', {}, None)
        elif method == 'finding':
            store.save_finding({'project': 'demo'}, None)
        else:
            store.retire_run('j', 'ObsoleteFinding', 'gone', lease=None)
    assert exc.value.code == 'LeaseLost'
    assert snapshot(store) == before


@pytest.mark.parametrize("observation", [False, True])
def test_global_finding_cannot_be_mutated_under_another_project_lease(tmp_path, observation):
    store = StateStore(tmp_path / "state.db")
    first, second = ("autofix:first:scan", "first-owner"), ("autofix:second:scan", "second-owner")
    assert store.claim(*first, 3600) and store.claim(*second, 3600)
    finding = {"project": "second", "fingerprint": "same-global-fingerprint", "observations": 1}
    store.save_finding(finding, second, scan={"source": "second"})
    before = snapshot(store)
    with pytest.raises(StageBlocked) as exc:
        store.save_finding({**finding, "project": "first"}, first,
                           observation=observation, scan={"source": "first"})
    assert exc.value.code == "LeaseLost"
    assert snapshot(store) == before
    store.close()


@pytest.mark.parametrize("job", ["autofix:issue-1", "autofix:issue-1:feedback:" + "a" * 64])
def test_autofix_named_delivery_requires_its_own_lease(tmp_path, job):
    store = StateStore(tmp_path / "state.db")
    key = "autofix:issue-1"
    assert store.claim(key, "owner", 3600)
    before = snapshot(store)
    with pytest.raises(StageBlocked) as exc:
        store.save_delivery(job, {"status": "running"})
    assert exc.value.code == "LeaseActive"
    assert snapshot(store) == before
    store.begin_run(job, "autofix", lease=(key, "owner"))
    store.finish_run(job, "completed", lease=(key, "owner"))
    if job == key:
        store.save_delivery(job, {"status": "running"}, owner="owner")
        assert store.delivery(job)["status"] == "running"
    store.close()


@pytest.mark.parametrize("project", ["org:app", "org:app:issue-3:feedback:embedded", "autofix", ""])
def test_scan_lease_keeps_complete_project_identity(tmp_path, project):
    store = StateStore(tmp_path / "state.db")
    key = f"autofix:{project}:scan"
    wrong = f"autofix:{project.split(':')[0]}:scan" if ":" in project else "autofix:other:scan"
    assert store.claim(key, "owner", 3600)
    assert store.claim(wrong, "other", 3600)
    hunter = f"autofix:{project}:" + "a" * 32 + ":hunter"
    verifier = f"autofix:{project}:" + "a" * 32 + ":" + "b" * 64 + ":verifier"
    for job in (key, hunter, verifier, verifier + ":hunter"):
        assert governing_lease(job) == key
        store.begin_run(job, project, lease=(key, "owner"))
        before = snapshot(store)
        for lease in (None, (wrong, "other")):
            with pytest.raises(StageBlocked):
                store.finish_run(job, "completed", lease=lease)
            assert snapshot(store) == before
    before = snapshot(store)
    for mutation in (lambda lease: store.save_scan(project, {"status": "running"}, lease),
                     lambda lease: store.save_finding({"project": project, "fingerprint": "signal"}, lease)):
        with pytest.raises(StageBlocked) as exc:
            mutation((wrong, "other"))
        assert exc.value.code == "LeaseLost"
        assert snapshot(store) == before
        mutation((key, "owner"))
        before = snapshot(store)
    assert store.autofix_scan(project)["status"] == "running"
    assert store.finding("signal")["project"] == project
    store.close()


@pytest.mark.parametrize("project", ["org:issue-3:feedback:embedded",
    "org:issue-3:feedback:" + "a" * 64, "autofix:issue-3:feedback:embedded"])
def test_embedded_feedback_project_does_not_steal_delivery_lease(tmp_path, project):
    store = StateStore(tmp_path / "state.db")
    parent = project + ":issue-7"
    wrong = project.split(":feedback:")[0]
    assert store.claim(parent, "owner", 3600)
    assert store.claim(wrong, "other", 3600)
    for job in (parent, parent + ":feedback:" + "b" * 64):
        assert governing_lease(job) == parent
        store.begin_run(job, project, lease=(parent, "owner"))
        before = snapshot(store)
        for lease in (None, (wrong, "other")):
            with pytest.raises(StageBlocked):
                store.begin_run(job, project, lease=lease)
            assert snapshot(store) == before
    store.close()


@pytest.mark.parametrize("suffix", ["a", "a" * 63, "a" * 65, "g" * 64, "a" * 64 + ":embedded"])
def test_only_exact_feedback_digest_maps_to_parent(suffix):
    job = "org:issue-3:feedback:" + suffix
    assert governing_lease(job) == job
