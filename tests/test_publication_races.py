"""Late writes and ambiguous initial-repair admission preserve accepted work."""
from contextlib import contextmanager
import sqlite3

import pytest

from oh_factory.delivery import Delivery
from oh_factory.errors import StateReconciliationError
from oh_factory.scm import git
from test_delivery import delivery, submit  # noqa: F401
from test_feedback import restart
from test_gate_drain import JOB, arrive, evidence, writes
from test_initial_repair import initial, reopen  # noqa: F401
from test_publication_completion import refused_after_review
from test_watchdog_status import handoff  # noqa: F401


@pytest.mark.parametrize('repairing', [False, True])
def test_saved_commit_retry_never_stages_a_late_file(handoff, monkeypatch, repairing):
    env = handoff
    if repairing:
        arrive(env, 'after-verifier')
    workspace = refused_after_review(env, monkeypatch,
        lambda ws: (ws / 'late.txt').write_text('original refusal\n'), repairing=repairing)
    (workspace / 'late.txt').unlink()
    env = restart(env)
    before = (git(workspace, 'rev-parse', 'HEAD'), (workspace / '.git/index').read_bytes())
    saved, calls, published = evidence(env), list(env[3].calls), writes(env)
    marked, clean = Delivery._marked_git, Delivery._clean
    active, added = [], []

    @contextmanager
    def window(self, data, lease, operation, **kwargs):
        with marked(self, data, lease, operation, **kwargs):
            if operation == 'post-author':
                active.append(True)
            try:
                yield
            finally:
                if operation == 'post-author':
                    active.pop()

    def late(self, ws):
        result = clean(self, ws)
        if active and not added:
            (workspace / 'late.txt').write_text('arrived after the first clean check\n')
            added.append(True)
        return result

    monkeypatch.setattr(Delivery, '_marked_git', window)
    monkeypatch.setattr(Delivery, '_clean', late)
    assert submit(env)['error_code'] == 'DirtyWorkspace'
    assert added and (workspace / 'late.txt').read_text() == 'arrived after the first clean check\n'
    assert (git(workspace, 'rev-parse', 'HEAD'), (workspace / '.git/index').read_bytes()) == before
    assert evidence(env)[0] == saved[0] and env[3].calls == calls and writes(env) == published


def test_initial_repair_lost_reply_and_failed_reload_keep_the_round(initial, monkeypatch):
    env = initial[0]
    store, agents = env[1], env[3]
    agents.replies['plan_reviewer'] = 'The acceptance case is missing.\nVERDICT: REJECT'
    admit, read, armed = store.start_initial_repair, store.delivery, []

    def committed(*args, **kwargs):
        admit(*args, **kwargs)
        armed.append(True)
        raise sqlite3.OperationalError('lost admission acknowledgement')

    def unavailable(*args, **kwargs):
        if armed:
            armed.clear()
            raise sqlite3.OperationalError('reload unavailable')
        return read(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, 'start_initial_repair', committed)
        patch.setattr(store, 'delivery', unavailable)
        with pytest.raises(StateReconciliationError, match='initial repair'):
            submit(env)
    env = reopen(initial)
    saved = env[1].delivery(JOB)['initial_repair']['receipts']
    assert len(saved) == 1 and saved[0]['stage'] == 'plan_reviewer'
    env[3].replies['plan_reviewer'] = 'VERDICT: APPROVE'
    assert submit(env)['status'] == 'dry-run'
    assert env[1].delivery(JOB)['initial_repair']['receipts'] == saved
    env[1].close()
