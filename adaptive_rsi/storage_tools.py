"""Consistent private backups and deliberately minimal shareable diagnostics."""
import ctypes
import errno
import json
import gzip
import hashlib
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
import copy
import shutil
from contextlib import closing, contextmanager
from pathlib import Path

from .store import Store, uid


@contextmanager
def _regular_reader(path, *, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Archive source must be a regular file")
        yield stream


def _publish_snapshot(staging, target):
    """Publish a completed snapshot atomically without replacing another file."""
    try:
        os.link(staging, target)
        return
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, errno.ENOSYS, errno.EPERM):
            raise
        libc = ctypes.CDLL(None, use_errno=True)
        source, destination = os.fsencode(staging), os.fsencode(target)
        if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
            result = libc.renamex_np(source, destination, ctypes.c_uint(0x00000004))  # RENAME_EXCL
        elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            at_fdcwd, rename_noreplace = -100, 1
            result = libc.renameat2(at_fdcwd, source, at_fdcwd, destination, ctypes.c_uint(rename_noreplace))
        else:
            raise
        if result != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), target) from None


def archive(store, max_mb=1024, compression=6, timeout=300, cancel=None):
    """Export a private compressed consistent snapshot within an archive capacity budget."""
    if type(max_mb) is not int or not 1 <= max_mb <= 102400:
        raise ValueError("Archive capacity must be 1..102400 MiB")
    if type(compression) is not int or not 0 <= compression <= 9:
        raise ValueError("Archive compression must be 0..9")
    if type(timeout) not in (int, float) or not 1 <= timeout <= 3600:
        raise ValueError("Archive timeout must be 1..3600 seconds")
    import fcntl
    fd = os.open(store.root / "archive.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "wb") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError("Invalid archive lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another archive is in progress") from None
        return _archive(store, max_mb, compression, timeout, cancel)


def _archive(store, max_mb, compression=6, timeout=300, cancel=None):
    started = time.monotonic()
    cpu_started = time.thread_time()
    deadline = started + timeout
    def check_budget():
        if cancel and cancel():
            from .process import Cancelled
            raise Cancelled("Archive cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("Archive deadline exceeded")
    check_budget()
    folder = store.root / "archives"
    folder.mkdir(mode=0o700, exist_ok=True)
    capacity = max_mb * 1024 * 1024
    used = 0
    for _, info in _file_info(folder.iterdir()):
        check_budget()
        used += info.st_size
    if used >= capacity:
        raise ValueError("Archive capacity reached; move existing archives before retrying")
    snapshot = backup(store, timeout=timeout, cancel=cancel, deadline=deadline)
    source = store.root / "backups" / (snapshot["id"] + ".sqlite3")
    staging = None
    manifest = None
    manifest_owned = False
    published = False
    try:
        fd, name = tempfile.mkstemp(prefix=".archive-", dir=folder)
        staging = Path(name)
        with os.fdopen(fd, "wb") as output:
            with gzip.GzipFile(fileobj=output, mode="wb", filename="", mtime=0,
                               compresslevel=compression) as compressed:
                with source.open("rb") as raw:
                    while True:
                        check_budget()
                        block = raw.read(65536)
                        if not block:
                            break
                        compressed.write(block)
                        compressed.flush()
                        if output.tell() + used > capacity:
                            raise ValueError("Archive capacity reached; move existing archives before retrying")
            if output.tell() + used > capacity:
                raise ValueError("Archive capacity reached; move existing archives before retrying")
            output.flush()
            os.fsync(output.fileno())
        target = folder / (snapshot["id"] + ".sqlite3.gz")
        check_budget()
        inventory = {"format": 1, "id": snapshot["id"], "created": time.time(),
                     "compression": compression, "archive_bytes": staging.stat().st_size,
                     "archive_sha256": file_digest(staging, check_budget), "source_bytes": source.stat().st_size,
                     "source_sha256": file_digest(source, check_budget), "contents": ["state.sqlite3"],
                     "scope": "database_only"}
        encoded = json.dumps(inventory, sort_keys=True).encode()
        if staging.stat().st_size + len(encoded) + used > capacity:
            raise ValueError("Archive capacity reached; move existing archives before retrying")
        check_budget()
        manifest = target.with_suffix(target.suffix + ".manifest.json")
        with manifest.open("xb") as output:
            manifest_owned = True
            os.chmod(manifest, 0o600)
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
        check_budget()
        _publish_snapshot(staging, target)
        published = True
        return {"id": snapshot["id"], "path": str(target), "bytes": target.stat().st_size,
                "capacity_bytes": capacity, "source_bytes": snapshot["bytes"], "history_deleted": False,
                "manifest": str(manifest), "compression": compression,
                "seconds": time.monotonic() - started, "cpu_seconds": time.thread_time() - cpu_started}
    finally:
        if manifest_owned and not published:
            manifest.unlink(missing_ok=True)
        if staging is not None:
            staging.unlink(missing_ok=True)
        source.unlink(missing_ok=True)


def verify_archive(path, timeout=60, max_source_mb=102400):
    """Verify compressed bytes and restored SQLite without touching the active database."""
    path = Path(path).absolute()
    manifest = path.with_suffix(path.suffix + ".manifest.json")
    if path.is_symlink() or manifest.is_symlink() or not path.is_file() or not manifest.is_file():
        raise ValueError("Archive and manifest must be regular files")
    if type(timeout) not in (int, float) or not 1 <= timeout <= 3600:
        raise ValueError("Archive timeout must be 1..3600 seconds")
    if type(max_source_mb) is not int or not 1 <= max_source_mb <= 102400:
        raise ValueError("Invalid archive verification capacity")
    with _regular_reader(manifest) as stream:
        content = stream.read(16385)
    if len(content) > 16384:
        raise ValueError("Archive manifest is too large")
    metadata = json.loads(content)
    if (not isinstance(metadata, dict) or metadata.get("format") != 1 or
            type(metadata.get("source_bytes")) is not int or
            not 0 < metadata["source_bytes"] <= max_source_mb * 1024 * 1024):
        raise ValueError("Invalid archive manifest")
    deadline = time.monotonic() + timeout
    def check():
        if time.monotonic() >= deadline:
            raise TimeoutError("Archive verification deadline exceeded")
    digest = hashlib.sha256()
    with _regular_reader(path) as raw:
        for block in iter(lambda: raw.read(65536), b""):
            check()
            digest.update(block)
    if path.stat().st_size != metadata.get("archive_bytes") or digest.hexdigest() != metadata.get("archive_sha256"):
        raise ValueError("Archive compressed content checksum mismatch")
    with tempfile.TemporaryDirectory(prefix="rsi-archive-verify-") as directory:
        if shutil.disk_usage(directory).free < metadata["source_bytes"] + 16 * 1024 * 1024:
            raise ValueError("Insufficient disk space to verify archive")
        restored = Path(directory) / "state.sqlite3"
        digest, size = hashlib.sha256(), 0
        with _regular_reader(path) as compressed, gzip.GzipFile(fileobj=compressed, mode="rb") as raw, restored.open("wb") as output:
            for block in iter(lambda: raw.read(65536), b""):
                check()
                size += len(block)
                if size > metadata["source_bytes"]:
                    raise ValueError("Archive expanded size exceeds manifest")
                digest.update(block)
                output.write(block)
        if size != metadata["source_bytes"] or digest.hexdigest() != metadata.get("source_sha256"):
            raise ValueError("Archive source checksum mismatch")
        check()
        result = verify_backup(restored, deadline=deadline)
    return {**result, "archive": path.name, "checked_at": time.time(), "scope": "database_only"}


def backup(store, cancel=None, progress=None, timeout=300, reserve_bytes=16 * 1024 * 1024, deadline=None):
    folder = store.root / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    if (type(timeout) not in (int, float) or not 1 <= timeout <= 3600 or
            type(reserve_bytes) is not int or reserve_bytes < 0 or
            (deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)))):
        raise ValueError("Invalid backup resource budget")
    deadline = min(deadline, time.monotonic() + timeout) if deadline is not None else time.monotonic() + timeout
    if shutil.disk_usage(folder).free < store.path.stat().st_size + reserve_bytes:
        raise ValueError("Insufficient disk space for a consistent backup")
    path = folder / (uid() + ".sqlite3")
    fd, name = tempfile.mkstemp(prefix=".backup-", suffix=".tmp", dir=folder)
    staging = Path(name)
    try:
        os.close(fd)
        with store.connect() as source, closing(sqlite3.connect(str(staging))) as target:
            def advance(status, remaining, total):
                if cancel and cancel():
                    from .process import Cancelled
                    raise Cancelled("Backup cancelled")
                if time.monotonic() >= deadline:
                    raise TimeoutError("Backup exceeded its total deadline")
                if shutil.disk_usage(folder).free < reserve_bytes:
                    raise ValueError("Backup stopped to preserve disk reserve")
                if progress:
                    progress(total - remaining, total)
            source.backup(target, pages=128, progress=advance)
            # A portable snapshot must not require adjacent WAL/SHM files on restore.
            target.execute("PRAGMA journal_mode=DELETE")
        # Publish only the closed snapshot; a name collision must preserve the old backup.
        _publish_snapshot(staging, path)
        store._storage_snapshot = None
        store._storage_usage = None
        return {"id": path.stem, "bytes": path.stat().st_size, "created": time.time()}
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(staging) + suffix).unlink(missing_ok=True)


def _restore_result(raw):
    """Decode historical result evidence without letting one row abort the restore."""
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        value = None
    if isinstance(value, dict):
        return value
    # Preserve the original bytes so a malformed historical record stays diagnosable.
    return {"restore_invalidation": {"original_result": raw, "reason": "malformed_historical_result"}}


def _validate_recovery_schema(db, version):
    from .schema_migrations import validate_history
    db.row_factory = sqlite3.Row
    if version > 2:
        raise ValueError("Backup schema is newer than this runtime")
    try:
        validate_history(db, recovery=True)
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc
    tables = ["projects", "tasks", "runs", "settings"]
    if version >= 2:
        tables += ["task_decisions", "task_revisions", "task_dependencies", "submissions",
                   "phase_times", "remote_waits", "task_completions", "schema_migrations"]
    for table in tables:
        db.execute("SELECT * FROM " + table + " LIMIT 0")


def evidence_ownership_checks(db):
    """Return the same read-only violations for diagnostics and legacy/current backups.

    Use the physical schema here. Recovery separately requires every journal
    claimed by the ledger. In particular, v19 samples have no decision_id.
    """
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    checks = {}

    def check(table, invalid, *, key="id", scoped=True):
        if table not in tables:
            return
        if scoped:
            invalid = "NOT EXISTS (SELECT 1 FROM projects p WHERE p.id=x.project) OR " + invalid
        checks["invalid_" + table] = f"SELECT x.{key} FROM {table} x WHERE " + invalid

    def missing(table, column, extra=""):
        return (f"NOT EXISTS (SELECT 1 FROM {table} p WHERE p.id=x.{column} AND p.project=x.project"
                + extra + ")")

    def optional(table, column, extra=""):
        return f"(x.{column} IS NOT NULL AND " + missing(table, column, extra) + ")"

    def invalid_origin(column):
        # These top-level identities are read by run_evidence and the learning
        # pipeline. Nested review prose and external commit hashes are opaque.
        task = f"json_extract(x.{column},'$.task_id')"
        run = f"json_extract(x.{column},'$.run_id')"
        return f"""CASE WHEN json_valid(x.{column}) THEN
            ({task} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id={task} AND t.project=x.project))
            OR ({run} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.id={run} AND r.project=x.project
                AND ({task} IS NULL OR r.task={task}))) END"""

    check("project_knowledge", optional("project_knowledge", "supersedes", " AND p.id<>x.id")
          + " OR " + optional("maintenance_rules", "legacy_rule_id") + " OR " + invalid_origin("provenance_json"))
    check("learning_candidates", optional("project_knowledge", "knowledge_id") + " OR " + invalid_origin("evidence_json"))
    check("guardrail_assets", missing("project_knowledge", "knowledge_id"))
    check("knowledge_events", missing("project_knowledge", "knowledge_id") + " OR "
          + optional("tasks", "task_id") + " OR "
          + optional("runs", "run_id", " AND (x.task_id IS NULL OR p.task=x.task_id)") + """
          OR CASE WHEN json_valid(x.evidence_json) THEN
            (json_extract(x.evidence_json,'$.asset') IS NOT NULL AND NOT EXISTS (
              SELECT 1 FROM guardrail_assets a WHERE a.id=json_extract(x.evidence_json,'$.asset')
              AND a.project=x.project AND a.knowledge_id=x.knowledge_id))
            OR (x.kind IN ('prevented_regression','guardrail_reviewed')
                AND json_extract(x.evidence_json,'$.hit_seq') IS NOT NULL AND NOT EXISTS (
              SELECT 1 FROM knowledge_events e WHERE e.seq=json_extract(x.evidence_json,'$.hit_seq')
              AND e.project=x.project AND e.knowledge_id=x.knowledge_id AND e.kind='guardrail_hit'))
            OR (x.kind='recorded' AND json_extract(x.evidence_json,'$.candidate') IS NOT NULL AND NOT EXISTS (
              SELECT 1 FROM learning_candidates d WHERE d.id=json_extract(x.evidence_json,'$.candidate')
              AND d.project=x.project AND d.knowledge_id=x.knowledge_id))
          END""", key="seq")
    check("shadow_observations", optional("tasks", "task"))

    # ExecutionGraph prefixes isolated branches with exactly "experiment/".
    # A replay can reuse a parent across branches, never across run IDs.
    standalone = "(x.run<>'' AND x.branch GLOB 'experiment/?*' AND x.node NOT IN ('delivery_auth','delivery_receipt'))"
    check("graph_checkpoints", f"""
          (NOT EXISTS (SELECT 1 FROM runs r WHERE r.id=x.run) AND NOT {standalone})
          OR CASE WHEN json_valid(x.parent_ids_json) THEN
             json_type(x.parent_ids_json)<>'array' OR EXISTS (
               SELECT 1 FROM json_each(x.parent_ids_json) j LEFT JOIN graph_checkpoints p ON p.seq=j.value
               WHERE j.type<>'integer' OR p.seq IS NULL OR p.seq>=x.seq OR p.run<>x.run
                  OR (x.status<>'reused' AND p.branch<>x.branch))
          ELSE 1 END""", key="seq", scoped=False)
    check("graph_interrupts", f"""
          ({missing("runs", "run")} AND NOT ({standalone} AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.id=x.run)))
          OR (x.head<>0 AND NOT EXISTS (SELECT 1 FROM graph_checkpoints c
              WHERE c.seq=x.head AND c.run=x.run AND c.branch=x.branch))""")
    check("session_entries", """
          NOT EXISTS (SELECT 1 FROM runs r WHERE r.id=x.run)
          OR (x.parent_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM session_entries p
              WHERE p.id=x.parent_id AND p.run=x.run AND p.rowid<x.rowid))""", scoped=False)
    # Worktree leases contain paths and a baseline SHA, no scheduler foreign IDs.
    check("trace_diagnoses", optional("runs", "run_id"))
    policy = " AND p.kind=x.kind AND p.id<>x.id"
    check("pareto_policies", optional("pareto_policies", "parent_id", policy) + " OR "
          + optional("pareto_policies", "rollback_parent", policy))
    check("routing_decisions", missing("runs", "run_id") + """
          OR CASE WHEN json_valid(x.excluded_json) THEN
            (json_extract(x.excluded_json,'$.policy_id') IS NOT NULL AND NOT EXISTS (
              SELECT 1 FROM pareto_policies p WHERE p.id=json_extract(x.excluded_json,'$.policy_id')
              AND p.project=x.project AND p.kind='routing'))
            OR (json_extract(x.excluded_json,'$.parent_decision') IS NOT NULL AND NOT EXISTS (
              SELECT 1 FROM routing_decisions d WHERE d.id=json_extract(x.excluded_json,'$.parent_decision')
              AND d.project=x.project AND d.run_id=x.run_id AND d.role=x.role AND d.id<>x.id))
          END""")
    # Retention can legitimately remove the last consumed event. The high-water
    # mark is durable, and a surviving event must belong to the same project.
    check("sleep_consolidation_cursor", """
          x.last_event_seq>coalesce((SELECT seq FROM sqlite_sequence WHERE name='events'),0)
          OR EXISTS (SELECT 1 FROM events e WHERE e.seq=x.last_event_seq AND e.project IS NOT x.project)""",
          key="project")
    attempt = "(" + missing("tasks", "task") + " OR " + missing("runs", "run", " AND p.task=x.task") + ")"
    check("hypothesis_runs", attempt)
    check("memory_exposures", attempt + """
          OR (x.item_kind IN ('knowledge','repository_fact','failure_pattern','maintenance_rule','verification_asset')
              AND NOT EXISTS (SELECT 1 FROM project_knowledge k WHERE k.id=x.item_id AND k.project=x.project))
          OR (x.item_kind='guardrail' AND NOT EXISTS (
              SELECT 1 FROM guardrail_assets a WHERE a.id=x.item_id AND a.project=x.project))""")
    # Independent randomized samples may use two external labels. Never let
    # the flag hide a real task/run collision or a live routing decision.
    independent = """(x.is_eval_pool=1 AND x.run<>'' AND x.task<>''
          AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.id=x.run)
          AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=x.task))"""
    difficulty = "(" + attempt + " AND NOT " + independent + ")"
    if any(r[1] == "decision_id" for r in db.execute("PRAGMA table_info(routing_difficulty_observations)")):
        difficulty += " OR " + optional("routing_decisions", "decision_id", " AND p.run_id=x.run AND x.is_eval_pool=0")
    check("routing_difficulty_observations", difficulty)
    check("call_settlements", """
          NOT EXISTS (SELECT 1 FROM calls c WHERE c.id=x.call_id AND c.project=x.project
                      AND c.run=x.run AND c.role=x.role)
          OR NOT (EXISTS (SELECT 1 FROM runs r JOIN tasks t ON t.id=r.task AND t.project=r.project
                         WHERE r.id=x.run AND r.project=x.project AND r.task=x.task)
              OR (x.task IS NULL AND x.role='probe' AND x.run GLOB 'model-test-?*'
                  AND x.run NOT GLOB '*[^a-zA-Z0-9_.-]*'
                  AND (x.project='model-center' OR EXISTS (SELECT 1 FROM projects p WHERE p.id=x.project))
                  AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.id=x.run)))""", key="call_id", scoped=False)
    check("settlement_receipts", """
          CASE WHEN json_valid(x.receipt) THEN
              json_extract(x.receipt,'$.request_id') IS NOT x.request_id OR NOT EXISTS (
              SELECT 1 FROM call_settlements s WHERE s.call_id=json_extract(x.receipt,'$.call_id')
              AND s.task=json_extract(x.receipt,'$.task') AND s.run=json_extract(x.receipt,'$.run')
              AND s.resolution=json_extract(x.receipt,'$.resolution'))
          ELSE 1 END""", key="request_id", scoped=False)
    return checks


def _validate_ownership(db):
    """Reject cross-table ownership that SQLite foreign keys cannot express.

    A run may reference an existing task in another project, and a run project
    has no foreign key at all; restore therefore cannot rely on
    ``foreign_key_check`` alone. Optional version-2 tables are checked only
    when the snapshot actually contains them.
    """
    checks = (
        ("tasks", "SELECT t.id FROM tasks t LEFT JOIN projects p ON p.id=t.project WHERE p.id IS NULL"),
        ("projects", "SELECT r.id FROM runs r LEFT JOIN projects p ON p.id=r.project WHERE p.id IS NULL"),
        ("tasks", "SELECT r.id FROM runs r JOIN tasks t ON t.id=r.task WHERE r.project IS NOT t.project"),
        ("tasks", "SELECT r.id FROM runs r LEFT JOIN tasks t ON t.id=r.task WHERE r.task IS NOT NULL AND t.id IS NULL"),
        ("submissions", "SELECT s.request FROM submissions s LEFT JOIN tasks t ON t.id=s.task "
                        "WHERE t.id IS NULL OR s.project IS NOT t.project"),
        ("task_completions", "SELECT c.task FROM task_completions c LEFT JOIN tasks t ON t.id=c.task "
                             "WHERE t.id IS NULL OR c.project IS NOT t.project"),
    )
    for table, sql in checks:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        if db.execute(sql + " LIMIT 1").fetchone():
            raise ValueError(f"Backup contains invalid record ownership ({table})")
    for name, sql in evidence_ownership_checks(db).items():
        if db.execute(sql + " LIMIT 1").fetchone():
            raise ValueError(f"Backup contains invalid record ownership ({name})")


def _validate_snapshot(db):
    """Apply every recovery gate to one read-only snapshot."""
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise ValueError("Backup integrity check failed")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > 2:
        raise ValueError("Backup schema is newer than this runtime")
    _validate_recovery_schema(db, version)
    _validate_ownership(db)
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Backup contains invalid relationships")
    return version


def verify_backup(path, deadline=None):
    """Open a backup in read-only mode and prove it is a usable state snapshot."""
    path = Path(path).expanduser().absolute()
    if not path.is_file() or path.is_symlink():
        raise ValueError("Backup must be a regular file")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if deadline is not None:
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        db.execute("BEGIN")
        version = _validate_snapshot(db)
    return {"valid": True, "schema_version": version, "bytes": path.stat().st_size}


def retain_backups(store, max_count=20, max_age_days=90, now=None):
    """Remove only older, successful backup snapshots after proving the newest remains."""
    if type(max_count) is not int or not 1 <= max_count <= 1000:
        raise ValueError("Backup count must be 1..1000")
    if type(max_age_days) is not int or not 1 <= max_age_days <= 3650:
        raise ValueError("Backup age must be 1..3650 days")
    now = time.time() if now is None else now
    folder = store.root / "backups"
    paths = sorted((path for path in folder.glob("*.sqlite3")
                    if path.is_file() and not path.is_symlink()),
                   key=lambda path: path.stat().st_mtime, reverse=True)
    removed = []
    protected = None
    invalid = []
    for path in paths:
        try:
            verify_backup(path)
        except (ValueError, OSError, sqlite3.Error):
            invalid.append(path.name)
        else:
            protected = path
            break
    if paths and protected is None:
        return {"kept": len(paths), "removed": [], "invalid": invalid,
                "reason": "no_verified_recovery_point"}
    for index, path in enumerate(paths):
        # `protected` passed the same full validation as restore. Never make it a
        # removal candidate, so rotation cannot leave only unusable bytes behind.
        if (protected is not None and path.name == protected.name) or path.name in invalid:
            continue
        if index < max_count and now - path.stat().st_mtime <= max_age_days * 86400:
            continue
        path.unlink()
        removed.append(path.name)
    return {"kept": len(paths) - len(removed), "removed": removed, "invalid": invalid,
            "protected": protected.name if protected else None}


def _create_directories(destination):
    """Create ancestors incrementally, then atomically claim the destination itself."""
    missing = []
    current = destination.parent
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    created = []
    try:
        for path in reversed(missing):
            try:
                path.mkdir(mode=0o777)
            except FileExistsError:
                # Another process won the race for an ancestor; reuse it but never claim ownership.
                continue
            created.append(path)
        try:
            # exist_ok=False rejects a concurrently created directory or symlink without following it.
            destination.mkdir(mode=0o700)
        except FileExistsError:
            raise ValueError(
                "Restore requires a new state directory; existing state is never overwritten") from None
        created.append(destination)
    except BaseException:
        _discard_incomplete_restore(destination, list(reversed(created)))
        raise
    return list(reversed(created))


def _discard_incomplete_restore(destination, created):
    """Remove only a failed restore's own state files and self-created empty directories."""
    created = list(created)
    if destination in created:  # A concurrent process may own the destination; never delete its files.
        base = destination / "state.sqlite3"
        for suffix in ("", "-wal", "-shm", "-journal"):
            target = Path(str(base) + suffix)
            try:
                if target.is_symlink() or target.is_file():
                    target.unlink()
            except OSError:
                pass
    # rmdir preserves pre-existing or concurrently added data; retry remains possible when empty.
    for path in created:
        try:
            path.rmdir()
        except OSError:
            break


def restore(source, destination):
    source = Path(source).expanduser().resolve()
    destination = Path(destination).expanduser()
    if destination.is_symlink() or destination.exists():
        raise ValueError("Restore requires a new state directory; existing state is never overwritten")
    # Normalize existing ancestors only; the final component must be claimed without following links.
    destination = destination.parent.resolve() / destination.name
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")  # Pin the exact snapshot validated below through backup().
        _validate_snapshot(db)
        created = _create_directories(destination)
        if destination not in created:  # Never write into a directory this process did not exclusively create.
            raise ValueError("Restore requires a new state directory; existing state is never overwritten")
        try:
            target = destination / "state.sqlite3"
            with closing(sqlite3.connect(str(target))) as out:
                db.backup(out)
            target.chmod(0o600)
        except BaseException:
            _discard_incomplete_restore(destination, created)
            raise
    try:
        store = Store(destination)
        try:
            store.recover()
            with store.connect() as db:
                db.execute("UPDATE projects SET paused=1")
                db.execute("UPDATE tasks SET state='expired' WHERE state='awaiting_approval'")
                invalidated = db.execute("SELECT id,result FROM runs WHERE state='awaiting_approval'").fetchall()
                for row in invalidated:
                    result = _restore_result(row["result"])
                    # Candidate workspaces are not part of the database snapshot; record the real reason.
                    result["restore_invalidation"] = {"reason": "candidate_not_in_backup"}
                    db.execute("UPDATE runs SET state='expired',result=? WHERE id=?",
                               (json.dumps(result), row["id"]))
                # Only the database was copied. Never retain access to the source state's files.
                db.execute("UPDATE runs SET path=NULL")
                # These receipts describe the source machine's local backup files and checks.
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operations'").fetchone():
                    db.execute("DELETE FROM operations WHERE kind IN ('backup','restore-check')")
                for case in db.execute("SELECT id,spec FROM cases").fetchall():
                    try:
                        spec = json.loads(case["spec"])
                    except (ValueError, TypeError):
                        spec = {}
                    if not isinstance(spec, dict):
                        spec = {}
                    # Case IDs from older databases are untrusted path components.
                    safe_id = hashlib.sha256(case["id"].encode()).hexdigest()
                    spec.update(repository=str(destination / "suites" / safe_id / "repository"),
                                overlay=None, available=False,
                                restore_invalidation="case_files_not_in_database_backup")
                    db.execute("UPDATE cases SET spec=? WHERE id=?", (json.dumps(spec), case["id"]))
                for row in db.execute("SELECT id,result FROM runs WHERE state IN ('pr_open','merged')").fetchall():
                    result = _restore_result(row["result"])
                    previous = result.get("feedback", {})
                    if not isinstance(previous, dict):
                        previous = {"restore_invalidation": {"original_feedback": previous}}
                    result["feedback"] = unavailable_feedback(previous)
                    db.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(result), row["id"]))
                # Local verification caches describe artifacts/environments absent from this restore.
                # Keep sealed remote identities, PR receipts and automation reconciliation state.
                for prefix in ("evaluation-baseline:", "evaluation-baseline-entry:", "verified-checks:", "task-proof:", "task-proof-current:"):
                    db.execute("DELETE FROM settings WHERE substr(key,1,?)=?", (len(prefix), prefix))
                # Machine paths and external credentials need reconnecting; pending side effects need reconciliation.
                db.execute("UPDATE tasks SET state='blocked' WHERE source IN ('system_publish','system_delivery') AND state='queued'")
        finally:
            store.close()
    except BaseException:
        _discard_incomplete_restore(destination, created)
        raise
    return {"restored": True, "paused": True, "artifacts_restored": False}


def _protected_database_paths(source, store=None):
    protected = set()

    def add_with_sidecars(p):
        if not p:
            return
        base = Path(p).expanduser().resolve()
        protected.add(base)
        for suffix in ("-wal", "-shm", "-journal"):
            protected.add(Path(str(base) + suffix))

    if source:
        add_with_sidecars(source)
        src = Path(source).expanduser().resolve()
        if src.parent.name == "backups":
            candidate_state = src.parent.parent / "state.sqlite3"
            if candidate_state.exists():
                add_with_sidecars(candidate_state)

    if store is not None:
        if hasattr(store, "path"):
            add_with_sidecars(store.path)
        root = store if isinstance(store, (str, Path)) else getattr(store, "root", None)
        if root is not None:
            root_p = Path(root).expanduser().resolve()
            if root_p.is_file() and root_p.name.endswith(".sqlite3"):
                add_with_sidecars(root_p)
            else:
                add_with_sidecars(root_p / "state.sqlite3")
            backups_dir = root_p / "backups"
            if backups_dir.is_dir():
                for backup_file in backups_dir.glob("*.sqlite3"):
                    add_with_sidecars(backup_file)
    return protected


def validate_rehearsal_report_path(destination, source, store=None, within=None):
    if destination is None or destination is False:
        return
    target = Path(destination).expanduser().resolve()
    protected = _protected_database_paths(source, store=store)
    if target in protected:
        raise ValueError(f"Rehearsal report destination conflicts with database: {target}")

    try:
        target_stat = target.stat()
    except OSError:
        target_stat = None

    if target_stat is not None:
        for p in protected:
            try:
                p_stat = p.stat()
            except OSError:
                continue
            if (target_stat.st_dev, target_stat.st_ino) == (p_stat.st_dev, p_stat.st_ino):
                raise ValueError(f"Rehearsal report destination conflicts with database: {target}")

    if within is not None:
        root = Path(within).expanduser().resolve()
        if target != root and root not in target.parents:
            raise ValueError("Rehearsal report must stay inside the state directory")


def _publish_report_atomically(report_file, encoded):
    report_file = Path(report_file).expanduser().resolve()
    report_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    while True:
        temp_path = report_file.parent / f".{report_file.name}.tmp.{uid()}"
        try:
            fd = os.open(temp_path, flags, 0o600)
            break
        except FileExistsError:
            continue
    temp_file = temp_path
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as output:
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_file, report_file)
        temp_file = None
        dir_fd = None
        try:
            dir_fd = os.open(report_file.parent, os.O_RDONLY)
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
    finally:
        if temp_file is not None:
            temp_file.unlink(missing_ok=True)


def rehearsal_report_path(source, store=None, report_path=None, within=None):
    if report_path is not None and report_path is not True:
        candidate = Path(report_path).expanduser().resolve()
        validate_rehearsal_report_path(candidate, source, store=store, within=within)
        return candidate
    source = Path(source).expanduser().resolve()
    if store is not None:
        root = store if isinstance(store, (str, Path)) else getattr(store, "root", store)
    else:
        root = None
    if root is not None:
        folder = Path(root) / "reports"
        folder.mkdir(mode=0o700, exist_ok=True)
        candidate = folder / f"rehearsal-{source.stem}.json"
    elif source.parent.name == "backups" and (source.parent.parent / "state.sqlite3").exists():
        folder = source.parent.parent / "reports"
        folder.mkdir(mode=0o700, exist_ok=True)
        candidate = folder / f"rehearsal-{source.stem}.json"
    else:
        candidate = source.parent / f"{source.stem}-rehearsal.json"
    validate_rehearsal_report_path(candidate, source, store=store, within=within)
    return candidate


def rehearse_restore(source, report_path=None, store=None):
    """Exercise database recovery in disposable state without constructing a runtime.

    Project repositories, credentials and remote APIs are never opened. Missing
    files are reported, not treated as successful artifact recovery.
    """
    source = Path(source).expanduser().resolve()
    report_file = None
    if report_path:
        target_path = None if report_path is True else report_path
        report_file = rehearsal_report_path(source, store=store, report_path=target_path)
    try:
        verify_backup(source)
    except (ValueError, sqlite3.Error) as exc:
        report = {"valid": False, "checked_at": time.time(), "scope": "database_only",
                  "remote_operations": 0, "error_type": type(exc).__name__,
                  "failure_stage": "snapshot_validation", "artifacts_restored": False}
    else:
        with tempfile.TemporaryDirectory(prefix="rsi-restore-drill-") as directory:
            destination = Path(directory) / "state"
            try:
                restore(source, destination)
            except (ValueError, sqlite3.Error) as exc:
                report = {"valid": False, "checked_at": time.time(), "scope": "database_only",
                          "remote_operations": 0, "error_type": type(exc).__name__,
                          "failure_stage": "restore_execution", "artifacts_restored": False}
            else:
                store_inst = Store(destination)
                try:
                    audit = store_inst.relationship_audit()
                    relationships_valid = not any(value for key, value in audit.items() if not key.startswith('_'))
                    complete = not any(audit['_truncated'].values())
                    paused = not store_inst.one("SELECT 1 FROM projects WHERE paused<>1 OR paused IS NULL")
                    active = store_inst.one("SELECT count(*) AS n FROM runs WHERE ended IS NULL")["n"]
                    cases = store_inst.one("SELECT count(*) AS n FROM cases")["n"]
                    report = {"valid": relationships_valid and complete and paused and active == 0,
                              "checked_at": time.time(), "scope": "database_only", "remote_operations": 0,
                              "all_projects_paused": paused, "active_runs": active,
                              "projects": store_inst.one("SELECT count(*) AS n FROM projects")["n"],
                              "tasks": store_inst.one("SELECT count(*) AS n FROM tasks")["n"],
                              "runs": store_inst.one("SELECT count(*) AS n FROM runs")["n"],
                              "unavailable_cases": cases, "relationship_audit": audit,
                              "artifacts_restored": False, "repository_revalidation_required": True}
                finally:
                    store_inst.close()
    if report_file:
        validate_rehearsal_report_path(report_file, source, store=store)
        encoded = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        _publish_report_atomically(report_file, encoded)
        report["report_path"] = str(report_file)
    return report


def _file_info(paths, follow_symlinks=False):
    for path in paths:
        try:
            info = path.stat() if follow_symlinks else path.lstat()
        except FileNotFoundError:
            continue  # SQLite sidecars can disappear during enumeration.
        if stat.S_ISREG(info.st_mode):
            yield path, info


MISSING_ARTIFACTS = ("Run artifacts are unavailable in this state directory. Restore the original acceptance and "
                     "dependency artifacts into this run's directory, or run fresh verification before release/deploy.")


def pending_investigation(report):
    """Find actionable database evidence, including wrappers written by older restores."""
    while isinstance(report, dict):
        if "investigation_pending" in report:
            if not report["investigation_pending"]:
                return None  # A completed wrapper supersedes its historical pending flag.
            return report.get("investigation_report", report)
        report = report.get("previous")
    return None


def unavailable_feedback(previous):
    report = {"state": "insufficient_evidence", "reason": MISSING_ARTIFACTS, "previous": previous}
    investigation = pending_investigation(previous)
    if investigation is not None:
        report.update(investigation_pending=True, investigation_report=investigation)
    return report


PATCH_PREVIEW_LIMIT = 2 * 1024 * 1024


def patch_chunk(payload, offset, revision):
    """Slice the verified bytes. Never reopen a mutable path after verification."""
    import base64
    if not offset.isdecimal() or len(offset) > 12 or int(offset) > len(payload):
        raise ValueError("Invalid patch offset")
    start = int(offset)
    return {"size": len(payload), "version": revision + ":" + hashlib.sha256(payload).hexdigest(),
            "data": base64.b64encode(payload[start:start + 512 * 1024]).decode("ascii")}


def read_patch_preview(path, *, dir_fd=None, limit=PATCH_PREVIEW_LIMIT):
    """Read at most one byte beyond the limit through a no-follow descriptor."""
    with _regular_reader(path, dir_fd=dir_fd) as stream:
        payload = stream.read(limit + 1)
    return payload if len(payload) <= limit else None


def run_artifact_path(store, run, name=""):
    """Resolve artifacts only inside this state's own direct run directory."""
    identifier = run["id"]
    if not identifier or Path(identifier).parts != (identifier,) or identifier in (".", ".."):
        raise ValueError(MISSING_ARTIFACTS)
    expected = store.root / "runs" / identifier
    # A user may explicitly copy missing artifacts into the new state after restoration.
    directory = Path(run["path"] or expected).resolve()
    target = (directory / name).resolve()
    if directory != expected or not target.is_relative_to(directory):
        raise ValueError(MISSING_ARTIFACTS)
    return target


DELIVERY_ACTIVE = ("queued", "planning", "executing", "evaluating")
DELIVERY_COMPLETE = ("completed", "pr_open", "merged", "verified")
DELIVERY_CLOSED = ("cancelled", "superseded", "obsolete", "rejected")
CANDIDATE_CLOSED = ("cancelled", "expired", "obsolete", "superseded", "rejected")


def _approval_candidates(store):
    """Split awaiting candidates by their persisted publish intent without rewriting history."""
    rows = store.query(
        "SELECT r.id,r.task,r.project,r.ended,r.result,"
        "(SELECT t.state FROM tasks t WHERE t.id=r.task) AS candidate_state,"
        "(SELECT t.state FROM tasks t WHERE t.project=r.project AND t.source='system_publish' "
        " AND t.body=r.id ORDER BY t.updated DESC,t.id DESC LIMIT 1) AS publish_state,"
        "EXISTS(SELECT 1 FROM settings s WHERE s.key='delivery:' || r.id) AS receipt "
        "FROM runs r WHERE r.state='awaiting_approval' ORDER BY r.ended")
    pending, delivering, delivered = [], [], []
    for row in rows:
        entry = {key: row[key] for key in ("id", "task", "project", "ended")}
        if row["candidate_state"] in CANDIDATE_CLOSED:
            continue  # Cancelled/expired/superseded candidates stay in history but are not pending approval.
        publish = row["publish_state"]
        result = {}
        try:
            result = json.loads(row["result"] or "{}")
        except (TypeError, ValueError):
            pass
        if publish in DELIVERY_ACTIVE:
            delivering.append(entry)
        elif publish in DELIVERY_COMPLETE or row["receipt"] or (isinstance(result, dict) and result.get("pr")):
            delivered.append(entry)
        elif publish not in DELIVERY_CLOSED:
            pending.append(entry)
        else:
            # The publish intent was withdrawn without delivery; the still-live candidate can be approved again.
            pending.append(entry)
    return pending, delivering, delivered


def file_digest(path, check=None):
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Manifest source must be a regular file")
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            if check:
                check()
            digest.update(block)
    return digest.hexdigest()


DIGEST_REFRESH_BUDGET = 64 * 1024 * 1024  # bytes one explicit refresh may re-read


def _cached_digests(store, entries, refresh, budget=None):
    """Digest regular files, reusing prior results only for the same file identity.

    The cache is rebound to the files in the current manifest so removed or
    rotated backups cannot accumulate; the manifest itself bounds the entry
    count.  An explicit ``refresh`` re-reads files in manifest order until
    ``budget`` bytes have been read: the rest keep their cached digest (or
    ``None`` when never hashed) and are reported as pending, so one request
    cannot walk an arbitrarily large state directory.
    """
    budget = DIGEST_REFRESH_BUDGET if budget is None else budget
    previous = dict(getattr(store, "_storage_digests", {}) or {})
    current, digests, pending = {}, {}, set()
    hashed = 0
    for path, info in entries:
        identity = (str(path), info.st_dev, info.st_ino, info.st_size,
                    info.st_mtime_ns, info.st_ctime_ns)
        cached = previous.get(identity)
        if refresh:
            if hashed + info.st_size <= budget:
                digest = file_digest(path)
                hashed += info.st_size
            else:
                digest = cached
                pending.add(path)
        elif cached is None:
            digest = file_digest(path)
            hashed += info.st_size
        else:
            digest = cached
        current[identity] = digest
        digests[path] = digest
    setattr(store, "_storage_digests", current)
    return digests, hashed, pending


def storage_summary(store):
    paths = (p for p in (store.root / "backups").glob("*.sqlite3") if re.fullmatch(r"[a-f0-9]{16}", p.stem))
    backups = sorted(_file_info(paths), key=lambda item: item[1].st_mtime, reverse=True)[:20]
    pending, delivering, delivered = _approval_candidates(store)
    return {"backups": [{"id": p.stem, "bytes": info.st_size, "created": info.st_mtime}
                        for p, info in backups],
            "expiring_count": len(pending), "delivering_count": len(delivering),
            "delivered_count": len(delivered)}


def storage_usage(store, refresh=False):
    cached = getattr(store, "_storage_usage", None)
    if not refresh and cached and time.monotonic() - cached[0] < 10:
        return cached[1]
    categories = {}
    for label, directory in [("runs", store.root / "runs"), ("backups", store.root / "backups"),
                             ("suites", store.root / "suites"), ("archives", store.root / "archives"),
                             ("installations", store.root / "installations")]:
        paths = directory.rglob("*")
        if label == "backups":
            paths = (p for p in paths if not p.name.startswith(".backup-"))
        categories[label] = sum(info.st_size for _, info in _file_info(paths))
    categories["database"] = sum(info.st_size for _, info in _file_info(store.root.glob("state.sqlite3*"), True))
    result = {"bytes": categories, "scanned_at": time.time(), "cache_seconds": 10}
    store._storage_usage = (time.monotonic(), result)
    return result


def overview(store, refresh=False):
    cached = getattr(store, "_storage_snapshot", None)
    if not refresh and cached and time.monotonic() - cached["clock"] < 10:
        result = copy.deepcopy(cached["data"])
        result["expiring"], result["delivering"], result["delivered"] = _approval_candidates(store)
        return result
    usage = storage_usage(store, refresh=refresh)
    backups = sorted(_file_info((store.root / "backups").glob("*.sqlite3")),
                     key=lambda item: item[1].st_mtime, reverse=True)
    expiring, delivering, delivered = _approval_candidates(store)
    selected = backups[:20]
    digests, hashed_bytes, pending = _cached_digests(store, selected, refresh)
    manifest = []
    for p, info in selected:
        entry = {"path": p.relative_to(store.root).as_posix(), "bytes": info.st_size,
                 "modified": info.st_mtime, "sha256": digests[p]}
        if p in pending:
            entry["digest_pending"] = True
        manifest.append(entry)
    result = {**usage, "backups": [{"id": p.stem, "bytes": info.st_size, "created": info.st_mtime}
            for p, info in selected], "backup_manifest": manifest,
            "expiring": expiring, "delivering": delivering, "delivered": delivered,
            "hashed_bytes": hashed_bytes, "digest_budget_bytes": DIGEST_REFRESH_BUDGET,
            "digest_pending": bool(pending)}
    store._storage_snapshot = {"clock": time.monotonic(), "data": copy.deepcopy(result)}
    return result


def diagnostics(store):
    from . import __version__
    from .resources import execution_resources
    return {"version": __version__, "created": time.time(),
            "included": ["version", "state_counts", "failure_codes", "storage_bytes", "database_metrics",
                         "query_fingerprints_and_opaque_context", "schema_migrations", "relationship_identifiers",
                         "execution_resource_waits"],
            "tasks": store.query("SELECT state,count(*) AS count FROM tasks GROUP BY state"),
            "runs": store.query("SELECT state,count(*) AS count FROM runs GROUP BY state"),
            "failures": store.query("SELECT json_extract(result,'$.failure.code') AS code,count(*) AS count FROM runs WHERE json_valid(result) AND json_extract(result,'$.failure.code') IS NOT NULL GROUP BY code"),
            "invalid_evidence": store.one("SELECT count(*) AS count FROM runs WHERE NOT json_valid(result)")["count"],
            "database": store.metrics(integrity=True),
            "execution_resources": execution_resources.status(),
            "wal": store.wal_diagnostics(),
            "schema_migrations": store.schema_migrations(),
            "relationship_audit": store.relationship_audit(),
            "quarantined_orphans": store.one("SELECT count(*) AS count FROM relationship_quarantine")
            if store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='relationship_quarantine'")
            else {"count": 0},
            "storage_bytes": overview(store)["bytes"]}


def diagnostic_preview(store):
    """Return the exact minimal export body for review, with no arbitrary DB text.

    Unlike local detailed diagnostics, this allowlist excludes failure strings,
    identifiers, query contexts, repositories, credentials and source files.
    """
    from . import __version__
    with store.snapshot():
        counts = {table: store.one('SELECT count(*) AS n FROM ' + table)['n']
                  for table in ('projects', 'tasks', 'runs', 'cases')}
        invalid = store.one("SELECT count(*) AS n FROM runs WHERE NOT json_valid(result)")['n']
    return {"format": 1, "version": __version__, "created": time.time(),
            "included": ["version", "row_counts", "invalid_evidence_count", "sqlite_version"],
            "row_counts": counts, "invalid_evidence_count": invalid,
            "sqlite_version": sqlite3.sqlite_version}


def export_diagnostics(preview, destination, consent=False):
    """Write the reviewed body only after explicit opt-in; never overwrite files."""
    if consent is not True:
        raise ValueError("Diagnostic export requires explicit consent")
    # Validate the preview shape before publication, without accepting arbitrary fields.
    if (not isinstance(preview, dict) or set(preview) != {
            'format', 'version', 'created', 'included', 'row_counts',
            'invalid_evidence_count', 'sqlite_version'}):
        raise ValueError("Invalid diagnostic preview")
    encoded = json.dumps(preview, ensure_ascii=False, sort_keys=True, allow_nan=False).encode('utf-8')
    destination = Path(destination)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return {"path": str(destination), "bytes": len(encoded)}
