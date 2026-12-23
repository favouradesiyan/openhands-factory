"""Supervised manual workspace admission and operator-attested recovery."""

import fcntl
import hashlib
import json
import os
import stat
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .errors import ConfigError, StageBlocked
from .lease import Lease

MAX_ENTRIES = 100_000
MAX_BYTES = 1 << 30


class ManualLease(Lease):
    """The exact state this coordinator may mutate, checked inside each write."""

    record = None
    cooldown = None
    failure_metadata = None
    failed_result = None


@contextmanager
def admission(store, job, seconds):
    owner = uuid.uuid4().hex
    with ExitStack() as stack:
        if store.path == ":memory:":
            if not store.manual_lock.acquire(blocking=False):
                raise StageBlocked("another manual coordinator is active", "LeaseActive")
            stack.callback(store.manual_lock.release)
        else:
            try:
                fd = os.open(store.path + ".manual.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StageBlocked("another manual coordinator is active", "LeaseActive") from None
            except OSError as exc:
                raise ConfigError(f"cannot lock manual state: {exc}") from exc
        if not store.claim(job, owner, seconds):
            state = store.manual(job)
            if state and state["operation"]:
                raise drain(job, "unsettled manual writer with active lease")
            raise StageBlocked("job has an active lease", "LeaseActive")
        with ManualLease(store, job, owner, seconds) as lease:
            lease.record = store.manual(job)
            yield lease


def drain(job, message):
    error = StageBlocked(f"{message}. Drain workers and reconcile-interrupted for {job!r}",
                         "WorkspaceDrainRequired")
    error.manual_job = job
    return error


def identity(path):
    try:
        root = Path(path).expanduser().resolve(strict=True)
        info = root.stat()
        if stat.S_ISDIR(info.st_mode):
            return dict(path=str(root), device=info.st_dev, inode=info.st_ino)
    except (OSError, RuntimeError):
        pass
    raise ConfigError("manual workspace must be an existing directory. Restore its identity or retire after drain")


def overlaps(a, b):
    if a.is_relative_to(b) or b.is_relative_to(a):
        return True
    # Case-insensitive filesystems can spell the same directory multiple ways.
    return (any(p.exists() and a.samefile(p) for p in (b, *b.parents))
            or b.exists() and any(b.samefile(p) for p in a.parents))


def workspace(cfg, store, project, lease, manifest_path=None, *, migrating=False):
    job = lease.job_id
    binding = identity(cfg.projects[project].workspace)
    root = Path(binding["path"])
    if lease.record and lease.record["binding"] != binding:
        raise drain(job, "restore original workspace path and identity or retire after drain")
    git = root / ".git"
    if git.is_symlink() or git.exists() and not git.is_dir():
        raise ConfigError("manual recovery requires a contained .git directory. Preserve files and retire after drain")
    outside = [cfg._config_path, manifest_path]
    if store.path != ":memory:":
        outside.extend([store.path, store.path + ".manual.lock"])
    if any(p and overlaps(root, Path(p).resolve()) for p in outside):
        raise ConfigError("keep config, database, lock and manifest outside the manual workspace")
    managed = [Path(p.workspace).expanduser().resolve() / ".oh-factory-workspaces"
               for p in cfg.projects.values() if p.scm or p.autofix.enabled]
    managed.extend(store.managed_paths())
    if any(overlaps(root, p.resolve()) for p in managed):
        raise ConfigError("use a dedicated manual workspace outside managed checkout and scan roots")
    # Without a record, only reconcile reaches here, and only for a legacy bind.
    legacy = lease.record.get("legacy_bind", False) if lease.record else migrating
    for other, record in store.manual_reservations():
        if other == job:
            continue
        saved = record["binding"]
        path = Path(saved["path"])
        try:
            displaced = identity(path) != saved
        except ConfigError:
            displaced = True
        shared = legacy and record.get("legacy_bind") and not record["operation"] and saved == binding
        if displaced or not shared and overlaps(root, path):
            raise drain(other, "overlapping or displaced manual workspace")
    if not migrating and lease.record and lease.record["receipt"]:
        if fingerprint(binding) != lease.record["receipt"]["fingerprint"]:
            raise drain(job, "workspace changed since inspection")
    return binding


def fingerprint(binding):
    """Walk via directory descriptors. Never invoke Git or follow a symlink."""
    digest = hashlib.sha256()
    count = size = 0

    def checked(condition):
        if not condition:
            raise ConfigError("unsafe, changed or oversized workspace. Preserve files and retire after drain")

    def stamp(s):
        checked(s.st_dev == binding["device"])
        return s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns

    def visit(parent, name, relative):
        nonlocal count, size
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        before = stamp(info)
        mode = info.st_mode
        count += 1
        checked(count <= MAX_ENTRIES)
        checked(name != ".git" or stat.S_ISDIR(mode))
        digest.update(os.fsencode(relative) + b"\0" + str(mode).encode() + b"\0")
        if stat.S_ISLNK(mode):
            digest.update(os.fsencode(os.readlink(name, dir_fd=parent)) + b"\0")
        else:
            directory = stat.S_ISDIR(mode)
            checked(directory or stat.S_ISREG(mode))
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(name, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
            try:
                checked(stamp(os.fstat(fd)) == before)
                if directory:
                    names = []
                    with os.scandir(fd) as entries:
                        for entry in entries:
                            names.append(entry.name)
                            checked(count + len(names) <= MAX_ENTRIES)
                    for child in sorted(names, key=os.fsencode):
                        visit(fd, child, relative + "/" + child)
                else:
                    size += info.st_size
                    checked(size <= MAX_BYTES)
                    digest.update(str(info.st_size).encode() + b"\0")
                    remaining = info.st_size
                    while remaining:
                        chunk = os.read(fd, min(remaining, 1 << 20))
                        checked(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
                    checked(not os.read(fd, 1))
                checked(stamp(os.fstat(fd)) == before)
            finally:
                os.close(fd)
        checked(stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) == before)

    try:
        checked(identity(binding["path"]) == binding)
        visit(None, binding["path"], "")
        checked(identity(binding["path"]) == binding)
    except (OSError, RecursionError) as exc:
        raise ConfigError("cannot inspect workspace. Preserve files and retire after drain") from exc
    return digest.hexdigest()


def reconcile(cfg, store, project, job, manifest=None, *, retire=False, manifest_path=None):
    if project not in cfg.projects or not store.is_manual(job):
        raise ConfigError("expected an existing manual job and project")
    if manifest is not None:
        if retire or not isinstance(manifest, dict):
            raise ConfigError("use --retire only with a manual --plan")
        retire = manifest.get("action") == "retire"
        attestation = manifest.get("worker_drain")
        if (not isinstance(attestation, dict) or attestation.get("confirmed") is not True
                or set(attestation) != {"confirmed", "stopped_by", "evidence"}
                or not all(isinstance(s, str) and s.strip() for s in
                           (manifest.get("reason"), attestation.get("stopped_by"), attestation.get("evidence")))
                or not isinstance(manifest.get("findings"), str)):
            raise ConfigError("supply a reason and confirmed worker drain with stopped_by and evidence")
    with admission(store, job, cfg.projects[project].lease_seconds) as lease:
        state = lease.record
        snapshot = store.manual_snapshot(job)
        if not snapshot["jobs"] or snapshot["jobs"][0]["project"] != project:
            raise ConfigError("unknown manual job for this project")
        if state:
            unfinished = any(r["status"] != "completed" for r in snapshot["stages"])
            if state["retired"] or not (state["operation"] or state["receipt"] or retire and unfinished):
                raise ConfigError("no unsettled manual work")
        elif not store.legacy_manual(job):
            raise ConfigError("no dispatched legacy work to reconcile")
        operation = state and state["operation"]
        rows = sorted(snapshot["stages"], key=lambda r: r["seq"])
        stage = next((r for r in rows if r["stage"] == operation["stage"]), None) if operation else next(
            (r for r in rows if r["status"] != "completed"), None)
        if not retire and [(r["stage"], r["role"]) for r in rows] != [
                (s.name, s.role) for s in cfg.projects[project].stages]:
            raise ConfigError("restore the original manual stage sequence or retire after drain")
        if operation and (not stage or stage["attempts"] != operation["attempt"]
                          or operation["generation"] != state["generation"] or stage["status"] == "completed"):
            raise ConfigError("operation does not match saved attempt")
        if not retire and not state and manifest is not None and manifest.get("historical_workspace") is not True:
            raise ConfigError("confirm the historical workspace before binding")
        binding = (state and state["binding"]) if retire else workspace(
            cfg, store, project, lease, manifest_path, migrating=True)
        if retire and binding and manifest_path and Path(manifest_path).resolve().is_relative_to(Path(binding["path"])):
            raise ConfigError("keep retirement manifest outside the historical workspace")
        plan = dict(version=1, database=store.manual_database(), job_id=job, project=project,
                    task_sha256=hashlib.sha256(snapshot["jobs"][0]["task"].encode()).hexdigest(),
                    stages=[dict(stage=r["stage"], attempt=r["attempts"], status=r["status"],
                                 conversation_id=r["conversation_id"]) for r in rows],
                    drain_scope="original coordinator, all descendants and historical workspace paths",
                    config=hashlib.sha256(cfg.model_dump_json().encode()).hexdigest(),
                    checkpoint=hashlib.sha256(json.dumps([state, snapshot], sort_keys=True).encode()).hexdigest(),
                    action="retire" if retire else "resume" if state else "bind",
                    binding=binding, generation=state and state["generation"], operation=operation,
                    receipt=state and state["receipt"], conversation_id=stage and stage["conversation_id"],
                    fingerprint=None if retire else fingerprint(binding), reason="", findings="",
                    worker_drain=dict(confirmed=False, stopped_by="", evidence=""))
        if not retire and not state:
            plan["historical_workspace"] = False
        lease.check()
        if manifest is None:
            return plan
        for key in ("reason", "worker_drain", "findings", "historical_workspace"):
            if key in plan:
                plan[key] = manifest.get(key)
        if json.dumps(plan, sort_keys=True) != json.dumps(manifest, sort_keys=True):
            raise ConfigError("stale or mismatched manual manifest. Obtain a new plan")
        return store.reconcile_manual(lease, plan, snapshot)
