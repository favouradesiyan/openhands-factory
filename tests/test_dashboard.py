"""Credential-free read-only HTTP, lifecycle, SDK tails and privacy checks."""

import hashlib
import json
import os
import socket
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import pytest
from openhands.sdk import Message, TextContent
from openhands.sdk.conversation import event_store
from openhands.sdk.conversation.conversation_stats import ConversationStats
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.event import MessageEvent
from openhands.sdk.io import LocalFileStore
from openhands.sdk.llm.utils.metrics import Metrics

import oh_factory.dashboard as dashboard_module
import oh_factory.redaction as redaction_module
from oh_factory.config import RoleAssignment, load_config
from oh_factory.coordinator import Coordinator
from oh_factory.dashboard import Dashboard, Notifications, make_server, notify_macos
from oh_factory.errors import ConfigError, StageBlocked
from oh_factory.executors import ApiExecutor
from oh_factory.redaction import JSON_OMITTED, Redactor
from oh_factory.state import StateStore

from conftest import StubConversation, reconcile_manual
from test_mixed_run import _factory
from test_delivery import delivery


@pytest.fixture
def dashboard(mixed_config, monkeypatch):
    # Keep ambient single-character OS values from obscuring fixture identifiers.
    monkeypatch.setattr('oh_factory.dashboard.os.environ', {
        'CODEX_HOME': str(mixed_config.parent / 'no-codex-login'),
        'CLAUDE_CONFIG_DIR': str(mixed_config.parent / 'no-claude-login')})
    monkeypatch.setattr('oh_factory.auth.claude_keychain_login', lambda: False)
    cfg = load_config(mixed_config)
    store = StateStore(cfg.state_db)
    yield Dashboard(cfg, cfg.state_db, stale_after=60), store
    store.close()


def seed(store, job='fixture'):
    store.begin_run(job, 'demo')
    store.seed_job(job, 'demo', 'a brief', [{'stage': 'implement', 'role': 'implement',
                                          'profile': 'codex', 'model': 'fake-default'}])
    store.start_attempt(job, 'implement')


@contextmanager
def http(dashboard):
    server = make_server(dashboard, port=0, notifications=False)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}'
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def get(url):
    with urlopen(url, timeout=10) as response:
        return json.load(response)


def disk_snapshot(path):
    return {str(p.relative_to(path)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in path.rglob('*') if p.is_file()}


@pytest.mark.parametrize('override, expected', [
    (None, ['backup', 'last']), ([], []), (['last', 'backup'], ['last', 'backup']),
])
def test_agents_expose_effective_fallback_order(dashboard, monkeypatch, override, expected):
    dash, store = dashboard
    profile = dash.config.profiles['codex']
    dash.config.profiles = {
        'primary': profile.model_copy(update={'model': 'author-model', 'fallback': ['backup']}),
        'backup': profile.model_copy(update={'model': 'private-model', 'fallback': ['last']}),
        'last': profile.model_copy(update={'model': 'last-model', 'fallback': []}),
    }
    dash.config.projects['demo'].roles = {
        'implement': RoleAssignment(profile='primary', model='role-model', fallback=override)}
    def check(name, profile):
        if name == 'backup':
            raise StageBlocked('private-model', 'ACPAuthRequired')
    monkeypatch.setattr(dashboard_module, 'check_profile', check)
    store.capture_environment({'VALUE_ONE': 'true', 'VALUE_TWO': 'false',
                               'MODEL_SECRET': 'private-model'})
    before = disk_snapshot(dash.path.parent)
    result = dash.agents()
    role = result['projects']['demo']['implement']
    assert role['model'] == 'role-model'
    assert [p['profile'] for p in role['fallbacks']] == expected
    assert all(p['model'] == ('[REDACTED]' if p['profile'] == 'backup' else 'last-model')
               for p in role['fallbacks'])
    assert [p['ready'] for p in result['profiles']] == [True, False, True]
    assert all(type(p['ready']) is bool for p in result['profiles'])
    assert result['profiles'][1]['error'] == '[REDACTED]'
    assert disk_snapshot(dash.path.parent) == before


def test_http_refresh_read_only_and_static_bundle(dashboard):
    dash, store = dashboard
    seed(store)
    with http(dash) as base:
        before = disk_snapshot(dash.path.parent)
        assert get(base + '/api/runs')[0]['status'] == 'running'
        detail = get(base + '/api/run?id=fixture')
        assert detail['stages'][0]['model'] is None  # no executor-reported identity yet
        assert detail['elapsed_seconds'] >= 0
        assert detail['stages'][0]['duration_seconds'] >= 0
        assert detail['stages'][0]['events'][0]['event'] == 'started'
        for path in ('/', '/app.js', '/style.css', '/api/agents'):
            with urlopen(base + path) as response:
                assert response.status == 200
                assert "frame-ancestors 'none'" in response.headers['Content-Security-Policy']
        with urlopen(Request(base + '/api/runs', method='HEAD')) as response:
            assert response.read() == b''
        for method in ('POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'TRACE'):
            with pytest.raises(HTTPError) as error:
                urlopen(Request(base + '/api/runs', method=method, data=b'{}'))
            assert error.value.code in (405, 501)
        for path in ('/state.db', '/../state.db', '/api/run?id=missing', '/api/log?id=x&stage=y'):
            with pytest.raises(HTTPError) as error:
                urlopen(base + path)
            assert error.value.code == 404
        with pytest.raises(HTTPError) as error:
            urlopen(Request(base + '/', headers={'Host': 'attacker.example'}))
        assert error.value.code == 403
        assert disk_snapshot(dash.path.parent) == before
        store.block('fixture', 'implement', 'ACPAuthRequired', 'Run codex login and retry')
        store.finish_run('fixture', 'blocked', 'ACPAuthRequired', 'Run codex login and retry')
        detail = get(base + '/api/run?id=fixture')
        assert detail['status'] == 'blocked'
        assert detail['error_code'] == 'ACPAuthRequired'
        assert 'codex login' in detail['error']
        assert [e['event'] for e in detail['stages'][0]['events']] == ['started', 'blocked']


def test_loopback_bind_and_explicit_override(dashboard):
    dash, _ = dashboard
    with pytest.raises(ConfigError, match='allow-remote'):
        make_server(dash, '0.0.0.0', port=0)
    with pytest.raises(ConfigError):
        make_server(dash, 'external.example', port=0)
    for host, remote in [('127.0.0.1', False), ('localhost', False), ('0.0.0.0', True)]:
        server = make_server(dash, host, 0, remote, notifications=False)
        server.server_close()
    for value in (0, -1, float('nan'), float('inf')):
        with pytest.raises(ConfigError):
            Dashboard(dash.config, dash.path, stale_after=value)
    with pytest.raises(ConfigError):
        make_server(dash, port=-1)


def test_idle_connection_does_not_block_requests_or_notifications(dashboard, monkeypatch):
    dash, store = dashboard
    seed(store)
    server = make_server(dash, port=0)
    accepted, polled = threading.Event(), threading.Event()
    setup = server.RequestHandlerClass.setup

    def mark_accepted(handler):
        setup(handler)
        accepted.set()

    monkeypatch.setattr(server.RequestHandlerClass, 'setup', mark_accepted)
    monkeypatch.setattr(server.notifier, 'poll', polled.set)
    server.next_poll = float('inf')
    worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    worker.start()
    try:
        with socket.create_connection(server.server_address, timeout=2):
            assert accepted.wait(2)
            server.next_poll = 0
            with urlopen(f'http://127.0.0.1:{server.server_port}/api/runs', timeout=2) as response:
                assert json.load(response)[0]['status'] == 'running'
            assert polled.wait(2)
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def event_log(dash, store, text='stage is working'):
    cid = uuid.uuid4()
    store.record_conversation('fixture', 'implement', str(cid))
    root = dash.path.parent / 'conversations' / cid.hex
    log = EventLog(LocalFileStore(str(root)))
    log.append(MessageEvent(source='agent', llm_message=Message(
        role='assistant', content=[TextContent(text=text)])))
    return root, log


def test_sdk_tail_damaged_files_order_refresh_and_no_writes(dashboard):
    dash, store = dashboard
    seed(store)
    root, log = event_log(dash, store)
    (root / 'events' / f'event-00001-{uuid.uuid4()}.json').write_text('damaged')
    before = disk_snapshot(root)
    tail = dash.tail('fixture', 'implement')
    assert tail['available']
    assert 'stage is working' in tail['events'][0]['text']
    assert 'UnreadableEventFile' in tail['events'][1]['text']
    assert disk_snapshot(root) == before
    # A newly appended SDK event appears without restarting the dashboard.
    log = EventLog(LocalFileStore(str(root)))
    log.append(MessageEvent(source='agent', llm_message=Message(
        role='assistant', content=[TextContent(text='new activity')])))
    assert 'new activity' in dash.tail('fixture', 'implement')['events'][-1]['text']


def test_log_paths_and_symlinks_cannot_read_arbitrary_files(dashboard, tmp_path):
    dash, store = dashboard
    seed(store)
    root, _ = event_log(dash, store)
    store.db.execute('UPDATE stages SET log_path=?', (str(tmp_path),))
    store.db.commit()
    assert dash.tail('fixture', 'implement')['state'] == 'unsafe'
    store.db.execute('UPDATE stages SET log_path=NULL')
    store.db.commit()
    (root / 'events' / 'leak.json').symlink_to(dash.path)
    assert dash.tail('fixture', 'implement')['state'] == 'unsafe'
    (root / 'events' / 'leak.json').unlink()
    (root / 'events').rename(root / 'original-events')
    (root / 'events').symlink_to(root / 'original-events', target_is_directory=True)
    assert dash.tail('fixture', 'implement')['state'] == 'unsafe'


def test_redaction_across_errors_output_evidence_and_logs_with_different_env(dashboard, monkeypatch):
    dash, store = dashboard
    seed(store)
    secrets = ['tiny42', 'opaque-value-from-scheduler', 'z9', 'url-password']
    store.capture_environment({'SERVICE_TOKEN': secrets[0], 'UNRECOGNIZED': secrets[1],
                               'TINY_SECRET': secrets[2]})
    monkeypatch.setitem(os.environ, 'ANOTHER_OPAQUE_NAME', 'only-in-server')
    text = ' '.join(secrets[:3]) + ' https://user:url-password@host.invalid/path only-in-server'
    event_log(dash, store, text)
    store.complete('fixture', 'implement', text, {'evidence': text})
    store.block('fixture', 'implement', 'TestError', text)
    store.finish_run('fixture', 'blocked', 'TestError', text)
    with http(dash) as base:
        responses = [get(base + path) for path in (
            '/api/runs', '/api/run?id=fixture', '/api/log?id=fixture&stage=implement', '/api/agents')]
        encoded = json.dumps(responses)
        assert all(secret not in encoded for secret in secrets + ['only-in-server'])
        assert '[REDACTED]' in encoded
        assert Redactor(environments=[{'K': 'q'}]).text('q') == '[REDACTED]'
        assert 'SERVICE_TOKEN=tiny42' not in Redactor().text('SERVICE_TOKEN=tiny42')
        assert 'url-password' not in Redactor().text('https://u:url-password@host.invalid')
    registry = [tuple(r) for r in store.db.execute('SELECT * FROM redactions')]
    assert all(secret not in str(registry) for secret in secrets)


@pytest.mark.parametrize('secret', ['918273645', '918273.645', 'true', 'null'])
def test_parsed_secret_scalars_are_redacted_without_changing_public_types(secret):
    redactor = Redactor(environments=[{'SERVICE_PIN': secret}])
    payload = {'result': [json.loads(secret)], 'public': [17, 0.25, False, 'activity']}
    expected = {'result': ['[REDACTED]'], 'public': payload['public']}
    assert redactor.clean(payload) == expected
    assert json.loads(redactor.clean(json.dumps(payload))) == expected
    assert redactor.clean(json.loads(secret)) == '[REDACTED]'


@pytest.mark.parametrize('secret', [
    '{"private_key": "fixture-secret"}',
    '["fixture-secret", "second-credential"]',
])
def test_json_valued_environment_secrets_are_matched_before_decoding(secret):
    redactor = Redactor(environments=[{'SERVICE_CREDENTIALS': secret}])
    assert redactor.clean(secret) == '[REDACTED]'
    assert redactor.clean({'result': secret}) == {'result': '[REDACTED]'}
    assert json.loads(redactor.clean(json.dumps({'result': secret}))) == {'result': '[REDACTED]'}


@pytest.mark.parametrize('secret', [
    '{"private_key": "fixture-secret"}',
    '["fixture-secret", "second-credential"]',
    '{"private_key":"fixture-secret"}',
    '{ "z": "fixture-secret", "a": {"y": "second-credential", "b": 17} }',
    '[ "fixture-secret", {"z": "second-credential", "a": 17} ]',
])
def test_embedded_json_credentials_are_redacted_before_decoding(secret):
    redactor = Redactor(environments=[{'OPAQUE_SETTING': secret}])
    payload = {'result': json.loads(secret), 'public': 'activity'}
    expected = {'result': '[REDACTED]', 'public': 'activity'}
    for options in ({}, {'sort_keys': True, 'indent': 2},
                    {'sort_keys': True, 'separators': (',', ':')}):
        assert json.loads(redactor.clean(json.dumps(payload, **options))) == expected
        assert redactor.clean(json.dumps(payload['result'], **options)) == '[REDACTED]'
        for clean in (redactor.text, redactor.clean):
            message = clean('FixtureBlocked: ' + json.dumps(payload, **options))
            assert 'fixture-secret' not in message
            assert 'second-credential' not in message
            assert 'activity' in message
    assert redactor.clean(payload['result']) == '[REDACTED]'
    assert redactor.clean(payload) == expected


def test_structured_credentials_still_match_legacy_fingerprints():
    secret = '{"opaque": "fixture-secret"}'
    redactor = Redactor(hashes=[(len(secret), hashlib.sha256(secret.encode()).hexdigest())])
    assert redactor.clean({'result': json.loads(secret)}) == {'result': '[REDACTED]'}


@pytest.mark.parametrize('secret', [
    '{"private_key":"fixture-secret"}',
    '{"opaque":"fixture-secret"}',
    '["fixture-secret", "second-credential"]',
])
@pytest.mark.parametrize('depth', [1, 3])
def test_prefixed_messages_recursively_redact_json_strings(secret, depth):
    redactor = Redactor(environments=[{'SERVICE_CREDENTIALS': secret}])
    encoded = json.dumps(json.loads(secret))
    for _ in range(depth):
        encoded = json.dumps({'result': encoded, 'public': 'activity'})
    message = 'Request failed: ' + encoded + ' retry later'
    for clean in (redactor.text, redactor.clean):
        result = clean(message)
        assert 'fixture-secret' not in result
        assert 'second-credential' not in result
        assert '[REDACTED]' in result
        assert result.startswith('Request failed: ')
        assert result.endswith(' retry later')
        assert 'activity' in result


@pytest.mark.parametrize('field', ['accessToken', 'refreshToken', 'idToken'])
def test_native_login_token_fields_are_redacted_without_environment(field):
    redactor = Redactor()
    payload = {'claudeAiOauth': {field: 'fixture-login-credential'},
               'tokens': {'prompt_tokens': 17, 'completion_tokens': 8}, 'public': 'activity'}
    expected = {**payload, 'claudeAiOauth': {field: '[REDACTED]'}}
    assert redactor.clean(payload) == expected
    assert json.loads(redactor.clean(json.dumps(payload))) == expected
    for text in (json.dumps(payload), 'Request failed: ' + json.dumps(payload),
                 json.dumps({'result': json.dumps(payload)}),
                 f'{field}=fixture-login-credential public activity'):
        assert 'fixture-login-credential' not in redactor.text(text)
        assert 'activity' in redactor.text(text)


@pytest.mark.parametrize('case', ['environment-private', 'environment-opaque', 'native-json', 'native-text'])
def test_prefixed_json_and_native_login_credentials_are_redacted_across_api(dashboard, case):
    dash, store = dashboard
    seed(store)
    secrets = ['fixture-secret', 'fixture-access-credential', 'fixture-refresh-credential']
    if case.startswith('environment'):
        key = 'private_key' if case == 'environment-private' else 'opaque'
        secret = json.dumps({key: secrets[0]}, separators=(',', ':'))
        store.capture_environment({'SERVICE_CREDENTIALS': secret})
        payload = {'result': json.dumps(json.loads(secret)), 'public': 'activity'}
    else:
        payload = {'claudeAiOauth': {'accessToken': secrets[1], 'refreshToken': secrets[2]},
                   'public': 'activity'}
    text = 'Request failed: ' + json.dumps(payload)
    if case == 'native-text':
        text = f'accessToken={secrets[1]} refreshToken={secrets[2]} public activity'
    event_log(dash, store, text)
    store.complete('fixture', 'implement', text, {'message': text, 'result': payload})
    store.block('fixture', 'implement', 'FixtureBlocked', text)
    store.finish_run('fixture', 'blocked', 'FixtureBlocked', text)
    with http(dash) as base:
        for path in ('/api/runs', '/api/run?id=fixture', '/api/log?id=fixture&stage=implement'):
            encoded = json.dumps(get(base + path))
            assert all(secret not in encoded for secret in secrets)
            assert '[REDACTED]' in encoded
            assert 'activity' in encoded


@pytest.mark.parametrize('secret', [
    '{"private_key": "fixture-secret"}',
    '["fixture-secret", "second-credential"]',
    '{"private_key":"fixture-secret"}',
    '{ "z": "fixture-secret", "a": {"y": "second-credential", "b": 17} }',
    '[ "fixture-secret", {"z": "second-credential", "a": 17} ]',
])
@pytest.mark.parametrize('options', [{}, {'sort_keys': True, 'indent': 2}])
def test_nested_json_environment_secrets_are_redacted_across_api(dashboard, secret, options):
    dash, store = dashboard
    seed(store)
    store.capture_environment({'OPAQUE_SETTING': secret})
    payload = {'result': json.loads(secret), 'public': 'activity'}
    text = json.dumps(payload, **options)
    event_log(dash, store, text)
    store.complete('fixture', 'implement', text, payload)
    store.block('fixture', 'implement', 'FixtureBlocked', text)
    store.finish_run('fixture', 'blocked', 'FixtureBlocked', text)
    with http(dash) as base:
        for path in ('/api/runs', '/api/run?id=fixture', '/api/log?id=fixture&stage=implement'):
            response = get(base + path)
            encoded = json.dumps(response)
            assert 'fixture-secret' not in encoded
            assert 'second-credential' not in encoded
            assert '[REDACTED]' in encoded
            assert 'activity' in encoded
            if path.startswith('/api/run?'):
                stage = response['stages'][0]
                expected = {'result': '[REDACTED]', 'public': 'activity'}
                assert json.loads(stage['output']) == json.loads(stage['error']) == expected
                assert json.loads(stage['attempt_history'][0]['detail']) == {
                    **expected, 'output_sha256': hashlib.sha256(text.encode()).hexdigest()}
                assert json.loads(stage['events'][-1]['data']['error']) == expected


def test_json_valued_environment_secret_is_redacted_across_api(dashboard):
    dash, store = dashboard
    seed(store)
    secret = '{"private_key": "fixture-secret"}'
    store.capture_environment({'SERVICE_CREDENTIALS': secret})
    event_log(dash, store, secret)
    store.complete('fixture', 'implement', secret, {'result': secret})
    store.block('fixture', 'implement', 'FixtureBlocked', secret)
    store.finish_run('fixture', 'blocked', 'FixtureBlocked', secret)
    with http(dash) as base:
        for path in ('/api/runs', '/api/run?id=fixture', '/api/log?id=fixture&stage=implement'):
            response = get(base + path)
            assert 'fixture-secret' not in json.dumps(response)
            assert '[REDACTED]' in json.dumps(response)
            if path.startswith('/api/run?'):
                stage = response['stages'][0]
                assert stage['output'] == stage['error'] == '[REDACTED]'
                assert json.loads(stage['attempt_history'][0]['detail'])['result'] == '[REDACTED]'
                assert stage['events'][-1]['data']['error'] == '[REDACTED]'


def test_opaque_stage_handle_keeps_logs_navigable_when_display_fields_are_redacted(dashboard):
    dash, store = dashboard
    seed(store)
    event_log(dash, store)
    store.capture_environment({'PIN': '0', 'OPAQUE_VALUE': 'implement', 'RUN_NAME': 'fixture'})
    with http(dash) as base:
        before = disk_snapshot(dash.path.parent)
        run = get(base + '/api/runs')[0]
        detail = get(base + '/api/run?id=' + run['run_key'])
        stage = detail['stages'][0]
        assert detail['job_id'] == stage['stage'] == stage['seq'] == '[REDACTED]'
        stage_key = stage['stage_key']
        assert stage_key != '[REDACTED]'
        path = f"/api/log?id={run['run_key']}&stage={stage_key}"
        tail = get(base + path)
        assert tail['available'] and 'stage is working' in tail['events'][0]['text']
        assert get(base + '/api/run?id=' + run['run_key'])['stages'][0]['stage_key'] == stage_key
        with pytest.raises(HTTPError) as error:
            get(base + f"/api/log?id={run['run_key']}&stage=unknown-handle")
        assert error.value.code == 404
        assert disk_snapshot(dash.path.parent) == before


@pytest.mark.parametrize('secret', ['918273645', '918273.645'])
def test_numeric_environment_secrets_are_redacted_across_api(dashboard, secret):
    dash, store = dashboard
    seed(store)
    # Capture in the worker, then read from the dashboard's different environment.
    store.capture_environment({'SERVICE_PIN': secret})
    payload = {'result': json.loads(secret), 'public': 17}
    text = json.dumps(payload)
    event_log(dash, store, text)
    store.complete('fixture', 'implement', text, payload)
    store.block('fixture', 'implement', 'FixtureBlocked', text)
    store.finish_run('fixture', 'blocked', 'FixtureBlocked', text)
    with http(dash) as base:
        for path in ('/api/runs', '/api/run?id=fixture', '/api/log?id=fixture&stage=implement'):
            response = get(base + path)
            encoded = json.dumps(response)
            assert secret not in encoded
            assert '[REDACTED]' in encoded
            if path.startswith('/api/run?'):
                stage = response['stages'][0]
                assert json.loads(stage['output']) == {'result': '[REDACTED]', 'public': 17}
                assert json.loads(stage['attempt_history'][0]['detail'])['result'] == '[REDACTED]'
                assert json.loads(stage['error'])['result'] == '[REDACTED]'


@pytest.mark.parametrize('header', [
    'Authorization: Bearer sk-native-login-token',
    'authorization: Basic dXNlcjpzZWNyZXQ=',
    'AUTHORIZATION = Custom sk-native-login-token extra-credential',
    'Authorization: Digest username="operator", response="sk-native-login-token"',
    '"Authorization": "Bearer sk-native-login-token"',
    "'Authorization': 'Bearer sk-native-login-token'",
    'Proxy-Authorization: Basic dXNlcjpzZWNyZXQ=',
])
def test_complete_authorization_value_is_redacted(header):
    cleaned = Redactor().text(header + '\npublic activity')
    assert cleaned.endswith('[REDACTED]\npublic activity')
    for credential in ('sk-native-login-token', 'dXNlcjpzZWNyZXQ=', 'extra-credential', 'operator'):
        assert credential not in cleaned


def test_authorization_not_in_environment_is_redacted_across_api(dashboard):
    dash, store = dashboard
    seed(store)
    text = 'Request failed\nAuthorization: Bearer sk-native-login-token\npublic activity'
    event_log(dash, store, text)
    store.complete('fixture', 'implement', text, {'evidence': text})
    store.block('fixture', 'implement', 'RequestFailed', text)
    store.finish_run('fixture', 'blocked', 'RequestFailed', text)
    with http(dash) as base:
        for path in ('/api/runs', '/api/run?id=fixture', '/api/log?id=fixture&stage=implement'):
            encoded = json.dumps(get(base + path))
            assert 'sk-native-login-token' not in encoded
            assert '[REDACTED]' in encoded
            assert 'public activity' in encoded


def test_stale_uses_sdk_log_activity_and_notifications_poll_without_browser(dashboard, monkeypatch):
    dash, store = dashboard
    seed(store)
    clock = time.time()
    monkeypatch.setattr('oh_factory.dashboard.time.time', lambda: clock)
    seen = []
    notices = Notifications(dash, seen.append)
    clock += 120
    assert dash.snapshot()[0]['status'] == 'stale'
    notices.poll()
    notices.poll()
    assert seen == ['stale']
    root, _ = event_log(dash, store)
    for path in (root / 'events').glob('*.json'):
        os.utime(path, (clock, clock))
    assert dash.snapshot()[0]['status'] == 'running'
    notices.poll()
    store.block('fixture', 'implement', 'Fail', 'retry')
    store.finish_run('fixture', 'blocked', 'Fail', 'retry')
    notices.poll()
    notices.poll()
    assert seen == ['stale', 'blocked']
    store.begin_run('fixture', 'demo')
    store.start_attempt('fixture', 'implement')
    notices.poll()
    store.complete('fixture', 'implement', 'done', {})
    store.finish_run('fixture', 'completed')
    notices.poll()
    assert seen == ['stale', 'blocked', 'completed']


def test_macos_notification_uses_fixed_script(monkeypatch):
    calls = []
    monkeypatch.setattr('oh_factory.dashboard.sys.platform', 'darwin')
    monkeypatch.setattr('oh_factory.dashboard.subprocess.run', lambda *a, **kw: calls.append((a, kw)))
    for status in ('blocked', 'stale', 'completed', 'published', 'dry-run'):
        notify_macos(status)
    assert len(calls) == 5
    assert all(call[0][0][0] == 'osascript' and call[1]['timeout'] == 5 for call in calls)


def test_old_database_served_without_migration_and_migration_preserves_attempts(dashboard, tmp_path):
    dash, _ = dashboard
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as db:
        db.executescript('''
            CREATE TABLE jobs(job_id TEXT PRIMARY KEY,project TEXT,task TEXT,created_at REAL);
            CREATE TABLE stages(job_id TEXT,stage TEXT,seq INTEGER,role TEXT,profile TEXT,model TEXT,
                status TEXT,attempts INTEGER,conversation_id TEXT,evidence_id TEXT,output TEXT,
                error_code TEXT,error TEXT,updated_at REAL,PRIMARY KEY(job_id,stage));
            CREATE TABLE attempts(job_id TEXT,stage TEXT,attempt INTEGER,conversation_id TEXT,
                outcome TEXT,detail TEXT,at REAL);
            CREATE TABLE deliveries(job_id TEXT PRIMARY KEY,data TEXT);
            INSERT INTO jobs VALUES ('old','demo','task',100);
            INSERT INTO stages VALUES ('old','implement',0,'implement','api','old-model',
                'completed',1,'cid','evidence','done',NULL,NULL,200);
            INSERT INTO attempts VALUES ('old','implement',1,'cid','completed','{}',200);
        ''')
        db.execute('INSERT INTO deliveries VALUES (?,?)', ('orphan', json.dumps(
            {'status': 'blocked', 'error_code': 'CheckoutFailed', 'error': 'Check git access',
             'issue': 'https://github.com/o/r/issues/3'})))
    before = path.read_bytes()
    legacy = Dashboard(dash.config, path)
    assert {r['job_id'] for r in legacy.snapshot()} == {'old', 'orphan'}
    assert legacy.snapshot('old')[0]['stages'][0]['model'] == 'old-model'
    assert legacy.snapshot('orphan')[0]['error_code'] == 'CheckoutFailed'
    assert path.read_bytes() == before
    migrated = StateStore(path)
    assert migrated.stages('old')[0].model == 'old-model'  # schema-only open
    migrated.reconcile_model_identity('old')
    assert migrated.stages('old')[0].model is None
    assert migrated.stages('old')[0].configured_model == 'old-model'
    assert [r['outcome'] for r in migrated.attempt_log('old', 'implement')] == ['completed']
    migrated.close()
    reopened = StateStore(path)
    assert len(reopened.stages('old')) == 1
    old = legacy.snapshot('old')[0]
    assert old['source']['kind'] == 'unknown'
    assert [row['outcome'] for row in old['stages'][0]['attempt_history']] == ['completed']
    reopened.close()


def test_dashboard_mixed_acp_api_run(mixed_config, fake_env, monkeypatch):
    monkeypatch.setattr('oh_factory.dashboard.os.environ', {})
    cfg = load_config(mixed_config)
    store = StateStore(cfg.state_db)
    coordinator = Coordinator(cfg, store, _factory, env=fake_env)
    rows = coordinator.run_job('demo', 'mixed', 'work')
    assert all(r.status == 'completed' for r in rows)
    dash = Dashboard(cfg, cfg.state_db)
    result = dash.snapshot('mixed')[0]
    assert result['status'] == 'completed'
    assert [r['model'] for r in result['stages']] == [
        'fake-default', 'claude-review-model', 'openai/internal-model']
    assert dash.tail('mixed', 'implement')['available']
    assert all(r['evidence_id'] for r in result['stages'])
    assert [r['event'] for r in result['stages'][0]['events']] == ['started', 'finished']
    store.seed_job('feedback-verification', 'demo', 'fixture verification', [])
    with http(dash) as base:
        assert get(base + '/api/run?id=mixed')['source']['kind'] == 'brief'
        assert {r['job_id']: r['source']['kind'] for r in get(base + '/api/runs')} == {
            'feedback-verification': 'unknown', 'mixed': 'brief',
        }
        # A resume cannot give an old brief provenance the database never recorded.
        with store.db:
            store.db.execute("UPDATE runs SET source_kind='brief' WHERE job_id='mixed'")
        coordinator.run_job('demo', 'mixed', 'work')
        resumed = get(base + '/api/run?id=mixed')
        assert resumed['source']['kind'] == 'unknown'
        assert resumed['stages'][0]['attempt_history'] == result['stages'][0]['attempt_history']
    store.close()


@pytest.mark.parametrize('outcome', ['blocked', 'completed'])
def test_sdk_attempt_retains_usage_before_close(dashboard, outcome):
    dash, store = dashboard
    cfg = dash.config
    project = cfg.projects['demo']
    project.stages = [project.stages[-1]]
    closed = []

    class BlockedConversation(StubConversation):
        def __init__(self, **kw):
            super().__init__(**kw)
            metrics = Metrics(model_name='openai/internal-model')
            metrics.add_token_usage(prompt_tokens=17, completion_tokens=5, cache_read_tokens=0,
                                    cache_write_tokens=0, context_window=4096, response_id='test')
            metrics.add_cost(0.02)
            self.conversation_stats = ConversationStats(usage_to_metrics={'test': metrics})

        def run(self):
            if outcome == 'blocked':
                raise StageBlocked('endpoint refused; check access', 'FixtureBlocked')
            super().run()

        def close(self):
            closed.append(True)
            self.conversation_stats = None

    def factory(name, profile, env):
        return ApiExecutor(name, profile, conversation_factory=BlockedConversation, env=env)

    rows = Coordinator(cfg, store, factory, env={}, skip_preflight=True).run_job('demo', 'blocked', 'work')
    assert rows[0].status == outcome
    row = dict(store.db.execute("SELECT * FROM stages WHERE job_id='blocked'").fetchone())
    assert json.loads(row['tokens'])['prompt_tokens'] == 17
    assert row['cost'] == pytest.approx(0.02)
    assert closed == [True]
    blocked = dash.snapshot('blocked')[0]['stages'][0]
    assert blocked['tokens']['completion_tokens'] == 5
    assert blocked['events'][-1]['event'] == ('blocked' if outcome == 'blocked' else 'finished')
    assert blocked['events'][-1]['data']['tokens']['prompt_tokens'] == 17


# Local Git and fake SCM exercise the delivery lifecycle without provider calls.
def test_delivery_health_checkout_retry_and_publication_boundaries(monkeypatch, request):
    # Isolate worker capture too: ambient short values can redact timing fields.
    monkeypatch.setattr('oh_factory.dashboard.os.environ', {})
    cfg, store, scm, agents, coordinator = request.getfixturevalue('delivery')
    dash = Dashboard(cfg, cfg.state_db, stale_after=30)
    notices_seen = []
    notices = Notifications(dash, notices_seen.append)
    checkout = scm.checkout

    def failed_checkout(*args):
        run = dash.snapshot()[0]
        assert run['status'] == 'running'
        assert run['started_at'] and run['last_activity']
        assert dash.snapshot(run['run_key'])[0]['stages'] == []
        raise StageBlocked('Check repository access and retry', 'CheckoutFailed')

    monkeypatch.setattr(scm, 'checkout', failed_checkout)
    result = coordinator.submit('demo', 3, scm)
    assert store.job(result['job_id']) is None
    run = dash.snapshot(result['job_id'])[0]
    assert run['status'] == 'blocked'
    assert run['error_code'] == 'CheckoutFailed'
    assert run['source']['kind'] == 'issue'
    assert run['source']['ref'].startswith('https://github.com/owner/repo/issues/')
    assert run['elapsed_seconds'] >= 0
    notices.poll()
    assert notices_seen == ['blocked']
    monkeypatch.setattr(scm, 'checkout', checkout)
    cfg.projects['demo'].publication = 'enabled'
    publish = scm.publish

    def checked_publish(*args, **kwargs):
        run = dash.snapshot(result['job_id'])[0]
        assert all(s['status'] == 'completed' for s in run['stages'])
        assert run['status'] == 'running'
        assert run['error'] is None
        assert run['current_stage'] == 'publication'
        notices.poll()
        assert notices_seen == ['blocked']  # no premature completion
        # A stalled publication, even with every stage completed, is stale.
        with monkeypatch.context() as clock:
            clock.setattr('oh_factory.dashboard.time.time', lambda: run['updated_at'] + 35)
            notices.poll()
            assert notices_seen[-1] == 'stale'
        return publish(*args, **kwargs)

    def retry_is_active(workspace):
        run = dash.snapshot(result['job_id'])[0]
        assert run['status'] == 'running' and run['error'] is None
        notices.poll()

    agents.hooks['planner'] = retry_is_active
    monkeypatch.setattr(scm, 'publish', checked_publish)
    result = coordinator.submit('demo', 3, scm)
    assert result['status'] == 'published'
    notices.poll()
    run = dash.snapshot(result['job_id'])[0]
    assert run['status'] == 'published'
    assert run['draft_url'].startswith('https://github.com/owner/repo/pull/')
    assert run['branch'].startswith('factory/issue-')
    assert run['checks']['status'] == 'passed'
    assert notices_seen == ['blocked', 'stale', 'published']


def test_opaque_escaped_environment_values_are_redacted():
    secret = 'odd"opaque\nsecret'
    redactor = Redactor(environments=[{'NOT_A_SECRET_NAME': secret}])
    assert secret not in redactor.text(secret)
    # Evidence and SDK events can carry JSON-escaped text.
    assert json.dumps(secret)[1:-1] not in redactor.text(json.dumps({'result': secret}))
    assert secret not in json.dumps(redactor.clean({secret: 'result'}))


def test_short_values_under_unknown_names_and_unexpected_shell_settings():
    redactor = Redactor(environments=[{'SHLVL': '3', 'PAGER': 'tiny42',
                                      'OPAQUE': '7', 'SERVICE_TOKEN': 'xy'}])
    assert redactor.text('3') == '3'
    assert redactor.text('7 xy tiny42') == '[REDACTED] [REDACTED] [REDACTED]'
    assert 'small spaced secret' not in Redactor().text('SERVICE_TOKEN="small spaced secret"')
    assert 'some-secret' not in Redactor().clean('{"SERVICE_TOKEN": "some-secret"}')
    assert json.loads(Redactor().clean('{"tokens": {"prompt_tokens": 17}}'))['tokens']['prompt_tokens'] == 17


def test_tail_is_bounded_to_last_200_sdk_events(dashboard, monkeypatch):
    dash, store = dashboard
    # Test slicing independently of fingerprint budgets and platform login-path lengths.
    # Cold-cache budget exhaustion and redaction are covered by separate HTTP tests.
    monkeypatch.setattr('oh_factory.dashboard.os.environ', {})
    seed(store)
    root, log = event_log(dash, store)
    for n in range(205):
        log.append(MessageEvent(source='agent', llm_message=Message(
            role='assistant', content=[TextContent(text=f'event {n}')])) )
    result = dash.tail('fixture', 'implement')
    assert len(result['events']) == 200
    assert 'event 5"' in result['events'][0]['text']
    assert 'event 204"' in result['events'][-1]['text']


def test_default_acp_model_retry_does_not_reassign_or_force_reported_default(mixed_config, fake_env, monkeypatch):
    monkeypatch.setattr('oh_factory.dashboard.os.environ', {})
    cfg = load_config(mixed_config)
    cfg.projects['demo'].stages = [cfg.projects['demo'].stages[0]]
    cfg.profiles['codex'].command.append('--prompt-auth-error')
    store = StateStore(cfg.state_db)
    c = Coordinator(cfg, store, env=fake_env)
    first = c.run_job('demo', 'retry', 'work')[0]
    assert first.status == 'blocked' and first.model == 'fake-default'
    cfg.profiles['codex'].command.pop()
    reconcile_manual(cfg, store, 'retry')
    second = c.run_job('demo', 'retry', 'work')[0]
    assert second.status == 'completed' and second.model == 'fake-default'
    assert second.attempts == 2
    assert [a['outcome'] for a in store.attempt_log('retry', 'implement')] == ['uncertain', 'blocked', 'reconciled', 'completed']
    events = [dict(r) for r in store.db.execute('SELECT * FROM stage_events ORDER BY at')]
    assert [r['event'] for r in events] == ['started', 'blocked', 'started', 'finished']
    assert json.loads(events[-2]['data'])['model'] is None
    assert json.loads(events[-1]['data'])['model'] == 'fake-default'
    store.close()


@pytest.mark.parametrize("field", ["private_key", "signingKey", "Cookie"])
def test_sdk_sensitive_json_fields_redacted_without_environment_across_http(dashboard, field):
    dash, store = dashboard
    seed(store)
    secret = "fixture-private-credential-not-in-environment"
    payload = {field: secret, "tokens": {"prompt_tokens": 17, "completion_tokens": 8},
               "public": "activity"}
    cleaned = Redactor().clean(payload)
    assert cleaned[field] == "[REDACTED]"
    assert cleaned["tokens"] == payload["tokens"]
    text = json.dumps(payload)
    event_log(dash, store, text)
    store.complete("fixture", "implement", text, {"result": payload})
    with http(dash) as base:
        for path in ("/api/run?id=fixture", "/api/log?id=fixture&stage=implement"):
            encoded = json.dumps(get(base + path))
            assert secret not in encoded
            assert "activity" in encoded


def test_credential_values_cannot_hide_under_token_usage_field_names():
    payload = {"tokens": "fixture-token", "prompt_tokens": "fixture-token",
               "completion_tokens": 8}
    assert Redactor().clean(payload) == {"tokens": "[REDACTED]", "prompt_tokens": "[REDACTED]",
                                        "completion_tokens": 8}
    assert Redactor().clean({"tokens": None}) == {"tokens": None}


@pytest.mark.parametrize("repo", ["42", "group/team/repo"])
def test_gitlab_delivery_branch_links_use_source_project_url(dashboard, repo):
    dash, store = dashboard
    seed(store)
    project = "https://gitlab.example/prefix/group/team/repo"
    store.save_delivery("fixture", {"status": "published", "repo": repo,
                                    "issue": project + "/-/issues/3", "branch": "factory/fix#3",
                                    "draft_url": project + "/-/merge_requests/7"})
    detail = dash.snapshot("fixture")[0]
    assert detail["branch_url"] == project + "/-/tree/factory/fix%233"
    assert detail["draft_url"] == project + "/-/merge_requests/7"


@pytest.mark.parametrize("header", ["Cookie", "Set-Cookie"])
@pytest.mark.parametrize("form", ["single-line", "multiline-api-key", "folded", "empty-folded"])
def test_cookie_headers_hide_all_credentials_across_http(dashboard, header, form):
    dash, store = dashboard
    seed(store)
    secrets = ("fixture-session-credential", "fixture-opaque-credential")
    text = {
        "single-line": f"{header}: session={secrets[0]}; opaque={secrets[1]}\npublic activity",
        "multiline-api-key": f'{header}: api_key="{secrets[0]}\n{secrets[1]}"\npublic activity',
        "folded": f"{header}: session={secrets[0]};\n opaque={secrets[1]}\npublic activity",
        "empty-folded": f"{header}:\n session={secrets[0]}; opaque={secrets[1]}\npublic activity",
    }[form]
    event_log(dash, store, text)
    store.complete("fixture", "implement", text, {"message": text})
    with http(dash) as base:
        for path in ("/api/run?id=fixture", "/api/log?id=fixture&stage=implement"):
            encoded = json.dumps(get(base + path))
            assert all(secret not in encoded for secret in secrets)
            assert "activity" in encoded


def test_dashboard_omits_oversized_values_without_scanning_or_leaking(dashboard, monkeypatch):
    from oh_factory.redaction import MAX_TEXT
    dash, store = dashboard
    seed(store)
    secret = 'opaque-secret-spanning-the-cutoff'
    store.capture_environment({'OPAQUE': secret})
    text = 'a' * (MAX_TEXT - 10) + secret + 'z' * redaction_module.MAX_OUTPUT_TEXT
    store.complete('fixture', 'implement', text, {})
    event_log(dash, store, text)
    scanned = []
    original = Redactor._mask_fingerprints
    def inspect(self, value, **kwargs):
        scanned.append(len(value))
        return original(self, value, **kwargs)
    monkeypatch.setattr(Redactor, '_mask_fingerprints', inspect)
    with http(dash) as base:
        detail = get(base + '/api/run?id=fixture')
        tail = get(base + '/api/log?id=fixture&stage=implement')
    assert detail['stages'][0]['output'] == dashboard_module.STORED_OUTPUT_LIMIT
    assert detail['stages'][0]['output_status'] == 'omitted'
    assert tail['truncated']
    assert secret not in json.dumps([detail, tail])
    assert max(scanned) <= MAX_TEXT


def test_redaction_work_budget_and_response_budget_fail_closed():
    from oh_factory.redaction import MAX_FINGERPRINT_WINDOWS, MAX_RESPONSE_TEXT, OMITTED
    redactor = Redactor(environments=[{str(n): 'x' * n for n in range(1, 80)}])
    assert redactor.clean('public text ' * 600) == OMITTED
    assert 0 <= redactor.remaining_windows <= MAX_FINGERPRINT_WINDOWS
    redactor = Redactor()
    result = redactor.clean(['a' * 8000 for _ in range(100)])
    assert OMITTED in result
    assert sum(len(x) for x in result if x != OMITTED) <= MAX_RESPONSE_TEXT


def test_unchanged_dashboard_content_is_cached_and_policy_changes_invalidate(dashboard, monkeypatch):
    dash, store = dashboard
    seed(store)
    text = 'public activity ' * 100 + 'opaque-new-credential'
    store.complete('fixture', 'implement', text, {})
    root, log = event_log(dash, store, text)
    dash.snapshot('fixture')
    dash.tail('fixture', 'implement')
    calls = []
    original = Redactor._mask_fingerprints
    def inspect(self, value, **kwargs):
        if text in value:
            calls.append(value)
        return original(self, value, **kwargs)
    monkeypatch.setattr(Redactor, '_mask_fingerprints', inspect)
    assert text == dash.snapshot('fixture')[0]['stages'][0]['output']
    assert text in dash.tail('fixture', 'implement')['events'][0]['text']
    assert not calls
    # A newly captured fingerprint must invalidate earlier sanitized cache entries.
    store.capture_environment({'OPAQUE': 'opaque-new-credential'})
    assert 'opaque-new-credential' not in json.dumps(dash.snapshot('fixture'))
    assert 'opaque-new-credential' not in json.dumps(dash.tail('fixture', 'implement'))
    assert calls
    log.append(MessageEvent(source='agent', llm_message=Message(
        role='assistant', content=[TextContent(text='fresh uncached event')])))
    assert 'fresh uncached event' in dash.tail('fixture', 'implement')['events'][-1]['text']
    assert 'opaque-new-credential' not in str(dash.redaction_cache.values)


def test_oversized_sdk_files_are_bounded_before_decoding(dashboard):
    dash, store = dashboard
    seed(store)
    event_log(dash, store, 'private-oversized-value' * 10000)
    tail = dash.tail('fixture', 'implement')
    assert tail['available'] and tail['truncated']
    assert 'private-oversized-value' not in json.dumps(tail)
    assert 'UnreadableEventFile' in tail['events'][0]['text']


def test_exhausted_fingerprint_budget_is_terminal_for_json():
    from oh_factory.redaction import OMITTED
    redactor = Redactor(environments=[{'OPAQUE': 'fixture-value'}])
    redactor.remaining_windows = 0
    assert redactor.clean('{"public":"activity"}') == OMITTED


def test_raw_fingerprint_covers_credential_wrapping_embedded_json(dashboard):
    dash, store = dashboard
    seed(store)
    secret = 'fixture-prefix {"accessToken":"synthetic-token"} fixture-suffix'
    secondary = '{"a":1,"b":"fixture-json-member"}'
    store.capture_environment({'OUTER': secret, 'INNER': secondary, 'NUMBER': '876543210'})
    text = 'Start ' + secret + ' finish. Example {"public": 17}'
    store.complete('fixture', 'implement', text, {})
    event_log(dash, store, text)
    with http(dash) as base:
        stage = get(base + '/api/run?id=fixture')['stages'][0]
        tail = get(base + '/api/log?id=fixture&stage=implement')
    assert stage['output'] == 'Start [REDACTED] finish. Example {"public": 17}'
    assert 'Start [REDACTED] finish.' in tail['events'][0]['text']
    encoded = json.dumps([stage, tail])
    assert all(piece not in encoded for piece in ('fixture-prefix', 'synthetic-token', 'fixture-suffix'))
    # Raw numeric matching must leave normalized matching intact for its containing object.
    redactor = Redactor(environments=[{'INNER': secondary, 'NUMBER': '1'}])
    assert json.loads(redactor.clean('{"normal": {"b": "fixture-json-member", "a": 1}}')) == {
        'normal': '[REDACTED]'}


def test_long_markdown_output_gets_its_own_budget_and_safe_preview(dashboard, monkeypatch):
    dash, store = dashboard
    seed(store)
    secret = 'fixture-preview-credential-spanning-the-cutoff'
    # Fingerprints come from the persisted registry. Distinct lengths affect actual scan work.
    registry = {f'V_{n}': 'Q' * (n - 6) + f'{n:06}' for n in range(10, 70)}
    store.capture_environment({**registry, 'CUTOVER': secret})
    heading = '# Plan\n\nUse the existing reader.\n\n```json\n{"preview": true}\n```\n\n'
    prose = heading + '- Verify the saved evidence.\n' * 215
    prose += ' ' * (dashboard_module.OUTPUT_PREVIEW - len(prose) - 7)
    plan = prose + secret + '\n' + registry['V_69'] + '\n'
    plan = (plan + '- Preserve the complete saved plan.\n' * 400)[:13585]
    assert len(plan) == 13585
    store.complete('fixture', 'implement', plan, {})
    # This response budget cannot admit the plan through the ordinary metadata pass.
    monkeypatch.setattr(redaction_module, 'MAX_RESPONSE_TEXT', 512)
    before = disk_snapshot(dash.path.parent)
    with http(dash) as base:
        for _ in range(2):
            data = get(base + '/api/run?id=fixture')['stages'][0]
            assert data['output_status'] == 'preview'
            assert data['output'].startswith(heading)
            assert len(data['output']) == dashboard_module.OUTPUT_PREVIEW
            assert secret[:7] not in data['output']
            assert registry['V_69'] not in data['output']
    assert disk_snapshot(dash.path.parent) == before
    # A registered value of the longest fixture length is masked inside the admitted preview too.
    store.complete('fixture', 'implement', heading + registry['V_69'] + '\n' + prose, {})
    assert '[REDACTED]' in dash.snapshot('fixture')[0]['stages'][0]['output']
    # A policy that cannot be scanned completely yields a safe omission.
    monkeypatch.setattr(dashboard_module, 'OUTPUT_WINDOWS', 200)
    dash.redaction_cache.activate(None)
    output = dash.snapshot('fixture')[0]['stages'][0]
    assert output['output_status'] == 'omitted'
    assert output['output'] == redaction_module.OMITTED


def test_dashboard_reads_only_admitted_requested_sqlite_text(dashboard, monkeypatch):
    dash, store = dashboard
    seed(store)
    seed(store, 'unrequested')
    store.complete('unrequested', 'implement', 'unrequested output', {'detail': 'unrequested attempt'})
    with store.db:
        store.db.execute("UPDATE stages SET output=CAST(zeroblob(?) AS TEXT) WHERE job_id='fixture'",
                         (64 * 1024 * 1024,))
    sizes, byte_reads = [], []
    connect = sqlite3.connect

    class Blob:
        def __init__(self, inner, table, column, rowid):
            self.inner, self.key = inner, (table, column, rowid)

        def __len__(self):
            size = len(self.inner)
            sizes.append((*self.key, size))
            return size

        def read(self, *args):
            assert len(self.inner) <= redaction_module.MAX_TEXT
            data = self.inner.read(*args)
            byte_reads.append((*self.key, len(data)))
            return data

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.inner.close()

    class Connection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if sql.startswith('SELECT') and 'FROM stages' in sql:
                def inspect_row(cursor, values):
                    assert all(not isinstance(v, str) or len(v) <= redaction_module.MAX_TEXT for v in values)
                    return sqlite3.Row(cursor, values)
                cursor.row_factory = inspect_row
            return cursor

        def blobopen(self, table, column, rowid, **kwargs):
            assert kwargs['readonly']
            return Blob(super().blobopen(table, column, rowid, **kwargs), table, column, rowid)

    stages = dict(store.db.execute('SELECT job_id,rowid FROM stages'))
    with dash.path.open('rb') as db_file:
        before = hashlib.file_digest(db_file, 'sha256').digest()
    monkeypatch.setattr(dashboard_module.sqlite3, 'connect',
                        lambda *args, **kwargs: connect(*args, **kwargs, factory=Connection))
    with http(dash) as base:
        handle = next(r['run_key'] for r in get(base + '/api/runs') if r['job_id'] == 'fixture')
        assert not sizes or all(column not in ('output', 'detail') for _, column, _, _ in sizes)
        stage = get(base + '/api/run?id=' + handle)['stages'][0]
        assert get(base + f'/api/log?id={handle}&stage={stage["stage_key"]}')['state'] == 'absent'
    assert stage['output'] == dashboard_module.STORED_OUTPUT_LIMIT
    assert stage['output_status'] == 'omitted'
    assert ('stages', 'output', stages['fixture'], 64 * 1024 * 1024) in sizes
    assert not any(column == 'output' for _, column, _, _ in byte_reads)
    assert not any(table == 'stages' and rowid == stages['unrequested']
                   for table, _, rowid, _ in sizes)
    assert not any(table == 'attempts' for table, _, _, _ in sizes)
    with dash.path.open('rb') as db_file:
        assert hashlib.file_digest(db_file, 'sha256').digest() == before


def test_rowidless_stage_output_has_a_safe_unavailable_reason(dashboard, tmp_path):
    dash, _ = dashboard
    path = tmp_path / 'rowidless.db'
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE jobs(job_id TEXT PRIMARY KEY, project TEXT, created_at REAL);
            CREATE TABLE stages(job_id TEXT, stage TEXT, seq INTEGER, status TEXT,
                                output TEXT, PRIMARY KEY(job_id, stage)) WITHOUT ROWID;
            INSERT INTO jobs VALUES ('fixture', 'demo', 100);
            INSERT INTO stages VALUES ('fixture', 'implement', 0, 'completed', 'unreadable legacy output');
        """)
    before = path.read_bytes()
    with http(Dashboard(dash.config, path)) as base:
        body, run = read_run(base, detail=True)
    assert run['status'] == 'completed'
    assert run['stages'][0]['output'] == dashboard_module.STORED_TEXT_UNAVAILABLE
    assert run['stages'][0]['output_status'] == 'omitted'
    assert b'unreadable legacy output' not in body
    assert path.read_bytes() == before


@pytest.mark.parametrize('bad_json', ['{"broken":', '{"nested":' + '[' * 1100 + '0' + ']' * 1100 + '}'],
                         ids=['malformed', 'deep'])
def test_invalid_sqlite_json_is_local_to_each_field(dashboard, bad_json):
    dash, store = dashboard
    seed(store)
    store.seed_job('fixture', 'demo', 'a brief', [
        {'stage': 'review', 'role': 'review', 'profile': 'codex'}])
    plan = '# Review plan\n\nExample: {"safe": [17, 19]}\n'
    store.complete('fixture', 'review', plan, {})
    outer = json.dumps({'tokens': bad_json, 'error': 'public event evidence',
                        'log_path': 'private-path-fixture'})
    with store.db:
        store.db.execute("UPDATE stages SET tokens=?,output=? WHERE stage='implement'",
                         (bad_json, '{"nested":' + '[' * 1100 + '0' + ']' * 1100 + '}'))
        store.db.execute("UPDATE stages SET seq=1 WHERE stage='review'")
        store.db.executemany('INSERT INTO stage_events VALUES (?,?,?,?,?,?)',
                             [('fixture', 'implement', 1, 'bad', 100., bad_json),
                              ('fixture', 'implement', 1, 'nested-token', 101., outer)])
    before = disk_snapshot(dash.path.parent)
    with http(dash) as base:
        body, run = read_run(base, detail=True)
    broken, sibling = run['stages']
    assert broken['output'] == broken['tokens'] == JSON_OMITTED
    assert broken['output_status'] == 'omitted'
    assert broken['events'][-2]['data'] == JSON_OMITTED
    assert broken['events'][-1]['data'] == {'tokens': JSON_OMITTED, 'error': 'public event evidence'}
    assert sibling['output'] == plan
    assert sibling['output_status'] == 'complete'
    assert b'private-path-fixture' not in body
    assert disk_snapshot(dash.path.parent) == before


def test_directory_cap_stops_scan_before_sdk_index_or_activity_walk(dashboard, monkeypatch):
    dash, store = dashboard
    seed(store)
    root, _ = event_log(dash, store)
    for n in range(30):
        (root / 'events' / f'fixture-unexpected-{n}').touch()
    monkeypatch.setattr(dashboard_module, 'MAX_LOG_ENTRIES', 12)
    scan = os.scandir
    counts = []

    @contextmanager
    def count_entries(path):
        def counted(entries):
            for entry in entries:
                counts[-1] += 1
                yield entry

        with scan(path) as entries:
            counts.append(0)
            yield counted(entries)

    before = disk_snapshot(dash.path.parent)
    with monkeypatch.context() as patch:
        patch.setattr(dashboard_module.os, 'scandir', count_entries)
        patch.setattr(event_store, 'EventLog', lambda *_: pytest.fail('SDK index built for oversized directory'))
        assert dash.snapshot('fixture')
        with http(dash) as base:
            tail = get(base + '/api/log?id=fixture&stage=implement')
    assert counts == [13, 13]
    assert tail['state'] == 'directory-limit'
    assert not tail['available'] and not tail['events']
    assert disk_snapshot(dash.path.parent) == before


def test_log_load_states_and_diagnostics_recover_with_valid_sdk_sibling(dashboard, monkeypatch, caplog):
    dash, store = dashboard
    seed(store)
    caplog.set_level('WARNING', logger=event_store.logger.name)
    with http(dash) as base:
        url = base + '/api/log?id=fixture&stage=implement'
        missing = get(url)
        assert missing['state'] == 'absent' and not missing['retryable']
        root, _ = event_log(dash, store, 'readable sibling event')
        bad = root / 'events' / f'event-00001-{uuid.uuid4()}.json'
        marker = 'synthetic-invalid-kind-marker'
        bad.write_text(json.dumps({'kind': marker, 'source': 'agent'}))
        private_filename = 'synthetic-private-filename.json'
        (root / 'events' / private_filename).touch()
        before = disk_snapshot(dash.path.parent)
        with monkeypatch.context() as patch:
            def failed_list(path):
                raise PermissionError(f'cannot list {root}/{private_filename}')
            patch.setattr(dashboard_module.os, 'scandir', failed_list)
            unreadable = get(url)
        assert unreadable['state'] == 'read-error' and unreadable['retryable']
        assert not unreadable['available'] and not unreadable['events']
        broken = get(url)
        assert broken['state'] == 'decode-error' and broken['retryable']
        assert broken['readable_events'] == 1
        assert 'Retrying on refresh' in broken['reason']
        assert 'readable sibling event' in broken['events'][0]['text']
        with monkeypatch.context() as patch:
            open_file = os.open

            def failed_read(path, *args, **kwargs):
                if path == bad.name:
                    raise PermissionError(f'cannot read {bad}')
                return open_file(path, *args, **kwargs)

            patch.setattr(dashboard_module.os, 'open', failed_read)
            failed_event = get(url)
        assert failed_event['state'] == 'read-error' and failed_event['retryable']
        assert failed_event['readable_events'] == 1
        assert 'readable sibling event' in failed_event['events'][0]['text']
        assert private_filename not in caplog.text
        for secret in (marker, private_filename, str(root), bad.name):
            assert secret not in caplog.text
            assert secret not in json.dumps([unreadable, broken, failed_event])
        assert disk_snapshot(dash.path.parent) == before
        bad.unlink()
        recovered = get(url)
        assert recovered['state'] == 'available' and not recovered['retryable']
        assert 'readable sibling event' in recovered['events'][0]['text']


def test_large_fingerprint_registry_returns_bounded_fresh_http_log_tails(dashboard):
    dash, store = dashboard
    seed(store)
    store.capture_environment({f'VAR_{n}': 'Q' * (n - 5) + f'{n:05}' for n in range(10, 45)})
    root, log = event_log(dash, store)
    for n in range(200):
        log.append(MessageEvent(source='agent', llm_message=Message(
            role='assistant', content=[TextContent(text=f'public event {n:03}: activity')])))
    with http(dash) as base:
        for _ in range(3):
            tail = get(base + '/api/log?id=fixture&stage=implement')
            assert tail['available'] and len(tail['events']) == 200
            assert 'public event 199' in tail['events'][-1]['text']
        log.append(MessageEvent(source='agent', llm_message=Message(
            role='assistant', content=[TextContent(text='fresh after cache refresh')])))
        assert 'fresh after cache refresh' in get(
            base + '/api/log?id=fixture&stage=implement')['events'][-1]['text']



def read_run(base, detail):
    path = "/api/run?id=fixture" if detail else "/api/runs"
    with urlopen(base + path, timeout=10) as response:
        body = response.read()

    def reject(token):
        raise ValueError(f"Nonstandard JSON number {token}")

    value = json.loads(body, parse_constant=reject)
    return body, value if detail else next(run for run in value if run["job_id"] == "fixture")


@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("location", ["issue", "draft", "project"])
def test_encoded_navigation_credential(dashboard, detail, location):
    dash, store = dashboard
    seed(store)
    secret = "probe#credential"
    encoded = quote(secret, safe="")
    store.capture_environment({"FIXTURE_VALUE": secret})
    project = "https://gitlab.example/group/repo"
    if location == "project":
        project += "/" + encoded
    issue = project + "/-/issues/3"
    draft = project + "/-/merge_requests/7"
    if location == "issue":
        issue += "/" + encoded
    if location == "draft":
        draft += "/" + encoded
    store.save_delivery("fixture", {
        "status": "published", "branch": "topic", "repo": "42",
        "issue": issue, "draft_url": draft,
    })
    with http(dash) as base:
        body, run = read_run(base, detail)
    assert encoded.encode() not in body and secret.encode() not in body
    if location in ("issue", "project"):
        assert run["source"]["ref"] is None
    if location in ("draft", "project"):
        assert run["draft_url"] is None
    if location == "project":
        assert run["branch_url"] is None


@pytest.mark.parametrize("detail", [False, True], ids=["list", "detail"])
@pytest.mark.parametrize("location", ["issue", "draft"])
@pytest.mark.parametrize("value", ["fixture scoped value", "timeline"], ids=["form-credential", "benign"])
def test_query_bearing_scm_link_is_omitted(dashboard, detail, location, value):
    dash, store = dashboard
    seed(store)
    store.capture_environment({"FIXTURE_VALUE": "fixture scoped value"})
    project = "https://gitlab.example/group/repo"
    fields = {
        "issue": project + "/-/issues/3",
        "draft_url": project + "/-/merge_requests/7",
        "status": "published", "repo": "42", "branch": "topic",
    }
    field = "issue" if location == "issue" else "draft_url"
    query = urlencode({"view": value})
    fields[field] += "?" + query
    store.save_delivery("fixture", fields)
    with http(dash) as base:
        body, run = read_run(base, detail)
    assert query.encode() not in body
    if value == "fixture scoped value":
        assert b"fixture+scoped+value" not in body and value.encode() not in body
    assert run["source"]["ref"] == (None if location == "issue" else fields["issue"])
    assert run["draft_url"] == (None if location == "draft" else fields["draft_url"])
    if location == "draft":
        assert run["branch_url"] is None


@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("migrate", [False, True])
def test_ambiguous_legacy_source(dashboard, tmp_path, migrate, detail):
    dash, _ = dashboard
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE jobs(job_id TEXT PRIMARY KEY, project TEXT, task TEXT, created_at REAL)")
        db.execute("INSERT INTO jobs VALUES ('fixture','demo','an old task',100)")
    if migrate:
        StateStore(path).close()
    before = path.read_bytes()
    with http(Dashboard(dash.config, path)) as base:
        _, run = read_run(base, detail)
    assert path.read_bytes() == before
    assert run["source"]["kind"] == "unknown" and run["source"]["ref"] is None


@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("start,end,expected", [
    (-1e308, 1e308, None), (0, 0, 0), ("invalid", 50, None), (0, "invalid", None),
    (0, None, 100), (0, -1e308, None),
])
def test_strict_run_and_stage_duration(dashboard, monkeypatch, detail, start, end, expected):
    dash, store = dashboard
    seed(store)
    seed(store, "healthy-neighbor")
    monkeypatch.setattr("oh_factory.dashboard.time.time", lambda: 100)
    with store.db:
        store.db.execute("UPDATE runs SET created_at=?, finished_at=? WHERE job_id='fixture'", (start, end))
        store.db.execute("UPDATE stages SET started_at=?, finished_at=? WHERE job_id='fixture'", (start, end))
    with http(dash) as base:
        _, run = read_run(base, detail)
    assert run["elapsed_seconds"] == expected
    assert run["started_at"] == (0 if start == 0 else None)
    if detail:
        assert run["stages"][0]["duration_seconds"] == expected


@pytest.mark.parametrize("cost,expected", [(0.25, 0.25), (float("-inf"), None)])
def test_strict_json_preserves_structured_token_redaction(dashboard, cost, expected):
    dash, store = dashboard
    seed(store)
    tokens = {"prompt_tokens": float("inf"), "completion_tokens": 87654321012345}
    store.capture_environment({"FIXTURE_USAGE": json.dumps(tokens, sort_keys=True)})
    with store.db:
        store.db.execute(
            "UPDATE stages SET tokens=?, cost=? WHERE job_id=? AND stage=?",
            (json.dumps(tokens), cost, "fixture", "implement"),
        )
    with http(dash) as base:
        body, run = read_run(base, detail=True)
    stage = run["stages"][0]
    assert stage["tokens"] == "[REDACTED]"
    assert b"87654321012345" not in body
    assert stage["cost"] == expected
    assert stage["model"] is None  # The fixture has not reported an effective model.


def seed_review_retry(store):
    store.begin_run("fixture", "demo")
    stage = "diff_reviewer"
    store.seed_job("fixture", "demo", "review fixture", [
        {"stage": stage, "role": stage, "profile": "codex", "model": "fake-default"}
    ])
    secret = "disposable-review-marker"
    store.capture_environment({"FIXTURE_REVIEW": secret})
    for sha, tokens in [("a" * 40, 17), ("b" * 40, 39)]:
        store.start_attempt("fixture", stage)
        store.complete("fixture", stage, "reviewed", {
            "input_sha": sha, "usage": {"prompt_tokens": tokens},
            "note": secret, "last_field": "end of evidence " + sha[:1],
        })


def test_prior_review_evidence_survives_retry(dashboard):
    dash, store = dashboard
    seed_review_retry(store)
    with http(dash) as base:
        body, run = read_run(base, detail=True)
    assert b"disposable-review-marker" not in body
    history = run["stages"][0]["attempt_history"]
    assert [a["attempt"] for a in history] == [1, 2]
    for row, sha, tokens in zip(history, ["a" * 40, "b" * 40], [17, 39], strict=True):
        assert json.loads(row["detail"]) == {
            "input_sha": sha, "usage": {"prompt_tokens": tokens},
            "note": "[REDACTED]", "last_field": "end of evidence " + sha[:1],
            "output_sha256": hashlib.sha256(b"reviewed").hexdigest(),
        }

NAV_HOST = "nav-host.example"
NAV_BRANCH = "nav-branch-q7"


def seed_review_retry_with_links(store):
    seed_review_retry(store)
    project = f"https://{NAV_HOST}/group/repo"
    store.save_delivery("fixture", {
        "status": "published", "repo": "42", "branch": NAV_BRANCH,
        "issue": project + "/-/issues/3", "draft_url": project + "/-/merge_requests/7",
    })
    return project


def test_navigation_checks_spend_only_budget_left_after_evidence(dashboard, monkeypatch):
    dash, store = dashboard
    # A fixed clock makes every timing field, and so the text budget, deterministic.
    monkeypatch.setattr("oh_factory.dashboard.time.time", lambda: 1_700_000_000.0)
    project = seed_review_retry_with_links(store)
    calls, original = [], Redactor._string

    def spy(self, value, mode, sanitize):
        calls.append((value, self.remaining_text))
        return original(self, value, mode, sanitize)

    monkeypatch.setattr(Redactor, "_string", spy)
    run = dash.snapshot("fixture")[0]
    monkeypatch.setattr(Redactor, "_string", original)
    # Positive control: an ample budget keeps every link.
    assert run["source"]["ref"] == project + "/-/issues/3"
    assert run["draft_url"] == project + "/-/merge_requests/7"
    assert run["branch_url"] == project + "/-/tree/" + NAV_BRANCH
    nav = [i for i, (v, _) in enumerate(calls) if NAV_HOST in v or NAV_BRANCH in v]
    evidence = [i for i, (v, _) in enumerate(calls) if "end of evidence" in v]
    assert nav and evidence and nav[0] > evidence[-1]
    # Leave too little budget for any link once the evidence has been processed.
    spent = redaction_module.MAX_RESPONSE_TEXT - calls[nav[0]][1]
    monkeypatch.setattr(redaction_module, "MAX_RESPONSE_TEXT", spent + 16)
    # The ample-budget control cached some nested detail. Start both polls cold.
    store.capture_environment({"FIXTURE_COLD_POLL": "first cold cache value"})
    with http(dash) as base:
        polls = [read_run(base, detail=True)]
        store.capture_environment({"FIXTURE_ROTATED": "fresh cold cache value"})
        polls.append(read_run(base, detail=True))
    for body, run in polls:
        assert NAV_HOST.encode() not in body
        assert run["source"]["ref"] is None and run["draft_url"] is None
        assert run["branch_url"] is None
        history = run["stages"][0]["attempt_history"]
        for row, sha, tokens in zip(history, ["a" * 40, "b" * 40], [17, 39], strict=True):
            assert json.loads(row["detail"]) == {
                "input_sha": sha, "usage": {"prompt_tokens": tokens},
                "note": "[REDACTED]", "last_field": "end of evidence " + sha[:1],
                "output_sha256": hashlib.sha256(b"reviewed").hexdigest(),
            }


@pytest.mark.parametrize("detail", [False, True], ids=["list", "detail"])
def test_recorded_publication_links_survive_blocked_repair(dashboard, detail):
    dash, store = dashboard
    seed(store)
    project = "https://github.com/owner/repo"
    issue = project + "/issues/3"
    draft = project + "/pull/7"
    fields = {
        "status": "blocked", "issue": issue, "repo": "owner/repo", "branch": "topic/fix#3",
        "error_code": "CheckoutFailed", "reviewed_sha": "a" * 40,
        "publication_intent": {"expected": None, "sha": "a" * 40},
    }
    with http(dash) as base:
        for status in ("blocked", "dry-run", "published"):
            store.save_delivery("fixture", {**fields, "status": status})
            store.finish_run("fixture", status)
            before = disk_snapshot(dash.path.parent)
            _, run = read_run(base, detail)
            assert run["source"]["ref"] == issue
            assert run["branch"] == "topic/fix#3"
            assert run["branch_url"] is None and run["draft_url"] is None
            assert disk_snapshot(dash.path.parent) == before

        store.save_delivery("fixture", {**fields, "draft_url": draft, "error_code": "CheckFailed"})
        store.finish_run("fixture", "blocked", "CheckFailed")
        _, run = read_run(base, detail)
        assert run["status"] == "blocked"
        assert run["draft_url"] == draft
        assert run["branch_url"] == project + "/tree/topic/fix%233"

        store.save_delivery("fixture", {**fields, "draft_url": draft, "repo": "other/repo"})
        _, run = read_run(base, detail)
        assert run["draft_url"] == draft
        assert run["branch_url"] is None


@pytest.mark.parametrize("detail", [False, True], ids=["list", "detail"])
def test_run_only_and_delivery_only_issue_source(dashboard, detail):
    dash, store = dashboard
    issue = "https://github.com/owner/repo/issues/3"
    with http(dash) as base:
        store.begin_run("fixture", "demo", "issue", issue)
        _, run = read_run(base, detail)
        assert run["source"] == {"kind": "issue", "ref": issue, "parent": None}

        # Present a delivery record predating the separate runs table.
        store.save_delivery("fixture", {"issue": issue, "status": "blocked", "branch": "topic"})
        with store.db:
            store.db.execute("DELETE FROM runs WHERE job_id='fixture'")
        _, run = read_run(base, detail)
        assert run["source"]["ref"] == issue
        assert run["branch"] == "topic" and run["branch_url"] is None
        if detail:
            assert run["stages"] == []


@pytest.mark.parametrize("detail", [False, True], ids=["list", "detail"])
@pytest.mark.parametrize("invalid", [
    "javascript:alert(1)",
    "//example.test/group/repo",
    "https://user:password@example.test/group/repo",
    "https://example.test/group/%5crepo",
    "https://example.test/group/%2e%2e/repo",
    "https://example.test/group/%GG/repo",
    "https://example.test/group/%2523repo",
    "https://example.test/group/%5BREDACTED%5D",
    "https://example.test/group/repo?",
])
def test_unsafe_navigation_is_never_returned(dashboard, detail, invalid):
    dash, store = dashboard
    seed(store)
    store.begin_run("fixture", "demo", "issue", "https://example.test/older")
    store.save_delivery("fixture", {"issue": invalid, "draft_url": invalid, "branch": "topic", "repo": "42"})
    with store.db:
        store.db.execute("UPDATE runs SET source_ref='https://example.test/older'")
    with http(dash) as base:
        body, run = read_run(base, detail)
    assert run["source"]["kind"] == "issue"
    assert run["source"]["ref"] is None
    assert run["draft_url"] is None and run["branch_url"] is None
    assert invalid.encode() not in body


def test_delivery_without_issue_does_not_infer_source_from_untyped_reference(dashboard):
    dash, store = dashboard
    store.save_delivery("fixture", {"status": "blocked", "branch": "topic"})
    store.begin_run("fixture", "demo", "brief", "https://example.test/untyped")
    with http(dash) as base:
        for detail in (False, True):
            _, run = read_run(base, detail)
            assert run["source"] == {"kind": "issue", "ref": None, "parent": None}


@pytest.mark.parametrize("detail", [False, True], ids=["list", "detail"])
@pytest.mark.parametrize("encoded", [False, True], ids=["raw", "encoded"])
def test_redacted_branch_is_text_only(dashboard, detail, encoded):
    dash, store = dashboard
    seed(store)
    secret = "branch#credential"
    branch = "topic/" + (quote(secret, safe="") if encoded else secret)
    store.capture_environment({"FIXTURE_CREDENTIAL": secret})
    store.save_delivery("fixture", {
        "issue": "https://github.com/owner/repo/issues/3",
        "draft_url": "https://github.com/owner/repo/pull/7",
        "repo": "owner/repo", "branch": branch,
    })
    with http(dash) as base:
        body, run = read_run(base, detail)
    assert "[REDACTED]" in run["branch"]
    assert run["draft_url"] and run["branch_url"] is None
    assert secret.encode() not in body and quote(secret, safe="").encode() not in body


def test_attempt_handles_are_ordered_distinct_and_stable(dashboard):
    dash, store = dashboard
    seed(store)
    store.mark_interrupted("fixture", "implement")
    store.reassign("fixture", "implement", "claude", "fake-review")
    with store.db:
        store.db.execute("UPDATE attempts SET at = 0")
    with http(dash) as base:
        _, first = read_run(base, detail=True)
        store.start_attempt("fixture", "implement")
        store.complete("fixture", "implement", "done", {})
        _, second = read_run(base, detail=True)
    history = first["stages"][0]["attempt_history"]
    assert [(row["attempt"], row["outcome"], row["at"]) for row in history] == [
        (1, "interrupted", 0), (1, "reassigned", 0),
    ]
    keys = [row["attempt_key"] for row in second["stages"][0]["attempt_history"]]
    assert keys[:2] == [row["attempt_key"] for row in history]
    assert len(keys) == len(set(keys)) == 3


def test_invalid_activity_and_nested_nonfinite_values_are_ignored(dashboard, monkeypatch):
    dash, store = dashboard
    seed(store)
    seed(store, "healthy-neighbor")
    monkeypatch.setattr("oh_factory.dashboard.time.time", lambda: 120)
    with store.db:
        store.db.execute("UPDATE jobs SET created_at='bad' WHERE job_id='fixture'")
        store.db.execute("UPDATE runs SET updated_at='bad' WHERE job_id='fixture'")
        store.db.execute("UPDATE stages SET updated_at=0 WHERE job_id='fixture'")
        store.db.execute("UPDATE stage_events SET at='bad', data=? WHERE job_id='fixture'", (json.dumps({
            "started_at": "bad", "finished_at": 0, "cost": float("inf"),
            "tokens": json.dumps({"prompt_tokens": 98, "completion_tokens": float("nan")})
        }),))
    with http(dash) as base:
        _, run = read_run(base, detail=True)
        assert get(base + '/api/runs')[1]['job_id'] == 'healthy-neighbor'
    assert run["last_activity"] == 0 and run["inactive_seconds"] == 120 and run["status"] == "stale"
    event = run["stages"][0]["events"][0]
    assert event["at"] is None
    assert event["data"] == {
        "started_at": None, "finished_at": 0, "cost": None,
        "tokens": {"prompt_tokens": 98, "completion_tokens": None},
    }


@pytest.mark.parametrize('extra', ['x', [1, 2], {}, [{'empty': {}}, []]])
@pytest.mark.parametrize('depth', [0, 1, 3])
@pytest.mark.parametrize('prefix', ['', 'Captured credential: ', 'inch 12" log: ', 'C:\\'])
def test_escaped_reordered_structured_credential_is_redacted(extra, depth, prefix):
    secret = json.dumps({'account': 'synth-cloud-0004', 'region': extra})
    encoded = json.dumps({'region': extra, 'account': 'synth-cloud-0004'})
    for _ in range(depth):
        encoded = json.dumps(encoded)
    for method in ('text', 'clean'):
        redactor = Redactor(environments=[{'CLOUD_SECRET': secret}])
        assert 'synth-cloud-0004' not in getattr(redactor, method)(prefix + encoded)
        assert redactor.omissions == 0
        assert json.loads(redactor.text(json.dumps({'public': [17, {}], 'result': encoded}))) == {
            'public': [17, {}], 'result': '[REDACTED]'}


def test_malformed_escaped_quotes_have_bounded_redaction_work():
    from time import perf_counter
    from oh_factory.redaction import OMITTED, quoted_spans
    value = '"' + '\\"' * 20_000
    start = perf_counter()
    redactor = Redactor(environments=[{'CLOUD_SECRET': '{"account":"synth-cloud-0004"}'}], max_text=200_000)
    redactor.remaining_windows = 8_000_000
    assert redactor.text(value) == value
    assert not list(quoted_spans(value))
    assert perf_counter() - start < 2  # The former quote regex took quadratic time.
    redactor = Redactor(environments=[{'CLOUD_SECRET': '{"account":"synth-cloud-0004"}'}], max_text=200_000)
    redactor.remaining_windows = 1
    assert redactor.text(value) == OMITTED
    assert redactor.omissions == 1
    # A closing delimiter creates many possible openers; bound those attempts too.
    redactor = Redactor(environments=[{'CLOUD_SECRET': '{"account":"synth-cloud-0004"}'}], max_text=200_000)
    redactor.remaining_windows = 100_000
    start = perf_counter()
    assert redactor.text('"' + '\\"' * 5_000 + '"') == OMITTED
    assert redactor.omissions == 1
    assert perf_counter() - start < 2


def test_review_progress_is_visible_without_exposing_feedback_credentials(dashboard):
    from test_review_progress import receipt
    dash, store = dashboard
    seed(store)
    secret = 'fixture-progress-private-value'
    store.capture_environment({'PROGRESS_SECRET': secret})
    store.save_delivery('fixture', {
        'status': 'blocked', 'branch': 'fixture',
        'initial_repair': {'limit': 5, 'receipts': [
            receipt(str(i), 'same-input', f'Unresolved {secret}\nVERDICT: REJECT') for i in range(4)]}})
    with http(dash) as base:
        body, run = read_run(base, detail=True)
    assert secret.encode() not in body
    summary = run['review_progress']
    assert summary['normal_used'] == 3 and summary['buffer_used'] == 1
    assert summary['repeated_findings'] == 3
    assert summary['first_pass'] is None
    assert len(summary['findings']) == 4
