"""Archival changes presentation, not the retained execution result."""

import sqlite3
import json
from urllib.parse import quote

import pytest

from oh_factory.errors import ConfigError
from oh_factory.run_archive import archive_run
from test_dashboard import dashboard, seed


RESOLUTION = 'https://github.com/example/project/pull/36'


def contents(store):
    tables = [r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
              if r[0] != 'run_archives']
    return {t: store.db.execute(f'SELECT * FROM "{t}"').fetchall() for t in tables}


def test_archiving_preserves_history_and_restart_reappears(dashboard):
    dash, store = dashboard
    seed(store)
    store.block_run('fixture', 'implement', 'ReviewRejected', 'original finding')
    before = contents(store)
    archive_run(dash.path, 'fixture', RESOLUTION, 'Fixed in replacement work')
    assert contents(store) == before
    run = dash.snapshot('fixture')[0]
    assert run['archived'] is True
    assert run['status'] == 'blocked'
    assert run['error_code'] == 'ReviewRejected'
    assert run['archive']['resolved_by'] == RESOLUTION
    assert run['stages'][0]['error'] == 'original finding'
    store.begin_run('fixture', 'demo')
    assert dash.snapshot('fixture')[0]['archived'] is False


@pytest.mark.parametrize('active', ['run', 'stage', 'lease'])
def test_active_runs_cannot_be_hidden(dashboard, active):
    dash, store = dashboard
    seed(store)
    store.block_run('fixture', 'implement', 'ReviewRejected', 'finding')
    with store.db:
        if active == 'run':
            store.db.execute("UPDATE runs SET status='running'")
        elif active == 'stage':
            store.db.execute("UPDATE stages SET status='running'")
        else:
            store.db.execute("INSERT INTO leases VALUES ('fixture','live-owner',9999999999)")
    before = contents(store)
    with pytest.raises(ConfigError, match='active run'):
        archive_run(dash.path, 'fixture', RESOLUTION, 'resolved')
    assert contents(store) == before
    assert not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='run_archives'").fetchone()


@pytest.mark.parametrize('url', ['javascript:alert(1)', 'https://token@example.com/pull/1', 'https://[invalid'])
def test_archive_url_validation(dashboard, url):
    dash, store = dashboard
    with pytest.raises(ConfigError):
        archive_run(dash.path, 'fixture', url, 'resolved')


def test_missing_database_is_not_created(tmp_path):
    path = tmp_path / 'missing.db'
    with pytest.raises(sqlite3.OperationalError):
        archive_run(path, 'fixture', RESOLUTION, 'resolved')
    assert not path.exists()


def test_dashboard_reads_old_schema_without_archival_migration(dashboard):
    dash, store = dashboard
    seed(store)
    before = contents(store)
    assert dash.snapshot()[0]['archived'] is False
    assert contents(store) == before
    assert not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='run_archives'").fetchone()


@pytest.mark.parametrize('archived', [False, True])
def test_archive_flag_stays_boolean_when_secret_matches_its_value(dashboard, archived):
    dash, store = dashboard
    seed(store)
    secret = json.dumps(archived)
    store.capture_environment({'SERVICE_SECRET': secret})
    store.block_run('fixture', 'implement', 'ReviewRejected', secret)
    if archived:
        archive_run(dash.path, 'fixture', RESOLUTION, 'replacement work')
    before = contents(store)
    for runs in (dash.snapshot(), dash.snapshot('fixture')):
        assert runs[0]['archived'] is archived
        assert runs[0]['error'] == '[REDACTED]'
    assert contents(store) == before


def test_claimed_run_reappears_before_begin_run(dashboard):
    dash, store = dashboard
    seed(store)
    store.block_run('fixture', 'implement', 'ReviewRejected', 'finding')
    archive_run(dash.path, 'fixture', RESOLUTION, 'resolved')
    assert dash.snapshot()[0]['archived'] is True
    with store.db:
        store.db.execute("INSERT INTO leases VALUES ('fixture','new-owner',9999999999)")
    assert dash.snapshot()[0]['archived'] is False


@pytest.mark.parametrize('location', ['path', 'query'])
def test_resolution_does_not_expose_encoded_credentials(dashboard, location):
    dash, store = dashboard
    seed(store)
    store.block_run('fixture', 'implement', 'ReviewRejected', 'finding')
    secret = 'private/account/key'
    encoded = quote(secret, safe='')
    store.capture_environment({'API_KEY': secret})
    url = RESOLUTION + ('/' if location == 'path' else '?proof=') + encoded
    archive_run(dash.path, 'fixture', url, 'replacement work')
    for runs in (dash.snapshot(), dash.snapshot('fixture')):
        assert runs[0]['archive']['resolved_by'] is None
        assert encoded not in json.dumps(runs)
