"""Retained legacy edits cannot lose their unknown author during a retry."""
import json
import sqlite3
from dataclasses import asdict

import pytest

from conftest import reconcile_manual
from oh_factory.config import FactoryConfig
from oh_factory.coordinator import Coordinator
from oh_factory.errors import StageBlocked
from oh_factory.executors import StageResult
from oh_factory.feedback import Finding
from oh_factory.state import SCHEMA, StateStore
from test_fallback import config


def legacy_database(path, *, already_upgraded=False):
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("ALTER TABLE stages ADD COLUMN input_sha TEXT")
        if already_upgraded:
            db.execute("ALTER TABLE stages ADD COLUMN models TEXT")
        db.execute("INSERT INTO jobs VALUES ('j','demo','task',0)")
        db.execute("INSERT INTO stages (job_id,stage,seq,role,profile,model,status,attempts,updated_at)"
                   " VALUES ('j','implement',0,'implement','primary','primary-model','blocked',1,0)")


@pytest.mark.parametrize('already_upgraded', [False, True])
def test_retry_metadata_preserves_unknown_legacy_contributor(tmp_path, already_upgraded):
    path = tmp_path / 'legacy.db'
    legacy_database(path, already_upgraded=already_upgraded)
    store = StateStore(path)
    store.reconcile_model_identity('j')
    assert store.contributing_models('j', 'implement') == [None]
    store.start_attempt('j', 'implement')
    store.stage_metadata('j', 'implement', {'model': 'new-model'})
    assert store.contributing_models('j', 'implement') == [None, 'new-model']
    assert store.stages('j')[0].attempts == 2
    store.close()
    store = StateStore(path)
    store.reconcile_model_identity('j')
    assert store.contributing_models('j', 'implement') == [None, 'new-model']
    store.close()


@pytest.mark.parametrize('already_upgraded', [False, True])
def test_retained_partial_edits_block_original_author_review(tmp_path, already_upgraded):
    raw = config(tmp_path).model_dump()
    raw['projects']['demo'].update(
        roles={'implement': 'fallback', 'review': 'primary'},
        stages=[{'name': 'implement', 'role': 'implement', 'prompt': '{task}'},
                {'name': 'review', 'role': 'review', 'prompt': '{previous_output}'}])
    cfg = FactoryConfig.model_validate(raw)
    legacy_database(cfg.state_db, already_upgraded=already_upgraded)
    with sqlite3.connect(cfg.state_db) as db:
        db.execute("INSERT INTO stages (job_id,stage,seq,role,profile,model,status,updated_at)"
                   " VALUES ('j','review',1,'review','primary','primary-model','pending',0)")
    partial = tmp_path / 'manual' / 'partial.txt'
    partial.write_text('retained work from the unidentified original author\n')
    calls = []
    def factory(name, profile, env):
        class Executor:
            def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir):
                calls.append(name)
                assert partial.read_text().startswith('retained work')
                return StageResult('retry', 'implementation complete', {}, {'model': model})
        return Executor()
    store = StateStore(cfg.state_db)
    reconcile_manual(cfg, store)
    rows = Coordinator(cfg, store, factory, skip_preflight=True).run_job('demo', 'j', 'task')
    assert calls == ['fallback']
    assert rows[0].status == 'completed' and rows[1].error_code == 'ModelIdentityMissing'
    assert store.contributing_models('j', 'implement') == [None, 'fallback-model']
    assert partial.read_text() == 'retained work from the unidentified original author\n'
    store.close()


def test_fresh_attempt_remains_known_empty_when_another_store_opens(tmp_path):
    path = tmp_path / 'new.db'
    store = StateStore(path)
    store.seed_job('j', 'demo', 'task', [dict(stage='implement', role='implement', profile='primary', model='requested')])
    store.start_attempt('j', 'implement')
    observer = StateStore(path)
    assert observer.contributing_models('j', 'implement') == []
    observer.close()
    store.stage_metadata('j', 'implement', {'model': 'actual-model'})
    assert store.contributing_models('j', 'implement') == ['actual-model']
    store.close()


def test_unproven_legacy_reset_baseline_cannot_erase_unknown_author(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    legacy_database(cfg.state_db)
    with sqlite3.connect(cfg.state_db) as db:
        db.execute("INSERT INTO stage_baselines (job_id,stage,sha) VALUES ('j','implement',?)", ('a'*40,))
    partial = tmp_path / 'manual' / 'partial.txt'
    partial.write_text('keep this work')
    store = StateStore(cfg.state_db)
    def no_reset(*args, **kwargs):
        pytest.fail('An unproven legacy baseline must block before destructive Git commands')
    monkeypatch.setattr('oh_factory.scm.git', no_reset)
    with pytest.raises(StageBlocked) as failure:
        Coordinator(cfg, store, skip_preflight=True)._baseline('j', 'implement', tmp_path, restore=True)
    assert failure.value.code == 'ModelIdentityMissing'
    assert store.contributing_models('j', 'implement') == [None]
    assert partial.read_text() == 'keep this work'
    store.close()


def test_explicit_repair_discards_only_previous_reviewer_contributions(tmp_path):
    path = tmp_path / 'repair.db'
    store = StateStore(path)
    finding = Finding('owner/repo', 7, 'reviewed-sha', 'pr-agent', 'signal-1', 'Defect', 'bot', 42, True)
    key, child = finding.key, f'j:feedback:{finding.key}'
    store.seed_job('j', 'demo', 'task', [dict(stage=name, role=name, profile='primary', model='requested')
                                        for name in ['implementer', 'diff_reviewer']])
    store.seed_job(child, 'demo', json.dumps(asdict(finding)),
                   [dict(stage='diff_reviewer', role='diff_reviewer', profile='primary', model='requested')])
    evidence = {}
    for job, stage, model in [('j', 'implementer', 'author'), ('j', 'diff_reviewer', 'reviewer'),
                              (child, 'diff_reviewer', 'verifier')]:
        store.start_attempt(job, stage)
        store.stage_metadata(job, stage, {'model': model})
        if stage == 'diff_reviewer':
            store.bind_input(job, stage, 'reviewed-sha')
            evidence[job] = store.complete(job, stage, 'VERDICT: APPROVE',
                                           {'input_sha': 'reviewed-sha', 'model': model})
    receipt = {'finding': asdict(finding), 'evidence_id': evidence[child], 'model': 'verifier',
               'verification': 'VERDICT: APPROVE'}
    store.save_delivery('j', {'feedback_pending': key, 'repairs': [], 'repair_limit': 1, 'checks': {},
                              'feedback_receipts': {key: {**receipt, 'status': 'verifying'}}})
    assert store.claim('j', 'owner', 60)
    store.start_repair('j', {'repair': {'receipt': key, 'from_sha': 'reviewed-sha', 'prior_checks': {},
                                      'prior_review_evidence': evidence['j'],
                                      'prior_review_approval': 'VERDICT: APPROVE'},
                             'feedback_receipts': {key: {**receipt, 'status': 'confirmed'}},
                             'repairs': [{'receipt': key}]}, 'owner', expected=store.delivery('j'))
    store.close()
    store = StateStore(path)
    assert store.contributing_models('j', 'implementer') == ['author']
    assert store.contributing_models('j', 'diff_reviewer') == []
    store.start_attempt('j', 'diff_reviewer', lease=('j', 'owner'))
    store.stage_metadata('j', 'diff_reviewer', {'model': 'new-reviewer'}, lease=('j', 'owner'))
    assert store.contributing_models('j', 'diff_reviewer') == ['new-reviewer']
    store.close()


@pytest.mark.parametrize('bound', [False, True])
def test_upgrade_recognizes_old_discarded_review_receipt(tmp_path, bound):
    path = tmp_path / 'repair.db'
    old_discarded_review(path, bound=bound)
    store = StateStore(path)
    store.reconcile_model_identity('j')
    assert store.contributing_models('j', 'implementer') == [None]
    assert store.contributing_models('j', 'diff_reviewer') == []
    store.start_attempt('j', 'diff_reviewer')
    store.stage_metadata('j', 'diff_reviewer', {'model': 'new-reviewer'})
    assert store.contributing_models('j', 'diff_reviewer') == ['new-reviewer']
    store.close()


def old_discarded_review(path, *, bound=False, change=None):
    # Exact old repair state: the review output was invalidated, author work retained.
    store = StateStore(path)
    store.seed_job('j', 'demo', 'task', [dict(stage=name, role=name, profile='p', model='requested')
                                        for name in ['implementer', 'diff_reviewer']])
    data = {'repair': {'receipt': 'r', 'prior_review_evidence': 'j:diff_reviewer:1'},
            'repairs': [{'receipt': 'r'}], 'feedback_receipts': {'r': {'status': 'confirmed'}},
            'checks': {'status': 'passed', 'sha': 'a'*40}}
    with store.db:
        store.db.execute("UPDATE stages SET attempts=1, model=NULL, models=NULL, identity_version=0")
        store.db.execute("UPDATE stages SET input_sha=? WHERE stage='diff_reviewer'",
                         ('a'*40 if bound else None,))
        if change:
            change(store.db, data)
    store.save_delivery('j', data)
    store.close()


@pytest.mark.parametrize('case', ['unconfirmed', 'receipt', 'evidence', 'sha', 'running', 'output', 'invalid_json'])
def test_upgrade_keeps_ambiguous_review_authorship_unknown(tmp_path, case):
    path = tmp_path / 'ambiguous.db'
    def change(db, data):
        if case == 'unconfirmed':
            data['feedback_receipts']['r']['status'] = 'pending'
        elif case == 'receipt':
            data['repairs'][-1]['receipt'] = 'different'
        elif case == 'evidence':
            data['repair']['prior_review_evidence'] = 'j:diff_reviewer:2'
        elif case == 'sha':
            data['checks']['sha'] = 'b'*40
        elif case == 'running':
            db.execute("UPDATE stages SET status='running' WHERE stage='diff_reviewer'")
        elif case == 'output':
            db.execute("UPDATE stages SET output='retained output' WHERE stage='diff_reviewer'")
    old_discarded_review(path, bound=True, change=change)
    if case == 'invalid_json':
        with sqlite3.connect(path) as db:
            db.execute("UPDATE deliveries SET data='{}'")
    store = StateStore(path)
    store.reconcile_model_identity('j')
    assert store.contributing_models('j', 'implementer') == [None]
    assert store.contributing_models('j', 'diff_reviewer') == [None]
    store.close()
