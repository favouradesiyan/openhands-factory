"""Polling must distinguish provider failures from an empty or busy queue."""

from dataclasses import replace

import pytest

from oh_factory.delivery import Delivery
from oh_factory.errors import StageBlocked
from test_delivery import delivery, enable, submit


@pytest.mark.parametrize('code', ['SCMAuthRequired', 'SCMFailed', 'GitFailed', 'DependencyUnavailable'])
def test_intake_failure_is_reported_without_creating_a_job(delivery, monkeypatch, code):
    _, store, scm, agents, coordinator = delivery
    def unavailable(number):
        raise StageBlocked('check configured repository access', code)
    monkeypatch.setattr(scm, 'get_issue', unavailable)
    before = list(store.db.iterdump())
    with pytest.raises(StageBlocked, match='issue #3: check configured repository access') as error:
        coordinator.tick('demo', scm)
    assert error.value.code == code
    assert list(store.db.iterdump()) == before
    assert agents.calls == []


def add_second_issue(scm):
    scm.issues[4] = replace(scm.issues[3], number=4, url='https://github.com/owner/repo/issues/4')


def fail_first_issue(monkeypatch, scm):
    original = scm.get_issue
    def lookup(number):
        if number == 3:
            raise StageBlocked('check repository access', 'SCMAuthRequired')
        return original(number)
    monkeypatch.setattr(scm, 'get_issue', lookup)


def test_later_eligible_issue_can_progress_after_intake_failure(delivery, monkeypatch):
    _, store, scm, _, coordinator = delivery
    add_second_issue(scm)
    fail_first_issue(monkeypatch, scm)
    result = coordinator.tick('demo', scm)
    assert result['job_id'] == 'demo:issue-4'
    assert result['status'] == 'dry-run'
    assert store.delivery('demo:issue-3') is None


def test_busy_later_issue_does_not_hide_intake_failure(delivery, monkeypatch):
    _, store, scm, agents, coordinator = delivery
    add_second_issue(scm)
    fail_first_issue(monkeypatch, scm)
    assert store.claim('demo:issue-4', 'other-worker', 60)
    with pytest.raises(StageBlocked) as error:
        coordinator.tick('demo', scm)
    assert error.value.code == 'SCMAuthRequired'
    assert store.owns('demo:issue-4', 'other-worker')
    assert agents.calls == []


def test_revoked_issue_remains_an_idle_poll(delivery, monkeypatch):
    _, store, scm, agents, coordinator = delivery
    monkeypatch.setattr(scm, 'get_issue', lambda number: replace(scm.issues[number], labels=()))
    assert coordinator.tick('demo', scm) is None
    assert store.delivery('demo:issue-3') is None
    assert agents.calls == []


def test_unchanged_published_result_does_not_hide_feedback_failure(delivery, monkeypatch):
    _, _, scm, _, coordinator = delivery
    enable(delivery)
    result = submit(delivery)
    assert result['status'] == 'published'
    def unavailable(*args):
        raise StageBlocked('feedback service unavailable', 'SCMFailed')
    monkeypatch.setattr(scm, 'feedback', unavailable)
    monkeypatch.setattr(Delivery, 'submit', lambda *args, **kwargs: dict(result))
    with pytest.raises(StageBlocked, match='issue #3: feedback service unavailable') as error:
        coordinator.tick('demo', scm)
    assert error.value.code == 'SCMFailed'


def test_repair_reservation_is_released_when_submit_raises(delivery, monkeypatch):
    _, store, scm, _, coordinator = delivery
    store.save_delivery('demo:issue-3', {'status': 'blocked'})
    monkeypatch.setattr(Delivery, 'can_resume_repair', lambda *args: True)
    monkeypatch.setattr(Delivery, '_intake', lambda *args: (scm.issues[3], None))
    def reserve(self, number, feature):
        assert store.claim('demo:issue-3', 'reserved', 60)
        store.save_delivery('demo:issue-3', {'status': 'blocked', 'repairs': [{}]}, owner='reserved')
        return 'demo:issue-3', 'reserved'
    monkeypatch.setattr(Delivery, '_reserve', reserve)
    def unavailable(*args, **kwargs):
        raise StageBlocked('repository unavailable', 'SCMFailed')
    monkeypatch.setattr(Delivery, 'submit', unavailable)
    with pytest.raises(StageBlocked) as error:
        coordinator.tick('demo', scm)
    assert error.value.code == 'SCMFailed'
    assert not store.owns('demo:issue-3', 'reserved')
