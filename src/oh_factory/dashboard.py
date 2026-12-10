"""Read-only factory view. Execution and event decoding belong to the SDK."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import defaultdict
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.io import LocalFileStore

from .auth import check_profile
from .errors import ConfigError, StageBlocked
from .redaction import MAX_TEXT, OMITTED, RedactionCache, Redactor


class BoundedLogStore(LocalFileStore):
    """Keep SDK event decoding bounded even for huge tool output files."""

    omitted = False

    def read(self, path):
        with open(self.get_full_path(path), 'rb') as source:
            raw = source.read(32769)
        if len(raw) > 32768:
            self.omitted = True
            return ''  # Let the SDK supply its unreadable-event placeholder.
        return raw.decode('utf-8')


def run_key(job_id):
    return hashlib.sha256(job_id.encode()).hexdigest()


def stage_key(job_id, stage):
    return hashlib.sha256(json.dumps([job_id, stage]).encode()).hexdigest()


def timestamp(value):
    return value if type(value) in (int, float) and abs(value) <= 8.64e12 else None


def duration(start, end):
    if start is None or end is None:
        return None
    difference = end - start
    return max(0, difference) if math.isfinite(difference) else None


def json_finite(value):
    if isinstance(value, dict):
        return {k: json_finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_finite(v) for v in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value


def clean_times(row, *fields):
    for field in fields:
        if field in row and row[field] not in ('[REDACTED]', OMITTED):
            row[field] = timestamp(row[field])


def navigation_forms(value):
    if not isinstance(value, str) or not 0 < len(value) <= MAX_TEXT:
        return ()
    if re.search(r'%(?![0-9a-fA-F]{2})', value):
        return ()
    try:
        decoded = unquote(value, errors='strict')
    except UnicodeError:
        return ()
    if re.search(r'%[0-9a-fA-F]{2}', decoded) or any(
        re.search(r'[\x00-\x1f\x7f\ud800-\udfff\\]|\[REDACTED\]|\[Content omitted:', form)
        for form in (value, decoded)
    ):
        return ()
    return (value,) if decoded == value else (value, decoded)


def scm_url(value):
    forms = navigation_forms(value)
    if not forms or re.search(r'\s|[?#]', value):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme not in ('http', 'https') or not url.hostname
                or not re.fullmatch(r'(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:.]+\])(?::[0-9]+)?', url.netloc)
                or url.port == 0):
            return None
    except ValueError:
        return None
    if re.search(r'%2f', url.path, re.I) or any(
        part in ('.', '..') for part in unquote(url.path).split('/')
    ):
        return None
    return url


def branch_candidate(delivery, draft, issue):
    repo = delivery.get('repo')
    branch = delivery.get('branch')
    if not draft or not navigation_forms(repo) or not navigation_forms(branch):
        return None, ()
    github = draft.hostname == 'github.com'
    if github:
        match = re.fullmatch(r'/([^/]+/[^/]+)/pull/[0-9]+/?', draft.path)
        if (draft.scheme != 'https' or draft.port not in (None, 443)
                or not match or unquote(match[1]).casefold() != unquote(repo).casefold()):
            return None, ()
        project = f'https://github.com/{repo}'
        tree = '/tree/'
    else:
        match = re.fullmatch(r'(/.+)/-/merge_requests/[0-9]+/?', draft.path)
        if not match or (not repo.isdecimal() and not unquote(match[1]).endswith('/' + unquote(repo))):
            return None, ()
        project = f'{draft.scheme}://{draft.netloc}{match[1]}'
        tree = '/-/tree/'
    if issue and (issue_project := re.fullmatch(r'(/.+?)/(?:-/)?issues/[0-9]+/?', issue.path)):
        project_url = urlsplit(project)
        source_path, draft_path = unquote(issue_project[1]), unquote(project_url.path)
        if github:
            source_path, draft_path = source_path.casefold(), draft_path.casefold()
        if issue.netloc.lower() != draft.netloc.lower() or source_path != draft_path:
            return None, ()
    url = project + tree + quote(branch, safe='/')
    return (url, (repo, project)) if scm_url(url) else (None, ())


def clean_link(redactor, value):
    forms = navigation_forms(value)
    for form in forms:
        omissions = redactor.omissions
        if redactor.clean(form) != form or redactor.omissions != omissions:
            return None
    return value if forms else None


def clean_branch(redactor, value):
    if value is None:
        return None
    forms = navigation_forms(value)
    if not forms:
        return OMITTED
    display = value
    for form in forms:
        omissions = redactor.omissions
        cleaned = redactor.clean(form)
        if redactor.omissions != omissions:
            return OMITTED
        if cleaned != form:
            display = cleaned if len(forms) == 1 else '[REDACTED]'
    return display


class Dashboard:
    def __init__(self, config, path, stale_after=900):
        if not math.isfinite(stale_after) or stale_after <= 0:
            raise ConfigError("stale-after must be positive")
        self.config, self.path, self.stale_after = config, Path(path).expanduser().resolve(), stale_after
        self.redaction_cache = RedactionCache()
        if not self.path.is_file():
            raise ConfigError("state database does not exist; start a factory run first")

    def _log_dir(self, stage):
        try:
            cid = uuid.UUID(stage.get("conversation_id") or "").hex
        except ValueError:
            return None
        root = self.path.parent / "conversations"
        expected = root / cid / "events"
        candidate = Path(stage.get("log_path") or expected)
        # Only this conversation's SDK events are readable, never arbitrary files.
        if candidate != expected or not expected.is_dir():
            return None
        if any(p.is_symlink() for p in (root, expected.parent, expected)):
            return None
        if any(p.is_symlink() for p in expected.rglob('*')):
            return None
        return expected

    def _activity(self, stage):
        candidates = [stage.get('updated_at')]
        if stage["status"] == "running" and (path := self._log_dir(stage)):
            candidates.extend(p.stat().st_mtime for p in path.glob('*.json') if p.is_file())
        return max((t for v in candidates if (t := timestamp(v)) is not None), default=None)

    def snapshot(self, job_id=None):
        now = timestamp(time.time())
        # A new read transaction on every refresh; never initialize/migrate via StateStore.
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

            def rows(table):
                return [dict(r) for r in db.execute(f'SELECT * FROM {table}')] if table in tables else []

            hashes = [(r['length'], r['digest']) for r in rows('redactions')]
            redactor = Redactor(hashes, [dict(os.environ)], cache=self.redaction_cache)
            jobs = {r['job_id']: r for r in rows('jobs')}
            records = {r['job_id']: r for r in rows('runs')}
            deliveries = {r['job_id']: json.loads(r['data']) for r in rows('deliveries')}
            stages = rows('stages')
            attempts = defaultdict(list)
            if job_id is not None and 'attempts' in tables:
                for row in db.execute('SELECT rowid, * FROM attempts ORDER BY rowid'):
                    attempt = dict(row)
                    rowid = attempt.pop('rowid')
                    attempts[attempt['job_id'], attempt['stage']].append((rowid, attempt))
            events = rows('stage_events') if job_id is not None else []
        runs, navigation = [], []
        for jid in sorted(jobs.keys() | records.keys() | deliveries.keys()):
            if job_id is not None and jid != job_id and run_key(jid) != job_id:
                continue
            job, record, delivery = jobs.get(jid, {}), records.get(jid, {}), deliveries.get(jid, {})
            parts = sorted((r for r in stages if r['job_id'] == jid), key=lambda r: r['seq'])
            active = next((r for r in parts if r['status'] in ('running', 'blocked')), None)
            stage_status = ('blocked' if any(r['status'] == 'blocked' for r in parts) else
                            'completed' if parts and all(r['status'] == 'completed' for r in parts) else
                            'running' if any(r['status'] == 'running' for r in parts) else 'pending')
            delivery_running = bool(delivery and record.get('status') == 'running')
            status = ('running' if delivery_running else
                      delivery.get('status') or record.get('status') or stage_status)
            if status == 'pending' and parts:
                status = stage_status
            # Delivery completion includes checks and publication, not just agent stages.
            if delivery and status == 'pending':
                status = 'running'
            activity = [record.get('updated_at'), delivery.get('updated_at'), job.get('created_at')]
            activity.extend(self._activity(r) for r in parts)
            updated = max((t for v in activity if (t := timestamp(v)) is not None), default=None)
            started = next((r['created_at'] for r in (record, job, delivery)
                            if r.get('created_at') is not None), None)
            end = record.get('finished_at')
            finished = timestamp(end) if end is not None else (
                updated if status in ('completed', 'published', 'dry-run', 'blocked') else now)
            inactive = duration(updated, now)
            if status == 'running' and inactive is not None and inactive >= self.stale_after:
                status = 'stale'

            record_issue = record.get('source_kind') == 'issue'
            kind = 'issue' if delivery or record_issue else (
                'brief' if record.get('source_kind') == 'manual' else 'unknown')
            source = delivery.get('issue') or (record.get('source_ref') if record_issue else None)
            source_url = scm_url(source)
            delivery_draft = delivery.get('draft_url')
            draft = delivery_draft or record.get('draft_url')
            draft_url = scm_url(draft)
            branch = delivery.get('branch') or record.get('branch')
            branch_url, components = branch_candidate(
                delivery, draft_url if delivery_draft else None, source_url)
            navigation.append((kind, source if source_url else None,
                               draft if draft_url else None, branch, branch_url, components))

            run = {
                'job_id': jid, 'project': record.get('project') or job.get('project') or jid.split(':')[0],
                'source': {'parent': record.get('parent')},
                'status': status,
                'current_stage': (record.get('current_stage') or delivery.get('phase') if delivery_running
                                  and all(r['status'] == 'completed' for r in parts) else
                                  active['stage'] if active else record.get('current_stage')),
                'started_at': started, 'updated_at': updated, 'last_activity': updated,
                'elapsed_seconds': duration(timestamp(started), finished),
                'inactive_seconds': inactive,
                'error_code': (None if delivery_running else delivery.get('error_code') if delivery else record.get('error_code') or
                               (active.get('error_code') if active else None)),
                'error': (None if delivery_running else delivery.get('error') if delivery else record.get('error') or
                          (active.get('error') if active else None)),
            }
            if job_id is not None:
                run['checks'] = delivery.get('checks')
                run['stages'] = parts
                for part in parts:
                    part.pop('log_path', None)  # filesystem paths are not an API contract
                    part['tokens'] = json.loads(part['tokens']) if part.get('tokens') else None
                    end = part.get('finished_at')
                    part['duration_seconds'] = duration(
                        timestamp(part.get('started_at')), now if end is None else timestamp(end))
                    part['attempt_history'] = [row for _, row in attempts[jid, part['stage']]]
                    part['events'] = []
                    for event in events:
                        if event['job_id'] == jid and event['stage'] == part['stage']:
                            item = {**event, 'data': json.loads(event['data'])}
                            item['data'].pop('log_path', None)
                            if item['data'].get('tokens'):
                                item['data']['tokens'] = json.loads(item['data']['tokens'])
                            part['events'].append(item)
            runs.append(run)
        result = redactor.clean(runs, redact_keys=False)
        if not isinstance(result, list):
            return []
        for cleaned, candidates in zip(result, navigation):
            if not isinstance(cleaned, dict):
                continue
            # Existing evidence spends the response budget before any navigation check.
            kind, source, draft, branch, branch_url, components = candidates
            parent = cleaned['source']
            cleaned['source'] = {
                'kind': kind,
                'ref': clean_link(redactor, source),
                'parent': parent['parent'] if isinstance(parent, dict) else parent,
            }
            cleaned['draft_url'] = clean_link(redactor, draft)
            cleaned['branch'] = clean_branch(redactor, branch)
            cleaned['branch_url'] = (
                clean_link(redactor, branch_url)
                if cleaned['draft_url'] and branch_url and cleaned['branch'] == branch
                and all(clean_link(redactor, component) for component in components)
                else None
            )

        for original, cleaned in zip(runs, result):
            if not isinstance(cleaned, dict):
                continue
            # Opaque navigation handles keep redacted display identifiers usable.
            cleaned['run_key'] = run_key(original['job_id'])
            clean_times(cleaned, 'started_at', 'updated_at', 'last_activity')
            if not isinstance(cleaned.get('stages'), list):
                continue
            for part, clean_part in zip(original.get('stages', []), cleaned.get('stages', [])):
                if not isinstance(clean_part, dict):
                    continue
                key = clean_part['stage_key'] = stage_key(original['job_id'], part['stage'])
                clean_times(clean_part, 'started_at', 'finished_at', 'updated_at')
                history = clean_part['attempt_history']
                if isinstance(history, list):
                    for (rowid, _), row in zip(attempts[original['job_id'], part['stage']], history):
                        if isinstance(row, dict):
                            row['attempt_key'] = hashlib.sha256(f'{key}:{rowid}'.encode()).hexdigest()
                            clean_times(row, 'at')
                if isinstance(clean_part['events'], list):
                    for event in clean_part['events']:
                        if isinstance(event, dict):
                            clean_times(event, 'at')
                            if isinstance(event['data'], dict):
                                clean_times(event['data'], 'started_at', 'finished_at')
        return json_finite([run for run in result if isinstance(run, dict)])

    def tail(self, job_id, stage):
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            actual = next((r[0] for r in db.execute('SELECT DISTINCT job_id FROM stages')
                           if r[0] == job_id or run_key(r[0]) == job_id), None)
            row = next((r for r in db.execute('SELECT * FROM stages WHERE job_id=?', (actual,))
                        if stage_key(actual, r['stage']) == stage or r['stage'] == stage
                        or str(r['seq']) == stage), None)
            if row is None:
                return None
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            hashes = list(db.execute('SELECT length,digest FROM redactions')) if 'redactions' in tables else []
        path = self._log_dir(dict(row))
        if path is None:
            return {'events': [], 'available': False}
        # Fresh SDK reader avoids its per-instance file cache hiding new events.
        source = BoundedLogStore(str(path.parent))
        events = EventLog(source)[-200:]
        # Expose event content, never serialized agent settings, secrets or environment maps.
        redactor = Redactor(hashes, [dict(os.environ)], cache=self.redaction_cache)
        # Spend a cold-cache response budget on the newest activity first.
        data = redactor.clean([{'kind': e.kind, 'timestamp': e.timestamp,
                               'text': json.dumps(e.model_dump(mode='json', exclude={'llm_usage'}))}
                              for e in reversed(events)], redact_keys=False)
        return {'events': data[::-1], 'available': True,
                'truncated': source.omitted or redactor.omissions > 0}

    def agents(self):
        profiles = []
        for name, profile in self.config.profiles.items():
            ready, code, message = True, None, None
            try:
                check_profile(name, profile)
            except StageBlocked as exc:
                ready, code, message = False, exc.code, str(exc)
            profiles.append({'name': name, 'kind': profile.kind, 'model': profile.model,
                             'provider': getattr(profile, 'provider', None), 'ready': ready,
                             'error_code': code, 'error': message})
        projects = {name: {role: {'profile': a.profile, 'model': a.model or
                                self.config.profiles[a.profile].model}
                           for role, a in p.roles.items()} for name, p in self.config.projects.items()}
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            hashes = list(db.execute('SELECT length,digest FROM redactions')) if 'redactions' in tables else []
        redactor = Redactor(hashes, [dict(os.environ)], cache=self.redaction_cache)
        projects = {redactor.text(p): {redactor.text(r): a for r, a in roles.items()}
                    for p, roles in projects.items()}
        return redactor.clean({'profiles': profiles, 'projects': projects}, redact_keys=False)


def notify_macos(status):
    if sys.platform != 'darwin':
        return
    # Fixed text only: no task, log, environment or agent-controlled AppleScript.
    message = {'blocked': 'A factory run is blocked.', 'stale': 'A factory run has gone stale.',
               'completed': 'A factory run has finished.', 'published': 'A factory draft is published.',
               'dry-run': 'A factory dry run has finished.'}[status]
    try:
        subprocess.run(['osascript', '-e', f'display notification "{message}" with title "oh-factory"'],
                       capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


class Notifications:
    def __init__(self, dashboard, send=notify_macos):
        self.dashboard, self.send = dashboard, send
        self.previous = {r['run_key']: r['status'] for r in dashboard.snapshot()}

    def poll(self):
        for run in self.dashboard.snapshot():
            jid, status = run['run_key'], run['status']
            if self.previous.get(jid) != status and status in (
                'blocked', 'stale', 'completed', 'published', 'dry-run'
            ):
                self.send(status)
            self.previous[jid] = status


def make_server(dashboard, host='127.0.0.1', port=8080, allow_remote=False, notifications=True):
    if not 0 <= port <= 65535:
        raise ConfigError('port must be between 0 and 65535')
    host = '127.0.0.1' if host == 'localhost' else host
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ConfigError('host must be a numeric IP address or localhost') from None
    if not address.is_loopback and not allow_remote:
        raise ConfigError('non-loopback bind requires --allow-remote')

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # request URLs may contain secrets

        def send_error(self, code, message=None, explain=None):
            self.reply(code, {'error': 'Request rejected'})

        def reply(self, code, data, content_type='application/json; charset=utf-8', *, allow_nan=True):
            body = data if isinstance(data, bytes) else json.dumps(data, allow_nan=allow_nan).encode()
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

        def do_GET(self):
            allowed = {host, str(self.server.server_address[0]), 'localhost'}
            try:
                request_host = urlsplit('//' + self.headers.get('Host', '')).hostname
                if request_host not in allowed and not allow_remote:
                    self.reply(403, {'error': 'Host refused'})
                    return
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                if url.path in ('/', '/app.js', '/style.css'):
                    name, kind = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'),
                                  '/style.css': ('style.css', 'text/css')}[url.path]
                    self.reply(200, (Path(__file__).parent / 'static' / name).read_bytes(), kind + '; charset=utf-8')
                    return
                if url.path == '/api/runs':
                    data = dashboard.snapshot()
                elif url.path == '/api/run':
                    data = dashboard.snapshot(query.get('id', [''])[0])
                    data = data[0] if data else None
                elif url.path == '/api/log':
                    data = dashboard.tail(query.get('id', [''])[0], query.get('stage', [''])[0])
                elif url.path == '/api/agents':
                    data = dashboard.agents()
                else:
                    data = None
                self.reply(200 if data is not None else 404, data if data is not None else {'error': 'Not found'},
                           allow_nan=url.path not in ('/api/run', '/api/runs'))
            except (OSError, sqlite3.Error, ValueError):
                self.reply(503, {'error': 'State temporarily unavailable'})

        do_HEAD = do_GET

        def reject(self):
            self.reply(405, {'error': 'Read-only dashboard'})

        do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = reject

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if address.version == 6 else socket.AF_INET

        def service_actions(self):
            if self.notifier and time.monotonic() >= self.next_poll:
                self.next_poll = time.monotonic() + 2
                try:
                    self.notifier.poll()
                except (OSError, sqlite3.Error, ValueError):
                    pass

    server = Server((host, port), Handler)
    server.notifier = Notifications(dashboard) if notifications else None
    server.next_poll = time.monotonic() + 2
    return server
