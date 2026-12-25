"""Real surviving Git/filter controls inside the publication gate. No live SCM or model."""
import os
import signal
import sqlite3
import subprocess
from pathlib import Path

import pytest

from conftest import reconcile_delivery
from test_delivery import delivery, enable, submit  # noqa: F401
from test_feedback import publish, restart
from test_git_drain import DRAIN, JOB, running
from test_source_check import durable, enrol
from test_source_continuation import kept
from test_source_process import live_filter, prepare, wait_for


@pytest.mark.parametrize('position,victim,skip', [
    ('final-review', 'coordinator', 0),
    ('push-guard', 'git', 2),
    ('feedback-entry', 'coordinator', 0),
])
def test_gate_surviving_filter_needs_drain(delivery, monkeypatch, tmp_path, position, victim, skip):
    env = enrol(delivery)
    enable(env)
    if position == 'feedback-entry':
        publish(env)
    else:
        prepare(env, monkeypatch, 1)
    calls = list(env[3].calls)
    counts = env[2].pushes, env[2].creates, env[2].updates
    with live_filter(env, tmp_path, method='_check_gate', operation='delivery-gate', skip=skip) as (
            child, git_pid, filter_pid, before, stopped, status):
        assert all(row['status'] == 'completed' for row in before[1])
        if position == 'push-guard':
            assert before[0]['publication_intent']['sha'] == before[0]['reviewed_sha']
        elif position == 'feedback-entry':
            assert before[0]['draft_number'] and not before[0].get('publication_intent')
        else:
            assert not before[0].get('reviewed_sha') and not before[0].get('publication_intent')
        os.kill(child if victim == 'coordinator' else git_pid, signal.SIGKILL)
        wait_for(stopped)
        assert running(filter_pid)
        if victim == 'coordinator':
            assert running(git_pid)
            with sqlite3.connect(env[0].state_db) as db:
                db.execute('UPDATE leases SET expires=0 WHERE job_id=?', (JOB,))
        else:
            assert not running(git_pid)
            assert (tmp_path / 'writes').read_text() == 'GitFailed\n'
        workspace = Path(before[0]['workspace'])
        env = restart(env)
        with monkeypatch.context() as patch:
            run = subprocess.run

            def watch(command, *args, **kw):
                if command[0] == "git" and Path(kw.get("cwd") or ".") == workspace:
                    pytest.fail(f"successor ran {command}")
                return run(command, *args, **kw)
            patch.setattr(subprocess, "run", watch)
            assert env[-1].tick('demo', env[2])['error_code'] == DRAIN
            assert submit(env)['error_code'] == DRAIN
        assert running(filter_pid) and not (workspace / 'late.txt').exists()
        assert env[3].calls == calls
        assert counts == (env[2].pushes, env[2].creates, env[2].updates)
        assert durable(env)[0]['git_timeout'] == before[0]['git_timeout']
    assert status == [-signal.SIGKILL if victim == 'coordinator' else 0]
    assert not running(git_pid) and not running(filter_pid)
    late = (workspace / 'late.txt').rename(tmp_path / 'preserved-late.txt')
    assert late.read_text() == 'late write'
    (workspace / '.git/index.lock').unlink(missing_ok=True)
    reconcile_delivery(env)
    assert durable(env)[1:] == before[1:]
    result = submit(env)
    assert result['status'] == 'published', result
    assert env[3].calls == calls
    kept(before, durable(env))
    assert result['recoveries'][-1]['git_timeout'] == before[0]['git_timeout']
    assert env[2].updates == counts[2]
    assert (env[2].pushes, env[2].creates) == ((counts[0], counts[1]) if position == 'feedback-entry' else (1, 1))
    env[1].close()
