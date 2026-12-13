"""Read-only factory view. Execution and event decoding belong to the SDK."""

from __future__ import annotations

from .state import governing_lease

import errno
import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from collections import defaultdict
from contextlib import ExitStack, closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import get_ident
from urllib.parse import parse_qs, quote, unquote, urlsplit

from openhands.sdk.conversation import event_store
from openhands.sdk.conversation.persistence_const import EVENT_NAME_RE
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.io import LocalFileStore

from .auth import check_profile
from .errors import ConfigError, StageBlocked
from .redaction import (
    JSON_OMITTED, MAX_OUTPUT_TEXT, MAX_TEXT, OMITTED, STORED_DELIVERY_LIMIT, STORED_OMISSIONS,
    STORED_OUTPUT_LIMIT, STORED_TEXT_LIMIT, STORED_TEXT_UNAVAILABLE,
    RedactionCache, Redactor, check_json_depth,
)


MAX_LOG_ENTRIES = 4096
MAX_EVENT_BYTES = 32768
MAX_DELIVERY_BYTES = 1024 * 1024
MAX_DETAIL_BYTES_PER_COLUMN = 262144
OUTPUT_PREVIEW = 6144
OUTPUT_WINDOWS = 1024 * 1024

LOG_REASONS = {
    'absent': 'No log capture recorded.',
    'unsafe': 'Log path is unsafe.',
    'directory-limit': 'Log directory exceeds the dashboard entry limit.',
    'read-error': 'Log files could not be read. Retrying on refresh.',
    'decode-error': 'A captured SDK event could not be decoded. Retrying on refresh.',
    'omitted': 'Some log content was omitted by dashboard size or redaction limits.',
}


class LogUnavailable(Exception):
    pass


def log_result(state, events=(), *, truncated=False, readable_events=0):
    return {
        'state': state, 'reason': LOG_REASONS.get(state), 'events': list(events),
        'available': state == 'available' or bool(events),
        'retryable': state in ('read-error', 'decode-error'), 'truncated': truncated,
        'readable_events': readable_events,
    }


class BoundedLogStore(LocalFileStore):
    """Give the SDK a bounded, read-only view of an already opened directory."""

    def __init__(self, path, directory):
        # LocalFileStore.__init__ would create the root if it vanished during a read.
        self.root = str(path.parent)
        self.directory = directory
        self.paths = {}
        with os.scandir(directory) as entries:
            for count, entry in enumerate(entries, 1):
                if count > MAX_LOG_ENTRIES:
                    raise LogUnavailable('directory-limit')
                if entry.is_symlink():
                    raise LogUnavailable('unsafe')
                if EVENT_NAME_RE.fullmatch(entry.name):
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        raise LogUnavailable('unsafe')
                    self.paths[f'events/{entry.name}'] = info.st_mtime

    def list(self, path):
        return list(self.paths) if path == 'events' else []

    def read(self, path):
        if path not in self.paths:
            raise LogUnavailable('read-error')
        name = Path(self.get_full_path(path)).name
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
        except FileNotFoundError:
            raise LogUnavailable('read-error') from None
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise LogUnavailable('unsafe')
            if info.st_size > MAX_EVENT_BYTES:
                raise LogUnavailable('omitted')
            raw = source.read(MAX_EVENT_BYTES + 1)
        if len(raw) > MAX_EVENT_BYTES:
            raise LogUnavailable('omitted')
        return raw.decode('utf-8')

    def write(self, *args, **kwargs):
        raise PermissionError('Dashboard event storage is read-only')

    delete = lock = write


def read_text(db, table, column, rowid, kind, remaining, encoding):
    if kind == 'null':
        return None
    if rowid is None or kind != 'text' or not hasattr(db, 'blobopen'):
        return STORED_TEXT_UNAVAILABLE
    try:
        with db.blobopen(table, column, rowid, readonly=True) as blob:
            size = len(blob)
            if table == 'deliveries':
                if size > MAX_DELIVERY_BYTES:
                    return STORED_DELIVERY_LIMIT
            elif table == 'stages' and column == 'output':
                if size > MAX_OUTPUT_TEXT:
                    return STORED_OUTPUT_LIMIT
            elif size > MAX_TEXT:
                return STORED_TEXT_LIMIT
            if size > remaining:
                return OMITTED
            return blob.read().decode(encoding)
    except (sqlite3.Error, UnicodeError):
        return STORED_TEXT_UNAVAILABLE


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

    @contextmanager
    def _log_store(self, stage):
        if not stage.get('conversation_id'):
            raise LogUnavailable('unsafe' if stage.get('log_path') else 'absent')
        try:
            cid = uuid.UUID(stage['conversation_id']).hex
        except (ValueError, AttributeError, TypeError):
            raise LogUnavailable('unsafe') from None
        components = ('conversations', cid, 'events')
        expected = self.path.parent.joinpath(*components)
        if stage.get('log_path') and stage['log_path'] != str(expected):
            raise LogUnavailable('unsafe')
        # Open every component without following links, including during directory replacement.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            directory = os.open(self.path.parent, flags)
            stack.callback(os.close, directory)
            for component in components:
                try:
                    directory = os.open(component, flags, dir_fd=directory)
                except FileNotFoundError:
                    raise LogUnavailable('absent') from None
                except OSError as failure:
                    if failure.errno in (errno.ENOTDIR, errno.ELOOP):
                        raise LogUnavailable('unsafe') from None
                    raise
                stack.callback(os.close, directory)
            yield BoundedLogStore(expected, directory)

    def _activity(self, stage):
        candidates = [stage.get('updated_at')]
        if stage['status'] == 'running':
            try:
                with self._log_store(stage) as source:
                    candidates.extend(source.paths.values())
            except (LogUnavailable, OSError):
                pass
        return max((t for v in candidates if (t := timestamp(v)) is not None), default=None)

    def snapshot(self, job_id=None):
        now = timestamp(time.time())
        # A new read transaction on every refresh; never initialize/migrate via StateStore.
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            tables = {r['name']: not r['wr'] for r in db.execute('PRAGMA main.table_list')
                      if r['type'] == 'table'}
            if job_id is not None:
                keys = ('jobs', 'runs', 'deliveries')
                actual = job_id
                for table in keys:
                    if table in tables:
                        match = next((r[0] for r in db.execute(f'SELECT job_id FROM {table}')
                                      if r[0] == job_id or run_key(r[0]) == job_id), None)
                        if match is not None:
                            actual = match
                            break

            encoding = db.execute('PRAGMA encoding').fetchone()[0]

            def rows(table, *, exclude=(), text_fields=()):
                if table not in tables:
                    return
                columns = [r['name'] for r in db.execute(f'PRAGMA table_info({table})')]
                fields = [f for f in text_fields if f in columns]
                select = ['"' + c.replace('"', '""') + '"' for c in columns
                          if c not in exclude and c not in fields]
                select.extend(f'typeof({f}) AS {f}' for f in fields)
                select.append('rowid AS _rowid' if tables[table] else 'NULL AS _rowid')
                where = job_id is not None and table not in ('redactions', 'leases')
                query = f'SELECT {", ".join(select)} FROM {table}'
                if where:
                    query += ' WHERE job_id=?'
                if table in ('attempts', 'stage_events'):
                    query += ' ORDER BY _rowid'
                limit = MAX_DELIVERY_BYTES if table == 'deliveries' else MAX_DETAIL_BYTES_PER_COLUMN
                remaining = dict.fromkeys(fields, limit)
                for record in db.execute(query, (actual,) if where else ()):
                    row = dict(record)
                    rowid = row.pop('_rowid')
                    for field in fields:
                        value = read_text(db, table, field, rowid, row[field],
                                          remaining[field] if where else limit, encoding)
                        if value not in (None, *STORED_OMISSIONS):
                            remaining[field] -= len(value.encode(encoding))
                        row[field] = value
                    yield rowid, row

            hashes = [(r['length'], r['digest']) for _, r in rows('redactions')]
            redactor = Redactor(hashes, [dict(os.environ)], cache=self.redaction_cache)
            jobs = {r['job_id']: r for _, r in rows('jobs', exclude=('task',))}
            records = {r['job_id']: r for _, r in rows('runs', text_fields=('error',))}
            archives = {r['job_id']: r for _, r in rows('run_archives', text_fields=('resolved_by', 'reason'))}
            leased = {r['job_id'] for _, r in rows('leases')
                      if (expiry := timestamp(r.get('expires'))) is not None and expiry > now}
            deliveries = {}
            for _, row in rows('deliveries', text_fields=('data',)):
                value = row['data']
                if value not in STORED_OMISSIONS:
                    try:
                        value = json.loads(value)
                        check_json_depth(value)
                    except (ValueError, RecursionError, TypeError):
                        value = JSON_OMITTED
                deliveries[row['job_id']] = value if isinstance(value, dict) else {'checks': value}
            detail_fields = ('output', 'tokens') if job_id is not None else ()
            stages = [r for _, r in rows('stages', exclude=() if detail_fields else ('output', 'tokens'),
                                         text_fields=(*detail_fields, 'error', 'log_path'))]
            attempts = defaultdict(list)
            events = defaultdict(list)
            if job_id is not None:
                for rowid, row in rows('attempts', text_fields=('detail',)):
                    attempts[row['job_id'], row['stage']].append((rowid, row))
                for _, row in rows('stage_events', text_fields=('data',)):
                    events[row['job_id'], row['stage']].append(row)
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
            archive = archives.get(jid)
            archived_at = timestamp(archive.get('archived_at')) if archive else None
            archived = bool(archived_at is not None and updated is not None and updated <= archived_at
                            and jid not in leased and status != 'running'
                            and not any(r['status'] == 'running' for r in parts))
            started = next((r['created_at'] for r in (record, job, delivery)
                            if r.get('created_at') is not None), None)
            end = record.get('finished_at')
            finished = timestamp(end) if end is not None else (
                updated if status in ('completed', 'published', 'dry-run', 'blocked') else now)
            inactive = duration(updated, now)
            stale_reason = None
            governed = bool(delivery or record.get('source_kind') == 'issue'
                            or governing_lease(jid) != jid
                            or re.fullmatch(r'autofix:.*:scan', jid, flags=re.DOTALL))
            if status == 'running' and governed and governing_lease(jid) not in leased:
                status, stale_reason = 'stale', 'lease_missing'
            elif status == 'running' and inactive is not None and inactive >= self.stale_after:
                status, stale_reason = 'stale', 'inactive'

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
                'stale_reason': stale_reason,
                'stale_message': 'no live lease; worker exit not proven' if stale_reason == 'lease_missing' else None,
                'archived': archived,
                'archive': archive if archived else None,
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
            from .review_progress import progress
            run['review_progress'] = progress(delivery)
            if job_id is not None:
                run['checks'] = delivery.get('checks')
                run['interrupted_items'] = delivery.get('interrupted_items', [])
                run['recovery'] = delivery.get('recovery')
                run['stages'] = parts
                for part in parts:
                    part.pop('log_path', None)  # filesystem paths are not an API contract
                    end = part.get('finished_at')
                    part['duration_seconds'] = duration(
                        timestamp(part.get('started_at')), now if end is None else timestamp(end))
                    part['attempt_history'] = [row for _, row in attempts[jid, part['stage']]]
                    part['events'] = events[jid, part['stage']]
            runs.append(run)
        # Reserve bounded work for output independently of the metadata response pass.
        outputs = {}
        output_windows = OUTPUT_WINDOWS * 2
        for run in runs:
            for part in run.get('stages', ()):
                output = part.pop('output', None)
                status = 'absent'
                if output is not None:
                    if output not in STORED_OMISSIONS:
                        field = Redactor(redactor.policy, cache=self.redaction_cache,
                                         max_text=MAX_OUTPUT_TEXT)
                        field.remaining_text = MAX_OUTPUT_TEXT * 2
                        field.remaining_windows = min(OUTPUT_WINDOWS, output_windows)
                        windows = field.remaining_windows
                        output = field.clean(output)
                        output_windows -= windows - field.remaining_windows
                        if field.omissions:
                            output = JSON_OMITTED if JSON_OMITTED in output else OMITTED
                    status = 'omitted' if output in (*STORED_OMISSIONS, JSON_OMITTED) else 'complete'
                    if status == 'complete' and len(output) > OUTPUT_PREVIEW:
                        output = output[:OUTPUT_PREVIEW]
                        status = 'preview'
                outputs[run['job_id'], part['stage']] = (output, status)
                part['tokens'] = redactor.json_record(part.get('tokens'))
                for event in part['events']:
                    data = event['data'] = redactor.json_record(event['data'])
                    if isinstance(data, dict):
                        data.pop('log_path', None)
                        if 'tokens' in data and not isinstance(data['tokens'], dict):
                            data['tokens'] = redactor.json_record(data['tokens'])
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
            # Computed routing metadata must stay boolean after text redaction.
            cleaned['archived'] = original['archived']
            if isinstance(cleaned.get('archive'), dict):
                resolution = original['archive']['resolved_by']
                cleaned['archive']['resolved_by'] = clean_link(redactor, resolution) if scm_url(resolution) else None
            # Opaque navigation handles keep redacted display identifiers usable.
            cleaned['run_key'] = run_key(original['job_id'])
            clean_times(cleaned, 'started_at', 'updated_at', 'last_activity')
            if not isinstance(cleaned.get('stages'), list):
                continue
            for part, clean_part in zip(original.get('stages', []), cleaned.get('stages', [])):
                if not isinstance(clean_part, dict):
                    continue
                key = clean_part['stage_key'] = stage_key(original['job_id'], part['stage'])
                clean_part['output'], clean_part['output_status'] = outputs[original['job_id'], part['stage']]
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
            db.execute('BEGIN')
            tables = {r['name']: not r['wr'] for r in db.execute('PRAGMA main.table_list')
                      if r['type'] == 'table'}
            if 'stages' not in tables:
                return None
            actual = next((r[0] for r in db.execute('SELECT DISTINCT job_id FROM stages')
                           if r[0] == job_id or run_key(r[0]) == job_id), None)
            columns = {r['name'] for r in db.execute('PRAGMA table_info(stages)')}
            log_kind = 'typeof(log_path)' if 'log_path' in columns else "'null'"
            rowid = 'rowid' if tables['stages'] else 'NULL'
            query = f'SELECT stage,seq,conversation_id,{log_kind},{rowid} FROM stages WHERE job_id=?'
            row = next((r for r in db.execute(query, (actual,))
                        if stage_key(actual, r['stage']) == stage or r['stage'] == stage
                        or str(r['seq']) == stage), None)
            if row is None:
                return None
            encoding = db.execute('PRAGMA encoding').fetchone()[0]
            log_path = read_text(db, 'stages', 'log_path', row[4], row[3], MAX_TEXT, encoding)
            selected = {'conversation_id': row['conversation_id'], 'log_path': log_path}
            hashes = list(db.execute('SELECT length,digest FROM redactions')) if 'redactions' in tables else []
        try:
            with self._log_store(selected) as source:
                return self._read_tail(source, hashes)
        except LogUnavailable as failure:
            return log_result(failure.args[0])
        except OSError:
            return log_result('read-error')

    def _read_tail(self, source, hashes):
        # The SDK can include filenames and validation messages in warnings.
        # Filter only records originating in this request's SDK read.
        thread = get_ident()

        def private(_record):
            return get_ident() != thread

        event_store.logger.addFilter(private)
        try:
            log = event_store.EventLog(source)
            redactor = Redactor(hashes, [dict(os.environ)], cache=self.redaction_cache)
            states, data, readable_events = set(), [], 0
            # Spend a cold-cache response budget on the newest activity first.
            for index in range(len(log) - 1, max(-1, len(log) - 201), -1):
                try:
                    event = log[index]
                    if (isinstance(event, ConversationErrorEvent)
                            and event.code == event_store.UNREADABLE_EVENT_FILE_CODE):
                        raise LogUnavailable('decode-error')
                    text = event.model_dump_json(exclude={'llm_usage'})
                except LogUnavailable as failure:
                    state = failure.args[0]
                except OSError as failure:
                    state = 'unsafe' if failure.errno == errno.ELOOP else 'read-error'
                except (ValueError, RecursionError):
                    state = 'decode-error'
                else:
                    data.append(redactor.clean({
                        'kind': event.kind, 'timestamp': event.timestamp, 'text': text,
                    }, redact_keys=False))
                    readable_events += 1
                    continue
                states.add(state)
                data.append({'kind': 'ConversationErrorEvent', 'timestamp': None,
                             'text': f'UnreadableEventFile: {LOG_REASONS[state]}'})
        finally:
            event_store.logger.removeFilter(private)
        if 'unsafe' in states:
            return log_result('unsafe')
        truncated = 'omitted' in states or redactor.omissions > 0
        state = next((s for s in ('read-error', 'decode-error') if s in states), None)
        return log_result(state or ('omitted' if truncated else 'available'), reversed(data),
                          truncated=truncated, readable_events=readable_events)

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
                                self.config.profiles[a.profile].model,
                                'fallbacks': [{'profile': fallback,
                                               'model': self.config.profiles[fallback].model}
                                              for fallback in self.config.profile_chain(
                                                  a.profile, a.fallback)[1:]]}
                           for role, a in p.roles.items()} for name, p in self.config.projects.items()}
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            hashes = list(db.execute('SELECT length,digest FROM redactions')) if 'redactions' in tables else []
        redactor = Redactor(hashes, [dict(os.environ)], cache=self.redaction_cache)
        projects = {redactor.text(p): {redactor.text(r): a for r, a in roles.items()}
                    for p, roles in projects.items()}
        result = redactor.clean({'profiles': profiles, 'projects': projects}, redact_keys=False)
        # Computed readiness must not become a truthy redaction marker.
        for original, cleaned in zip(profiles, result['profiles']):
            if isinstance(cleaned, dict):
                cleaned['ready'] = original['ready']
        return result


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
