import contextlib
import contextvars
from collections import deque
import hashlib
import json
import logging
import math
import queue
import re
import sqlite3
import statistics
import threading
import time
import uuid
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from . import settlement


class CallLimitExceeded(RuntimeError):
    """An explicitly bounded host operation exhausted its provider requests."""


_CALL_CEILING = contextvars.ContextVar("rsi_call_ceiling", default=None)


@contextlib.contextmanager
def bounded_calls(run, ceiling):
    """Scope an absolute reservation ceiling to this operation, including native tool turns."""
    prior = _CALL_CEILING.get()
    if prior and prior[0] == run:
        ceiling = min(ceiling, prior[1])
    token = _CALL_CEILING.set((run, ceiling))
    try:
        yield
    finally:
        _CALL_CEILING.reset(token)


# /api/state 单次请求会执行十几条查询；8 个复用连接足以覆盖线程池的并发峰值，
# 池满时新借出的连接用完直接关闭，不阻塞调用方。
POOL_SIZE = 8
MAX_CONNECTIONS = 32
# 连接容量等待上限：与 sqlite3.connect(timeout=15) 的写锁等待保持一致，
# 短暂排队的请求仍有机会完成；超时后由 HTTP 层返回可重试的 503。
CONNECTION_WAIT_SECONDS = 15
# claim 候选分页大小：pending publish 积压时按页推进，避免每条被跳过的候选
# 都重跑一次整条候选扫描。
CLAIM_PAGE = 64
# WAL checkpoint 只重置写位置、不缩小文件；默认 journal_size_limit=-1 会让
# state.sqlite3-wal 永久停在历史最大写突发（VACUUM 会把整库镜像写进 WAL），
# 主库回收后磁盘占用并不下降。8 MiB 高于正常 checkpoint 往返量，又能把峰值
# 收进磁盘预算；连接级设置，每次借出重新确保生效。
WAL_SIZE_LIMIT_BYTES = 8 * 1024 * 1024
# TRUNCATE checkpoint 需要短暂的排他窗口；维护路径最多等 1 秒，遇到读者就
# 放弃并在诊断中报告，不能把小时级维护卡在 15 秒的默认 busy timeout 上。
WAL_TRUNCATE_BUSY_MS = 1000

_BUSY_MESSAGE = re.compile(r"database(?: table| schema)? is (?:locked|busy)", re.IGNORECASE)


class StoreBusy(sqlite3.OperationalError):
    """数据库暂时无法服务（容量等待超时或锁冲突），调用方应稍后重试。"""


def uid():
    return uuid.uuid4().hex[:16]


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


_LOAD_PROGRESS = object()


def issue_sync_progress(db, project):
    """读一次 issue-sync 进度，供整段候选扫描复用。

    返回解析后的 dict（没有该行时为 {}）；行存在但不可解析或不是对象时返回 None，
    调用方按 fail closed 处理。claim 每个 tick 只解析一次，避免逐条 publish 重复
    解析整份 pending JSON。
    """
    setting = db.execute("SELECT value FROM settings WHERE key=?", ("issue-sync:" + project,)).fetchone()
    if setting is None:
        return {}
    try:
        progress = json.loads(setting["value"])
    except (TypeError, ValueError):
        return None
    return progress if isinstance(progress, dict) else None


# provider/网关按微单位或多一个倍率上报时，计数可能超过 SQLite INTEGER 的上界
# （2**63-1）。绑定溢出会在 BEGIN IMMEDIATE 内抛 OverflowError 并回滚整笔记账，
# 已完成的付费调用反而停在 reserved、runs.tokens 不增；10**12 是远高于真实用量、
# 又足够低于 2**63-1 的可用上限，超出的计数一律按未知处理。
MAX_TOKEN_COUNT = 10 ** 12


def _token_count(value):
    """归一化单个 token 计数，返回 (count, rejected)。

    非数/负数/非有限值按 0 计（网关的 null 与脏字段不触发事件）；有限但超过
    MAX_TOKEN_COUNT 的计数按 0 计并标记 rejected，调用方须把 usage_known 清零
    并留一条 usage_rejected 事件。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0, False
    if isinstance(value, int):
        if value < 0:
            return 0, False
        return (0, True) if value > MAX_TOKEN_COUNT else (value, False)
    if not math.isfinite(value) or value < 0:
        return 0, False
    return (0, True) if value > MAX_TOKEN_COUNT else (int(value), False)


def issue_snapshot_pending(db, project, task, progress=_LOAD_PROGRESS):
    row = db.execute("SELECT fingerprint,source FROM tasks WHERE id=? AND project=?", (task, project)).fetchone()
    if not row or row["source"] != "issue":
        return False
    if progress is _LOAD_PROGRESS:
        progress = issue_sync_progress(db, project)
    if progress is None:
        # 进度行存在但不可解析：pending 集合无法确认，防重复发布必须 fail closed。
        # 这里只读判定并返回 "corrupt" 哨兵——借入的 db 可能随调用方回滚
        # （_deliver 的拒绝事务），损坏事件由调用方在各自事务外经
        # record_issue_sync_corrupt 持久化；阻断不依赖事件落库。
        return "corrupt"
    try:
        pending = progress.get("pending", {})
        quarantined = progress.get("quarantined", {})
        repo = progress.get("repository", "")
        prefix = "issue:" + repo.lower() + ":"

        def held(number):
            return any(isinstance(entries, dict) and number in entries for entries in (pending, quarantined))

        if row["fingerprint"].startswith(prefix):
            return held(row["fingerprint"][len(prefix):])
        if row["fingerprint"].startswith("issue:"):
            number = row["fingerprint"][len("issue:"):]
            evidence = db.execute("SELECT evidence FROM tasks WHERE id=?", (task,)).fetchone()
            data = json.loads(evidence["evidence"])
            return (held(number) and data[0].get("number") == int(number) and
                    str(data[0].get("url", "")).lower().rstrip("/") ==
                    "https://github.com/" + repo.lower() + "/issues/" + number)
        return False
    except (TypeError, ValueError, AttributeError, IndexError, KeyError):
        return False


def record_issue_sync_corrupt(store, project):
    """在调用方事务之外记录损坏的 issue-sync 进度行（每项目每小时至多一条）。

    issue_snapshot_pending 只读判定；诊断事件必须在可能回滚的借入事务之外提交，
    否则 _deliver 拒绝交付时事件随之回滚、损坏状态没有持久证据。
    修复（重写该行）前的发布阻断不受节流影响。
    """
    now = time.time()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        marker = db.execute("SELECT created FROM events WHERE project=? AND kind='issue_sync_progress_corrupt' "
                            "ORDER BY seq DESC LIMIT 1", (project,)).fetchone()
        if marker and now - (marker["created"] or 0) < 3600:
            return
        db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
                   (project, None, "issue_sync_progress_corrupt",
                    "Issue sync progress is unreadable; remote publication stays blocked until it is repaired",
                    encode({"setting": "issue-sync:" + project}), now))


def decode_object(value):
    """Isolate malformed historical read-model evidence without rewriting it."""
    try:
        result = json.loads(value)
    except (TypeError, ValueError):
        result = None
    return result if isinstance(result, dict) else {"evidence_error": "invalid_json_object"}


EVIDENCE_OBJECTS = ("review", "evaluation", "feedback", "failure", "automation", "value", "monitor")


def decode_evidence(value):
    """Validate containers consumed by historical dashboards, preserving raw database evidence.

    只丢弃无法解释的字段并记录 evidence_error；其余顶层证据（summary、files、reason、
    merged_sha 等）保留，避免一个坏字段让整份结果从读模型消失。历史生产者用空列表
    表示“没有可执行检查”，它等价于空对象；非空列表仍视为无效证据。
    """
    result = decode_object(value)
    if "evidence_error" in result:
        return result
    errors = []
    for field in EVIDENCE_OBJECTS:
        if field in result and not isinstance(result[field], dict):
            errors.append(field)
            result.pop(field)
    review, evaluation = result.get("review"), result.get("evaluation")
    review = review if isinstance(review, dict) else {}
    evaluation = evaluation if isinstance(evaluation, dict) else {}
    findings, trials = review.get("findings", []), result.get("trials", [])
    if not isinstance(findings, list) or any(not isinstance(row, dict) for row in findings):
        errors.append("findings")
        result.pop("review", None)
    if not isinstance(trials, list) or any(not isinstance(row, dict) for row in trials):
        errors.append("trials")
        result.pop("trials", None)
    elif any("case" in row and not isinstance(row["case"], (str, type(None))) for row in trials):
        errors.append("case")
        result.pop("trials", None)
    checks = evaluation.get("checks", {})
    if isinstance(checks, list) and not checks:
        evaluation["checks"], checks = {}, {}
    if not isinstance(checks, dict) or any(not isinstance(rows, list) or
            any(not isinstance(row, dict) for row in rows) for rows in checks.values()):
        errors.append("checks")
        result.pop("evaluation", None)
    elif evaluation.get("decision") == "pass" and not any(checks.values()):
        # 没有检查结果时，历史记录中的 pass 不构成验收证据。
        evaluation["decision"] = "insufficient_evidence"
    if "merged_at" in result and (not isinstance(result["merged_at"], (int, float)) or
            not (0 <= result["merged_at"] < 2**63 - 1)):
        errors.append("merged_at")
        result.pop("merged_at")
    if errors:
        result["evidence_error"] = "invalid_evidence_shape:" + errors[0]
    return result


def provider_identity(provider, generation=""):
    """Stable provider identity used by the catalog and by call price freezing."""
    from .config import fingerprint
    fields = {key: value for key, value in provider.items() if key != "name"}
    if generation:
        fields["credential_generation"] = generation
    return fingerprint(fields)


def credential_generation(root, provider):
    """Persisted generation for this provider's own credential; never returns a secret."""
    try:
        from .credentials import Credentials
        generation = Credentials(root).epoch(provider)
    except Exception:
        # 价格解析失败不能阻断模型调用；退回不含代次的历史身份而不是猜测。
        return ""
    return generation if isinstance(generation, str) else ""


def catalog_keys(project, provider_id, signature, legacy_signature):
    """Settings keys that may hold a provider catalog, most specific first.

    签名含凭据代次；不含代次的历史目录只作为最后回退。项目范围只在同一签名下
    继承全局目录，且不继承不含连接身份的价格偏好，避免把另一连接的价格套过来。
    """
    scopes = [project, "global"] if project and project != "global" else ["global"]
    keys, seen = [], set()
    for index, scope in enumerate(scopes):
        base = "model-center:" + scope + ":" + provider_id + ":"
        candidates = [(base + signature, False)]
        if index == 0:
            candidates.append(("model-preferences:" + scope + ":" + provider_id, False))
        if legacy_signature and legacy_signature != signature:
            candidates.append((base + legacy_signature, True))
        for key, legacy in candidates:
            if key not in seen:
                seen.add(key)
                keys.append((key, legacy))
    return keys


_STAGES = frozenset("""
analysis preparation planning acceptance executing implementation evaluating evaluation verification
validation checking review risk_review delivery delivering release deployment evolution probe
""".split())
_STATES = _STAGES | frozenset("""
started reserved running failed completed cancelled skipped blocked pending confirmed ignored
needs_reverify superseded revoked compressed recorded injected hit reverified invalidated
compiled_guardrail prevented_regression guardrail_hit guardrail_reviewed tier_changed
queued waiting_budget awaiting_approval pr_open merged deferred rejected removed
interrupted insufficient_evidence obsolete assessed
""".split())
_TOOLS = frozenset("list_files read_file search read_artifact search_artifact write_file replace_text run_command finish".split())


def _notice(stage, status, seconds, count):
    data = {}
    if isinstance(stage, str) and stage in _STAGES:
        data["stage"] = stage
    if isinstance(status, str) and status in _STATES:
        data["status"] = status
    if type(seconds) in (int, float) and 0 <= seconds < 1e10:
        data["duration_ms"] = round(seconds * 1000)
    if type(count) is int and 0 <= count < 2**53:
        data["counts"] = count
    return data


def _install_notifications(db):
    """Connection-local triggers cover direct SQL writers and roll back with them.

    Nothing is installed in the persistent schema or required of offline
    database readers. Do not reference tables absent from a legacy ledger.
    """
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "events" not in tables:
        return
    db.create_function("rsi_notice", 4, lambda *args: encode(_notice(*args)))
    project = "(SELECT project FROM runs WHERE id=NEW.run)"
    specs = (
        ("tasks", "task", "NEW.project", "NULL", "NULL,NEW.state,NULL,NULL",
         "state,available,priority,urgency,created,updated,title,body"),
        ("runs", "run", "NEW.project", "NEW.id", "NEW.state,NEW.state,NULL,NULL", "state,ended"),
        ("stages", "stage", project, "NEW.run", "NEW.stage,'completed',NULL,NULL", "stage"),
        ("phase_times", "phase", project, "NEW.run",
         "NEW.phase,CASE WHEN NEW.ended IS NULL THEN 'started' ELSE 'completed' END,NEW.duration,NULL", "ended"),
        ("calls", "call", "NEW.project", "NEW.run", "NEW.role,NEW.state,NEW.seconds,NEW.tokens", "state,seconds,tokens"),
        ("project_knowledge", "knowledge", "NEW.project", "NULL", "NULL,NEW.status,NULL,NEW.hit_count", "*"),
        ("knowledge_events", "knowledge", "NEW.project", "NEW.run_id", "NULL,NEW.kind,NULL,NULL", None),
        ("learning_candidates", "learning", "NEW.project", "NULL", "NULL,NEW.status,NULL,NULL", "*"),
    )
    for table, kind, scope, run, fields, columns in specs:
        if table not in tables:
            continue
        if table == "tasks":
            present = {row[1] for row in db.execute("PRAGMA main.table_info(tasks)")}
            if "projects" not in tables or not {"project", "state"} <= present:
                continue
            columns = ",".join(key for key in columns.split(",") if key in present)
        operations = ["INSERT"]
        if columns:
            operations.append("UPDATE" if columns == "*" else "UPDATE OF " + columns)
        if columns == "*" or table == "tasks":
            operations.append("DELETE")
        for operation in operations:
            name = "rsi_" + table + "_" + operation.split()[0]
            target = "OLD.project" if operation == "DELETE" else scope
            args = "NULL,'removed',NULL,NULL" if operation == "DELETE" else fields
            # Never turn a damaged evidence link into a second orphan event.
            valid = f"EXISTS(SELECT 1 FROM projects WHERE id={target})"
            if table == "tasks" and operation.startswith("UPDATE"):
                changed = " OR ".join(f"NEW.{key} IS NOT OLD.{key}" for key in columns.split(","))
                valid = f"({changed}) AND {valid}"
            if run != "NULL":
                valid += f" AND ({run} IS NULL OR EXISTS(SELECT 1 FROM runs WHERE id={run} AND project={target}))"
            if table == "project_knowledge" and operation == "UPDATE":
                # A cursor-only sweep must not create work for its own next pass.
                valid += " AND NEW.consolidated IS OLD.consolidated"
            if table == "calls":
                valid = f"({valid}) OR (NEW.project='model-center' AND NEW.run LIKE 'model-test-%')"
            db.execute(f"""CREATE TEMP TRIGGER IF NOT EXISTS {name} AFTER {operation} ON main.{table} WHEN {valid}
                         BEGIN
                           INSERT INTO events(project,run,kind,message,data,created)
                           VALUES ({target},{run},'{kind}','{kind}',rsi_notice({args}),
                                   (julianday('now')-2440587.5)*86400.0);
                         END""")


def stream_event(row):
    """Project historical audit rows through a closed vocabulary too."""
    try:
        raw = decode_object(row["data"])
    except RecursionError:
        raw = {}
    kind = row["kind"]
    if kind not in ("stage", "phase", "run", "task", "call", "knowledge", "learning", "native_tool",
                    "config", "models", "project"):
        kind = "change"
    data = _notice(raw.get("stage", raw.get("role")), raw.get("status", raw.get("state")),
                   raw.get("seconds"), raw.get("counts"))
    ms = raw.get("duration_ms")
    if type(ms) is int and 0 <= ms < 10**13:
        data["duration_ms"] = ms
    if kind == "native_tool":
        tool = raw.get("tool")
        data["tool"] = tool if isinstance(tool, str) and tool in _TOOLS else "unknown"
        invocation = raw.get("invocation")
        if isinstance(invocation, str) and invocation:
            data["invocation"] = hashlib.sha256(invocation.encode("utf-8", "replace")).hexdigest()[:24]
    run = row["run"]
    if isinstance(run, str) and re.fullmatch("[a-f0-9]{16}", run):
        data["run"] = run
    created = row["created"]
    if type(created) not in (float, int) or not math.isfinite(created):
        created = None
    return {"seq": row["seq"], "kind": kind, "created": created,
            "evidence_ref": "event/" + str(row["seq"]), **data}


class PooledConnection(sqlite3.Connection):
    """携带创建时数据库文件标识的连接，用于识别被整体替换的数据库。"""

    identity = None


class Store:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.path = self.root / "state.sqlite3"
        # 有界连接池；__init__ 的 DDL 迁移同样经由 connect() 走借出-归还路径。
        self._pool = queue.LifoQueue(maxsize=POOL_SIZE)
        self._pool_lock = threading.Lock()
        self._pool_generation = 0
        self.runtime_epoch = uuid.uuid4().hex
        self._event_identity = None
        self._notifications_ready = False
        self._clock_samples = {}
        self._connection_capacity = threading.BoundedSemaphore(MAX_CONNECTIONS + POOL_SIZE)
        self.connection_wait = CONNECTION_WAIT_SECONDS
        self._metrics_lock = threading.Lock()
        self._metrics = {"opened": 0, "borrowed": 0, "waiting": 0, "peak": 0}
        self._read_snapshot = threading.local()
        self._query_samples = deque(maxlen=128)
        self._wait_samples = deque(maxlen=512)
        self._slow_queries = deque(maxlen=20)
        self._query_context = contextvars.ContextVar("rsi_query_context", default={})
        self._active_snapshots = {}
        self._poll_log_windows = {}
        self._request_log_counts = {"observed": 0, "persisted": 0, "sampled_out": 0, "failed": 0}
        with self.connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] > 2:
                raise RuntimeError("Database schema is newer than this runtime")
            from .schema_migrations import apply, heal, validate_history
            # 先补账本再校验：已生效的迁移只回填账本行，不重放；无法确认时 heal 直接报错。
            heal(db)
            sealed = validate_history(db)
            if not sealed:
                self._bootstrap(db)
            apply(db)
            # 实例 ID 是启动期常量：打开状态目录时确定一次。只读端点（如
            # GET /api/attention）只读取它，不在请求里再开写事务；已有 ID 时
            # 连启动期写事务也不开。账本已 sealed 却缺 settings 表的历史库
            # （如只保留迁移痕迹的最小库）跳过初始化，不静默补建核心表。
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
                if not db.execute("SELECT 1 FROM settings WHERE key='instance-id'").fetchone():
                    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)",
                               ("instance-id", encode(uid())))

            _install_notifications(db)
            self._event_identity = db.identity
            self._notifications_ready = True

    def _bootstrap(self, db):
        from .schema_migrations import BOOTSTRAP_SCHEMA
        db.executescript(BOOTSTRAP_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        for field, definition in [("urgency", "INTEGER DEFAULT 0"), ("infra_retries", "INTEGER DEFAULT 0"),
                                  ("budget_waits", "INTEGER DEFAULT 0")]:
            if field not in {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}:
                db.execute("ALTER TABLE tasks ADD COLUMN " + field + " " + definition)
        if "provider" not in {row["name"] for row in db.execute("PRAGMA table_info(calls)")}:
            db.execute("ALTER TABLE calls ADD COLUMN provider TEXT DEFAULT 'openai'")
        if "unit_price" not in {row["name"] for row in db.execute("PRAGMA table_info(calls)")}:
            db.execute("ALTER TABLE calls ADD COLUMN unit_price REAL")
        if "unit" not in {row["name"] for row in db.execute("PRAGMA table_info(calls)")}:
            db.execute("ALTER TABLE calls ADD COLUMN unit TEXT DEFAULT 'unknown'")
        for field in ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "usage_known"]:
            if field not in {row["name"] for row in db.execute("PRAGMA table_info(calls)")}:
                db.execute("ALTER TABLE calls ADD COLUMN " + field + " INTEGER DEFAULT 0")
        db.execute("CREATE INDEX IF NOT EXISTS run_calls ON calls(run,created)")
        db.execute("CREATE INDEX IF NOT EXISTS created_calls ON calls(created)")
        for table in ("phase_times", "remote_waits"):
            if "duration" not in {row["name"] for row in db.execute("PRAGMA table_info(" + table + ")")}:
                db.execute("ALTER TABLE " + table + " ADD COLUMN duration REAL")
        # 只撤销旧版本遗留授权一次；之后保留用户明确保存的项目策略。
        migration = db.execute("SELECT 1 FROM settings WHERE key='delivery-policy-v2'").fetchone()
        if not migration:
            for row in db.execute("SELECT id,config FROM projects").fetchall():
                try:
                    config = json.loads(row["config"] or "{}")
                except (TypeError, ValueError):
                    config = {}
                if not isinstance(config, dict):
                    config = {}
                if "delivery" in config:
                    config["delivery"].update(mode="local", auto_merge=False)
                    db.execute("UPDATE projects SET config=? WHERE id=?", (encode(config), row["id"]))
            row = db.execute("SELECT value FROM settings WHERE key='config'").fetchone()
            if row:
                try:
                    config = json.loads(row["value"] or "{}")
                except (TypeError, ValueError):
                    config = {}
                if not isinstance(config, dict):
                    config = {}
                if "delivery" in config:
                    config["delivery"].update(mode="local", auto_merge=False)
                    db.execute("UPDATE settings SET value=? WHERE key='config'", (encode(config),))
            db.execute("INSERT INTO settings VALUES ('delivery-policy-v2','true')")
        db.execute("DELETE FROM schedules WHERE kind='deep'")
        db.execute("UPDATE tasks SET state='obsolete' WHERE source='system_deep' AND state IN ('queued','waiting_budget')")
        db.execute("INSERT OR IGNORE INTO task_completions SELECT id,project,updated FROM tasks "
                   "WHERE source NOT LIKE 'system_%' AND state IN ('awaiting_approval','pr_open','merged','completed')")
        checksum = self._migration_checksum(1)
        migration = db.execute("SELECT checksum FROM schema_migrations WHERE version=1").fetchone()
        if migration and migration["checksum"] != checksum:
            raise RuntimeError("Database migration checksum mismatch")
        db.execute("INSERT OR IGNORE INTO schema_migrations VALUES (1,?,?)", (checksum, time.time()))
        # Version 2 adds read-only observability tables and indexes.
        db.execute("DROP INDEX IF EXISTS request_log_created")
        checksum = self._migration_checksum(2)
        migration = db.execute("SELECT checksum FROM schema_migrations WHERE version=2").fetchone()
        if migration and migration["checksum"] != checksum:
            raise RuntimeError("Database migration checksum mismatch")
        db.execute("INSERT OR IGNORE INTO schema_migrations VALUES (2,?,?)", (checksum, time.time()))
        db.execute("PRAGMA user_version=2")

    @staticmethod
    def _migration_checksum(version):
        import hashlib
        return hashlib.sha256(("adaptive-rsi-schema-v" + str(version)).encode()).hexdigest()

    def _file_identity(self):
        try:
            info = self.path.stat()
        except OSError:
            return None
        return (info.st_dev, info.st_ino)

    def _new_connection(self):
        # WAL 持久保存在数据库文件中，busy timeout 由 connect(timeout=15) 设置；
        # 借出期间连接由单线程独占，check_same_thread=False 因此是安全的。
        db = sqlite3.connect(str(self.path), timeout=15, check_same_thread=False, factory=PooledConnection)
        try:
            db.identity = self._file_identity()
            if self._notifications_ready:
                _install_notifications(db)
            db.execute("PRAGMA journal_mode=WAL")
            # WAL 下 NORMAL 将每笔提交从 FULL fsync 降到 checkpoint 才落盘；
            # 崩溃只丢最后未 checkpoint 的事务，库不损坏，备份/恢复体系兜底。
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA journal_size_limit=%d" % WAL_SIZE_LIMIT_BYTES)
        except BaseException:
            db.close()
            raise
        return db

    @staticmethod
    def _prepare(db):
        # 调用方可能在持有期间改过连接级设置，每次借出重新确保生效（PRAGMA 幂等）。
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA journal_size_limit=%d" % WAL_SIZE_LIMIT_BYTES)
        return db

    @contextlib.contextmanager
    def connect(self):
        waiting_since = time.monotonic()
        with self._metrics_lock:
            self._metrics["waiting"] += 1
        if not self._connection_capacity.acquire(timeout=self.connection_wait):
            with self._metrics_lock:
                self._metrics["waiting"] -= 1
                self._metrics["timeouts"] = self._metrics.get("timeouts", 0) + 1
                waited = time.monotonic() - waiting_since
                self._metrics["wait_seconds"] = self._metrics.get("wait_seconds", 0) + waited
                self._wait_samples.append(waited)
            raise StoreBusy("Database connection capacity exhausted")
        with self._metrics_lock:
            self._metrics["waiting"] -= 1
            self._metrics["borrowed"] += 1
            self._metrics["peak"] = max(self._metrics["peak"], self._metrics["borrowed"])
            waited = time.monotonic() - waiting_since
            self._metrics["wait_seconds"] = self._metrics.get("wait_seconds", 0) + waited
            self._wait_samples.append(waited)
        db = None
        try:
            with self._pool_lock:
                generation = self._pool_generation
                try:
                    db = self._pool.get_nowait()
                except queue.Empty:
                    pass
            if db is not None and db.identity != self._file_identity():
                db.close()
                db = None
            if db is None:
                db = self._new_connection()
                with self._metrics_lock:
                    self._metrics["opened"] += 1
            try:
                self._prepare(db)
            except sqlite3.Error:
                db.close()
                db = None
                db = self._new_connection()
                self._prepare(db)
            yield db
            db.commit()
            with self._pool_lock:
                if generation == self._pool_generation:
                    try:
                        self._pool.put_nowait(db)
                        db = None
                    except queue.Full:
                        pass
        except sqlite3.OperationalError as exc:
            # SQLITE_BUSY/LOCKED 是瞬时写冲突，与容量超时共用可重试语义；
            # StoreBusy 仍是 OperationalError 子类，既有捕获方无需改动。
            if isinstance(exc, StoreBusy) or not _BUSY_MESSAGE.search(str(exc)):
                raise
            raise StoreBusy(str(exc)) from None
        finally:
            try:
                if db is not None:
                    try:
                        db.rollback()
                    except sqlite3.Error:
                        pass
                    try:
                        db.close()
                    except sqlite3.Error:
                        with self._metrics_lock:
                            self._metrics["close_failures"] = self._metrics.get("close_failures", 0) + 1
            finally:
                with self._metrics_lock:
                    self._metrics["borrowed"] -= 1
                self._connection_capacity.release()

    def close(self):
        """关闭池中空闲连接；已借出的连接由各自的 with 块负责关闭。"""
        with self._pool_lock:
            self._pool_generation += 1
            while True:
                try:
                    conn = self._pool.get_nowait()
                except queue.Empty:
                    return
                try:
                    conn.close()
                except Exception:
                    pass

    @contextlib.contextmanager
    def query_scope(self, **identity):
        context = dict(self._query_context.get())
        context.update({key: value for key, value in identity.items() if key in ("request", "run", "task")
                        and isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value)})
        token = self._query_context.set(context)
        try:
            yield
        finally:
            self._query_context.reset(token)

    def query(self, sql, args=()):
        started = time.monotonic()
        execution_seconds = None
        def execute(db):
            nonlocal execution_seconds
            began = time.monotonic()
            try:
                return [dict(row) for row in db.execute(sql, args).fetchall()]
            finally:
                execution_seconds = time.monotonic() - began
        try:
            active = getattr(self._read_snapshot, "connection", None)
            if active is not None:
                return execute(active)
            with self.connect() as db:
                return execute(db)
        finally:
            elapsed = time.monotonic() - started
            with self._metrics_lock:
                self._metrics["queries"] = self._metrics.get("queries", 0) + 1
                self._query_samples.append(elapsed)
                if execution_seconds is not None and execution_seconds > 0.1:
                    normalized = re.sub(r"'(?:''|[^'])*'", "?", " ".join(sql.split()))
                    self._slow_queries.append({"fingerprint": hashlib.sha256(normalized.encode()).hexdigest()[:16],
                                               "seconds": execution_seconds, "total_seconds": elapsed, "at": time.time(),
                                               "context": dict(self._query_context.get())})

    def stream(self, sql, args=()):
        """Yield rows without materializing an unbounded result set."""
        active = getattr(self._read_snapshot, "connection", None)
        if active is not None:
            for row in active.execute(sql, args):
                yield dict(row)
            return
        with self.connect() as db:
            for row in db.execute(sql, args):
                yield dict(row)

    def one(self, sql, args=()):
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def execute(self, sql, args=(), busy_timeout=None):
        active = getattr(self._read_snapshot, "connection", None)
        if active is not None:
            active.execute(sql, args)
            return
        with self.connect() as db:
            if busy_timeout is None:
                db.execute(sql, args)
                return
            previous = db.execute("PRAGMA busy_timeout").fetchone()[0]
            db.execute("PRAGMA busy_timeout=%d" % busy_timeout)
            try:
                db.execute(sql, args)
            finally:
                try:
                    db.execute("PRAGMA busy_timeout=%d" % previous)
                except sqlite3.Error:
                    pass

    @contextlib.contextmanager
    def snapshot(self):
        """Serve related reads from one SQLite transaction on this thread."""
        active = getattr(self._read_snapshot, "connection", None)
        if active is not None:
            yield active
            return
        with self.connect() as db:
            db.execute("BEGIN")
            self._read_snapshot.connection = db
            token = uuid.uuid4().hex
            with self._metrics_lock:
                self._active_snapshots[token] = time.monotonic()
            try:
                yield db
            finally:
                with self._metrics_lock:
                    self._active_snapshots.pop(token, None)
                self._read_snapshot.connection = None

    def wal_diagnostics(self, checkpoint=False):
        """A passive checkpoint never waits for readers; truncation only runs unpinned."""
        now = time.monotonic()
        with self._metrics_lock:
            ages = [max(0, now - started) for started in self._active_snapshots.values()]
        result = {"active_snapshots": len(ages), "oldest_snapshot_seconds": max(ages, default=0),
                  "snapshot_scope": "this_process", "checked_at": time.time()}
        if checkpoint:
            with self.connect() as db:
                busy, pages, copied = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                result.update(busy=bool(busy), wal_pages=pages, checkpointed_pages=copied,
                              pending_pages=max(0, pages - copied), mode="passive",
                              journal_size_limit_bytes=db.execute("PRAGMA journal_size_limit").fetchone()[0])
                result.update(self._truncate_wal(db, result["pending_pages"], result["active_snapshots"]))
            result["wal_bytes"] = self._wal_file_bytes()
            if result.get("truncate") == "error":
                try:
                    self.event("wal_truncate_failed", "WAL truncate failed",
                               data={"error_type": result["truncate_error"],
                                     "journal_size_limit_bytes": result["journal_size_limit_bytes"]})
                except Exception:
                    logging.getLogger(__name__).exception("WAL truncate failure persistence failed")
            self._wal_snapshot = result
        else:
            previous = getattr(self, "_wal_snapshot", {})
            result.update({key: value for key, value in previous.items()
                           if key not in ("active_snapshots", "oldest_snapshot_seconds", "checked_at", "snapshot_scope")})
            result["checkpoint_checked_at"] = previous.get("checked_at")
        return result

    def _wal_file_bytes(self):
        try:
            return Path(str(self.path) + "-wal").stat().st_size
        except OSError:
            return 0

    def _truncate_wal(self, db, pending_pages, active_snapshots):
        """PASSIVE 只把页写回主库；没有残留页与本进程快照时再截断文件本身。

        读者仍可能来自其他进程或普通连接，所以 TRUNCATE 只等
        WAL_TRUNCATE_BUSY_MS；busy 或错误都只写进报告，不改变不等待读者的语义。
        """
        if pending_pages or active_snapshots:
            return {"truncated": False,
                    "truncate": "skipped_pending" if pending_pages else "skipped_snapshot"}
        previous = db.execute("PRAGMA busy_timeout").fetchone()[0]
        db.execute("PRAGMA busy_timeout=%d" % WAL_TRUNCATE_BUSY_MS)
        try:
            busy, _, _ = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error as exc:
            logging.getLogger(__name__).warning("WAL truncate skipped (%s: %s)", type(exc).__name__, exc)
            return {"truncated": False, "truncate": "error", "truncate_error": type(exc).__name__}
        finally:
            try:
                db.execute("PRAGMA busy_timeout=%d" % previous)
            except sqlite3.Error:
                pass
        return {"truncated": not busy, "truncate": "busy" if busy else "ok"}

    def record_request(self, request, method, path, status, started, ended, error_code=""):
        polls = {"/api/state", "/api/events", "/api/usage", "/api/auth/status", "/api/operation"}
        sampled = method == "GET" and path in polls and 200 <= status < 400
        window = int(time.monotonic() // 60)
        with self._metrics_lock:
            self._request_log_counts["observed"] += 1
            if sampled:
                if self._poll_log_windows.get(path) == window:
                    self._request_log_counts["sampled_out"] += 1
                    return False
                self._poll_log_windows[path] = window
        try:
            # 请求日志是 best-effort：写锁被占用（如后台长写）时不排队等待，
            # 立即放弃并计入 failed，避免已响应的 handler 线程继续占着连接名额。
            self.execute("INSERT INTO request_log VALUES (?,?,?,?,?,?,?)",
                         (request, method, path[:300], status, started, ended, error_code[:100]),
                         busy_timeout=0)
        except Exception:
            with self._metrics_lock:
                self._request_log_counts["failed"] += 1
                if sampled and self._poll_log_windows.get(path) == window:
                    self._poll_log_windows.pop(path, None)
            raise
        with self._metrics_lock:
            self._request_log_counts["persisted"] += 1
        return True

    def metrics(self, integrity=False):
        with self._metrics_lock:
            borrowed = self._metrics["borrowed"]
            values = dict(self._metrics)
            waits = sorted(self._wait_samples)
            quantile = lambda fraction: waits[max(0, math.ceil(len(waits) * fraction) - 1)] if waits else None
            values.update(wait_p50_seconds=quantile(.5), wait_p95_seconds=quantile(.95), wait_p99_seconds=quantile(.99),
                          wait_samples=len(waits), wait_window=512, wait_quantile="nearest_rank",
                          wait_timeout_seconds=self.connection_wait,
                          wait_scope="completed_admissions_including_timeouts_this_process",
                          slow_queries=list(self._slow_queries))
            values["request_logging"] = {**self._request_log_counts, "poll_sample_seconds": 60,
                                         "counter_scope": "this_process", "errors_and_writes": "all"}
        with self.connect() as db:
            values.update({
                "database_bytes": self.path.stat().st_size if self.path.exists() else 0,
                "wal_bytes": self._wal_file_bytes(),
                "wal_size_limit_bytes": db.execute("PRAGMA journal_size_limit").fetchone()[0],
                "page_count": db.execute("PRAGMA page_count").fetchone()[0],
                "page_size": db.execute("PRAGMA page_size").fetchone()[0],
                "busy_timeout_ms": db.execute("PRAGMA busy_timeout").fetchone()[0],
            })
            if integrity:
                deadline = time.monotonic() + 2
                db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                try:
                    rows = db.execute("PRAGMA foreign_key_check").fetchmany(101)
                    self._integrity_snapshot = {"foreign_key_violations": len(rows),
                        "foreign_key_truncated": len(rows) > 100, "foreign_key_checked_at": time.time()}
                except sqlite3.OperationalError:
                    self._integrity_snapshot = {"foreign_key_violations": None,
                        "foreign_key_check": "budget_exceeded", "foreign_key_checked_at": time.time()}
                finally:
                    db.set_progress_handler(None, 0)
        values.update(getattr(self, "_integrity_snapshot", {"foreign_key_violations": None,
                                                          "foreign_key_check": "not_requested"}))
        values.update(idle=self._pool.qsize(), borrowed=borrowed, limit=MAX_CONNECTIONS + POOL_SIZE)
        return values

    def task_duration_model(self):
        rows = self.query("SELECT max(0,ended-started) AS seconds FROM runs "
                          "WHERE ended IS NOT NULL AND started IS NOT NULL ORDER BY ended DESC LIMIT 128")
        samples = [row["seconds"] for row in rows]
        return {"samples": len(samples), "median_seconds": statistics.median(samples) if samples else 0.0,
                "source": "completed_runs", "window": 128}

    def schema_migrations(self):
        return self.query("SELECT version,checksum,applied FROM schema_migrations ORDER BY version")

    def relationship_audit(self, limit=100):
        checks = {
            "tasks_without_project": "SELECT t.id FROM tasks t LEFT JOIN projects p ON p.id=t.project WHERE p.id IS NULL",
            "runs_without_project": "SELECT r.id FROM runs r LEFT JOIN projects p ON p.id=r.project WHERE p.id IS NULL",
            "run_project_mismatch": "SELECT r.id FROM runs r JOIN tasks t ON t.id=r.task WHERE r.project IS NOT t.project",
            "runs_without_task": "SELECT r.id FROM runs r LEFT JOIN tasks t ON t.id=r.task WHERE r.task IS NOT NULL AND t.id IS NULL",
            "events_without_project": "SELECT e.seq FROM events e LEFT JOIN projects p ON p.id=e.project WHERE e.project IS NOT NULL AND p.id IS NULL AND NOT (e.project='model-center' AND coalesce(e.run,'') LIKE 'model-test-%')",
            "events_without_run": "SELECT e.seq FROM events e LEFT JOIN runs r ON r.id=e.run WHERE e.run IS NOT NULL AND r.id IS NULL AND e.run NOT LIKE 'model-test-%'",
            "event_project_mismatch": "SELECT e.seq FROM events e JOIN runs r ON r.id=e.run WHERE e.project IS NOT NULL AND e.project IS NOT r.project",
            "candidates_without_project": "SELECT c.id FROM candidates c LEFT JOIN projects p ON p.id=c.project WHERE p.id IS NULL",
            "invalid_candidate_parent": "SELECT c.id FROM candidates c LEFT JOIN candidates p ON p.id=c.parent WHERE c.parent IS NOT NULL AND (p.id IS NULL OR p.project IS NOT c.project OR p.kind IS NOT c.kind)",
            "cases_without_project": "SELECT c.id FROM cases c LEFT JOIN projects p ON p.id=c.project WHERE p.id IS NULL",
            "skills_without_project": "SELECT s.id FROM skills s LEFT JOIN projects p ON p.id=s.project WHERE p.id IS NULL",
            "invalid_skill_task": "SELECT s.id FROM skills s LEFT JOIN tasks t ON t.id=s.task WHERE s.task IS NOT NULL AND (t.id IS NULL OR t.project IS NOT s.project)",
            "calls_without_run": "SELECT c.id FROM calls c LEFT JOIN runs r ON r.id=c.run WHERE c.run IS NOT NULL AND c.run NOT LIKE 'model-test-%' AND r.id IS NULL",
            "calls_without_project": "SELECT c.id FROM calls c LEFT JOIN projects p ON p.id=c.project WHERE p.id IS NULL AND NOT (coalesce(c.project,'')='model-center' AND coalesce(c.run,'') LIKE 'model-test-%')",
            "call_project_mismatch": "SELECT c.id FROM calls c JOIN runs r ON r.id=c.run WHERE c.project IS NOT r.project",
            "schedules_without_project": "SELECT s.project FROM schedules s LEFT JOIN projects p ON p.id=s.project WHERE p.id IS NULL",
            "decisions_without_task": "SELECT d.task FROM task_decisions d LEFT JOIN tasks t ON t.id=d.task WHERE t.id IS NULL",
            "revisions_without_task": "SELECT d.id FROM task_revisions d LEFT JOIN tasks t ON t.id=d.task WHERE t.id IS NULL",
            "snapshots_without_revision": "SELECT s.revision FROM task_revision_snapshots s LEFT JOIN task_revisions r ON r.id=s.revision WHERE r.id IS NULL",
            "invalid_dependencies": "SELECT d.task FROM task_dependencies d LEFT JOIN tasks t ON t.id=d.task LEFT JOIN tasks p ON p.id=d.dependency WHERE t.id IS NULL OR p.id IS NULL OR t.project IS NOT p.project OR t.id=p.id",
            "invalid_group_members": "SELECT m.group_task FROM task_group_members m LEFT JOIN tasks g ON g.id=m.group_task LEFT JOIN tasks t ON t.id=m.original_task WHERE g.id IS NULL OR t.id IS NULL OR g.project IS NOT t.project OR g.id=t.id",
            "invalid_submissions": "SELECT s.request FROM submissions s LEFT JOIN tasks t ON t.id=s.task WHERE t.id IS NULL OR s.project IS NOT t.project",
            "invalid_completions": "SELECT c.task FROM task_completions c LEFT JOIN tasks t ON t.id=c.task WHERE t.id IS NULL OR c.project IS NOT t.project",
            "phases_without_run": "SELECT p.id FROM phase_times p LEFT JOIN runs r ON r.id=p.run WHERE r.id IS NULL",
            "waits_without_run": "SELECT w.id FROM remote_waits w LEFT JOIN runs r ON r.id=w.run WHERE r.id IS NULL",
            "stages_without_run": "SELECT s.run FROM stages s LEFT JOIN runs r ON r.id=s.run WHERE r.id IS NULL",
        }
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Relationship audit limit must be 1..1000")
        result = {}
        truncated = {}
        from .storage_tools import evidence_ownership_checks
        with self.snapshot() as db:
            checks.update(evidence_ownership_checks(db))
            for name, sql in checks.items():
                rows = self.query(sql + " LIMIT ?", (limit + 1,))
                result[name] = [row[next(iter(row))] for row in rows[:limit]]
                truncated[name] = len(rows) > limit
        result["_truncated"] = truncated
        result["_limit"] = limit
        return result

    def quarantine_orphans(self, limit=100):
        """Move provable orphan rows into an audit table without deleting evidence."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Relationship audit limit must be 1..1000")
        now = time.time()
        moved = {}
        has_more = False
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT s.rowid AS original_rowid,s.* FROM stages s LEFT JOIN runs r ON r.id=s.run WHERE r.id IS NULL "
                              "ORDER BY s.run,s.stage,s.rowid LIMIT ?", (limit + 1,)).fetchall()
            for row in rows[:limit]:
                evidence = dict(row)
                original_rowid = evidence.pop("original_rowid")
                db.execute("INSERT INTO relationship_quarantine(table_name,row_id,data,created) VALUES ('stages',?,?,?)",
                           (str(original_rowid), encode(evidence), now))
                db.execute("DELETE FROM stages WHERE rowid=?", (original_rowid,))
            moved["stages_without_run"] = min(len(rows), limit)
            has_more = has_more or len(rows) > limit
            # 与 relationship_audit 的 invalid_dependencies 同一判定：依赖指向已删任务、
            # 任务本身已删、跨项目或自环的行是结构性孤儿。它们让 ready_clause 的
            # p.id IS NULL 分支把任务永久判为 not-ready；隔离后任务恢复可调度，
            # 原行留在 relationship_quarantine，受挡任务各得一条事件证据。
            rows = db.execute("SELECT d.rowid AS original_rowid,d.*,t.project AS task_project "
                              "FROM task_dependencies d LEFT JOIN tasks t ON t.id=d.task "
                              "LEFT JOIN tasks p ON p.id=d.dependency "
                              "WHERE t.id IS NULL OR p.id IS NULL OR t.project IS NOT p.project OR t.id=p.id "
                              "ORDER BY d.rowid LIMIT ?", (limit + 1,)).fetchall()
            for row in rows[:limit]:
                evidence = dict(row)
                original_rowid = evidence.pop("original_rowid")
                db.execute("INSERT INTO relationship_quarantine(table_name,row_id,data,created) "
                           "VALUES ('task_dependencies',?,?,?)",
                           (str(original_rowid), encode(evidence), now))
                db.execute("DELETE FROM task_dependencies WHERE rowid=?", (original_rowid,))
                db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,NULL,?,?,?,?)",
                           (row["task_project"], "dependency_orphan_quarantined",
                            "Orphaned dependency reference quarantined; task readiness re-evaluated",
                            encode({"task": evidence["task"], "dependency": evidence["dependency"]}), now))
            moved["invalid_dependencies"] = min(len(rows), limit)
            has_more = has_more or len(rows) > limit
            moved["has_more"] = has_more
            return moved

    def config_revision(self, project=None):
        row = self.one("SELECT value FROM settings WHERE key=?", ("config-revision:" + (project or "global"),))
        return int(row["value"]) if row and str(row["value"]).isdigit() else 0

    def bump_config_revision(self, project=None, expected=None):
        key = "config-revision:" + (project or "global")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            current = int(row["value"]) if row and str(row["value"]).isdigit() else 0
            if expected is not None and int(expected) != current:
                raise ValueError("Configuration changed in another window; reload before saving")
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, str(current + 1)))
            return current + 1

    def setting(self, key, default=None):
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        try:
            return json.loads(row["value"]) if row else default
        except (ValueError, TypeError):
            # Configuration and credential registry corruption must reach their repair/rejection flows.
            if key in ('config', 'credential-cleanup-pending') or key.startswith('config:'):
                raise
            return default

    def put_namespaced_setting(self, namespace, key, value, version=1, ttl=None):
        """Typed and versioned settings envelope with unified wire format."""
        if not isinstance(namespace, str) or not namespace or ':' in namespace:
            raise ValueError("Invalid settings namespace")
        if not isinstance(key, str) or not key or type(version) is not int or version < 1:
            raise ValueError("Invalid settings key or version")
        if ttl is not None and (type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 0):
            raise ValueError("Invalid settings TTL")
        if type(value) not in (dict, list, str, int, float, bool, type(None)):
            raise ValueError("Settings value must be a JSON type")
        try:
            json.dumps(value, allow_nan=False)
        except (ValueError, TypeError) as exc:
            raise ValueError("Settings value must be finite JSON") from exc
        envelope = {
            "version": version,
            "type": type(value).__name__,
            "value": value,
            "expires": time.time() + ttl if ttl is not None else None,
        }
        legacy_key = namespace + ':' + key
        envelope_key = 'namespace:' + namespace + ':' + key
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not legacy_key.startswith('namespace:'):
                db.execute("DELETE FROM settings WHERE key=?", (legacy_key,))
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (envelope_key, encode(envelope)))

    def namespaced_setting(self, namespace, key, expected_type, version=1, default=None, now=None):
        if not isinstance(namespace, str) or not namespace or ':' in namespace:
            return default
        if not isinstance(key, str) or not key or type(version) is not int or version < 1:
            return default
        target_type = type(None) if expected_type is None else expected_type
        if target_type not in (dict, list, str, int, float, bool, type(None)):
            return default

        envelope_key = 'namespace:' + namespace + ':' + key
        legacy_key = namespace + ':' + key
        is_legacy_eligible = not legacy_key.startswith('namespace:')

        current_time = time.time() if now is None else now

        def _parse(raw_str):
            try:
                raw = json.loads(raw_str)
            except (ValueError, TypeError):
                return False, None, False
            is_env = (
                isinstance(raw, dict)
                and set(raw.keys()) <= {"version", "type", "value", "expires"}
                and "version" in raw
                and "type" in raw
                and "value" in raw
            )
            return True, raw, is_env

        def _eval_env(env):
            if not isinstance(env.get("version"), int) or env.get("version") != version:
                return False, default
            val = env.get("value")
            if type(val) is not target_type or env.get("type") != target_type.__name__:
                return False, default
            expires = env.get("expires")
            if expires is not None and (type(expires) not in (int, float) or not math.isfinite(expires) or
                                        expires <= current_time):
                return False, default
            return True, val

        # 1. 读快速路径（无事务）：检查规范信封键
        row = self.one("SELECT value FROM settings WHERE key=?", (envelope_key,))
        if row is not None:
            valid, raw, is_env = _parse(row["value"])
            if not valid:
                return default
            if is_env:
                ok, val = _eval_env(raw)
                return val if ok else default
            # row 存在但非信封格式（存量旧数据直接写入了带 namespace: 前缀键），需锁内就地升级

        # 2. envelope_key 未命中时，无锁探测 legacy_key（若有资格）
        if row is None:
            if not is_legacy_eligible:
                return default
            leg_peek = self.one("SELECT value FROM settings WHERE key=?", (legacy_key,))
            if leg_peek is None:
                return default
            valid, raw, is_env = _parse(leg_peek["value"])
            if not valid:
                return default
            # 探测命中候选旧数据，进入事务复核并条件迁移

        # 3. 惰性升级/迁移写事务：在 BEGIN IMMEDIATE 内重新 SELECT 目标与源，防止覆盖并发新值
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur_env = db.execute("SELECT value FROM settings WHERE key=?", (envelope_key,)).fetchone()
            if cur_env is not None:
                valid, cur_raw, cur_is_env = _parse(cur_env["value"])
                if not valid:
                    return default
                if cur_is_env:
                    # 并发写者已提交新信封，放弃迁移，按当前信封返回值
                    ok, val = _eval_env(cur_raw)
                    return val if ok else default
                else:
                    # 存量旧格式就地升级
                    if type(cur_raw) is not target_type:
                        return default
                    upgraded = {
                        "version": version,
                        "type": target_type.__name__,
                        "value": cur_raw,
                        "expires": None,
                    }
                    db.execute("UPDATE settings SET value=? WHERE key=? AND value=?",
                               (encode(upgraded), envelope_key, cur_env["value"]))
                    return cur_raw

            # envelope_key 仍不存在，检查 legacy_key
            if not is_legacy_eligible:
                return default

            cur_leg = db.execute("SELECT value FROM settings WHERE key=?", (legacy_key,)).fetchone()
            if cur_leg is None:
                return default

            valid, cur_raw, cur_is_env = _parse(cur_leg["value"])
            if not valid:
                return default

            if cur_is_env:
                ok, val = _eval_env(cur_raw)
                if not ok:
                    return default
                # 条件写入规范信封，并仅在源值一致时删除旧键
                ins = db.execute("INSERT OR IGNORE INTO settings VALUES (?,?)",
                                 (envelope_key, encode(cur_raw)))
                if ins.rowcount == 1:
                    db.execute("DELETE FROM settings WHERE key=? AND value=?",
                               (legacy_key, cur_leg["value"]))
                    return val
                # 若目标已并发写入，重新按当前目标返回
                after_env = db.execute("SELECT value FROM settings WHERE key=?", (envelope_key,)).fetchone()
                if after_env is not None:
                    v_a, r_a, env_a = _parse(after_env["value"])
                    if v_a and env_a:
                        ok_a, val_a = _eval_env(r_a)
                        return val_a if ok_a else default
                return default
            else:
                if type(cur_raw) is not target_type:
                    return default
                upgraded = {
                    "version": version,
                    "type": target_type.__name__,
                    "value": cur_raw,
                    "expires": None,
                }
                ins = db.execute("INSERT OR IGNORE INTO settings VALUES (?,?)",
                                 (envelope_key, encode(upgraded)))
                if ins.rowcount == 1:
                    db.execute("DELETE FROM settings WHERE key=? AND value=?",
                               (legacy_key, cur_leg["value"]))
                    return cur_raw
                # 若目标已并发写入，重新按当前目标返回
                after_env = db.execute("SELECT value FROM settings WHERE key=?", (envelope_key,)).fetchone()
                if after_env is not None:
                    v_a, r_a, env_a = _parse(after_env["value"])
                    if v_a and env_a:
                        ok_a, val_a = _eval_env(r_a)
                        return val_a if ok_a else default
                return default

    def put_setting(self, key, value):
        self.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, encode(value)))

    def pop_setting(self, key, default=None):
        """读取并删除一个 settings 键；空值与缺失同样幂等，供意图类消费键使用。"""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if row:
                db.execute("DELETE FROM settings WHERE key=?", (key,))
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (ValueError, TypeError):
            return default

    def reserve_case_exposure(self, project, case, experiment, limit):
        key = "case-exposure:" + experiment + ":" + case
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
                return key
            if db.execute("UPDATE cases SET uses=uses+1 WHERE id=? AND project=? AND uses<?",
                          (case, project, limit)).rowcount != 1:
                raise ValueError("Evaluation case exposure is unavailable or exhausted")
            db.execute("INSERT INTO settings VALUES (?,?)", (key, encode({"state": "possible_exposure",
                "case": case, "experiment": experiment, "created": time.time()})))
        return key

    def event_bounds(self):
        identity = self._file_identity()
        with self._pool_lock:
            if identity != self._event_identity:
                self._event_identity = identity
                self.runtime_epoch = uuid.uuid4().hex
        return self.one("SELECT (SELECT min(seq) FROM events) AS oldest, "
                        "coalesce((SELECT seq FROM sqlite_sequence WHERE name='events'),0) AS latest")

    def event_cursor(self, project):
        """Read alongside /state or alone for a cheap periodic consistency check."""
        with self.snapshot():
            latest = self.event_bounds()["latest"]
            # Separate indexed seeks avoid scanning a busy unrelated project.
            relevant = max(self.one("SELECT coalesce(max(seq),0) AS seq FROM events WHERE project IS ?",
                                    (scope,))["seq"] for scope in (project, None, "", "global"))
            return {"runtime_epoch": self.runtime_epoch, "latest_seq": latest, "project_seq": relevant,
                    "config_revision": self.config_revision(project),
                    "global_config_revision": self.config_revision()}

    def events_since(self, since, project=None, limit=128):
        sql = ("SELECT seq,run,kind,created,substr(data,1,8192) AS data FROM events WHERE seq>? "
               + ("AND (project=? OR project IS NULL OR project='' OR "
                  "(project='global' AND kind IN ('config','models'))) " if project else "")
               + "ORDER BY seq ASC LIMIT ?")
        args = (since, project, limit) if project else (since, limit)
        return [stream_event(row) for row in self.query(sql, args)]

    def tool_history(self, run, before=2**63 - 1):
        rows = self.query("SELECT seq,run,kind,created,substr(data,1,8192) AS data FROM events "
                          "WHERE run=? AND kind='native_tool' AND seq<? ORDER BY seq DESC LIMIT 513", (run, before))
        return {"tools": [stream_event(row) for row in reversed(rows[:512])],
                "tools_truncated": len(rows) > 512}

    def event(self, kind, message, project=None, run=None, data=None, *, db=None):
        execute = self.execute if db is None else db.execute
        execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
                (project, run, kind, message, encode(data or {}), time.time()))

    def add_task(self, project, source, key, title, body="", evidence=None, acceptance=None,
                 priority=50, overrides=None, request_id=None, request_signature=None, *, observation=None,
                 enable_project=False):
        task = uid()
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM settings WHERE key=?", ("project-archived:" + project,)).fetchone():
                raise ValueError("Project is archived; restore it before starting work")
            if request_id:
                prior = db.execute("SELECT * FROM submissions WHERE project=? AND request=?", (project, request_id)).fetchone()
                if prior:
                    if prior["signature"] != request_signature:
                        raise ValueError("Submission ID was already used with different content")
                    return prior["task"]
            db.execute("""INSERT OR IGNORE INTO tasks
                (id,project,source,fingerprint,title,body,evidence,acceptance,state,priority,
                 overrides,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (task, project, source, key, title[:300], body[:30000], encode(evidence or []),
                        encode(acceptance or []), "queued", priority, encode(overrides or {}), now, now))
            row = db.execute("SELECT id FROM tasks WHERE project=? AND fingerprint=?", (project, key)).fetchone()
            if enable_project and source == "goal" and row["id"] == task:
                db.execute("UPDATE projects SET paused=0 WHERE id=?", (project,))
                self.event("resumed", "Project enabled with a new goal", project, db=db)
            if observation is not None:
                from .maintenance_evidence import record_observation
                record_observation(db, row["id"], observation, "discovered" if row["id"] == task else "retained")
            if request_id:
                db.execute("INSERT INTO submissions VALUES (?,?,?,?)", (project, request_id, request_signature, row["id"]))
        return row["id"]

    def deferred_tasks(self, project):
        return self.query("""
            SELECT t.id,t.body,t.evidence,d.task IS NOT NULL AS has_decision,
                   CASE WHEN d.task IS NOT NULL THEN d.data
                        WHEN r.id IS NOT NULL THEN r.result ELSE s.value END AS prior
            FROM tasks t
            LEFT JOIN task_decisions d ON d.task=t.id
            LEFT JOIN runs r ON r.rowid=CASE WHEN d.task IS NULL THEN (
                SELECT rowid FROM runs WHERE task=t.id ORDER BY started DESC,rowid DESC LIMIT 1
            ) END
            LEFT JOIN settings s ON d.task IS NULL AND r.id IS NULL AND s.key='triage-state:' || t.id
            WHERE t.project=? AND t.state='deferred'
        """, (project,))

    def defer(self, task, decision):
        """把 queued/deferred 任务置为 deferred 并记录决策；终态或已认领任务拒绝改写。

        守卫与 decide() 的 `state='queued'` 一致：reassess_deferred() 之外也允许
        从排队态直接挂起，但已 merged/cancelled/awaiting_approval 等状态不能被
        一次误调用退回暂缓而丢失事实。
        """
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE tasks SET state='deferred',updated=? WHERE id=? AND state IN ('queued','deferred')",
                                 (time.time(), task)).rowcount
            if not changed:
                return False
            db.execute("INSERT OR REPLACE INTO task_decisions VALUES (?,?,?)", (task, encode(decision), time.time()))
            return True

    def decide(self, task, state, decision):
        """批量初筛决定落库：决定与理由写入 task_decisions，状态仅从排队转变。

        同指纹的既有任务（如已完成、过时）不被覆盖；此时也不写决定，
        与升级前「守卫失败即无可见变化」的行为一致。
        """
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE tasks SET state=?,updated=? WHERE id=? AND state='queued'",
                                 (state, time.time(), task)).rowcount
            if changed:
                db.execute("INSERT OR REPLACE INTO task_decisions VALUES (?,?,?)",
                           (task, encode(decision), time.time()))
        return bool(changed)

    def phase(self, run, name):
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM runs WHERE id=? AND ended IS NULL", (run,)).fetchone():
                return
            active = db.execute("SELECT phase FROM phase_times WHERE run=? AND ended IS NULL ORDER BY id DESC LIMIT 1", (run,)).fetchone()
            if not active or active["phase"] != name:
                self._end_spans(db, "phase_times", run, now)
                cursor = db.execute("INSERT INTO phase_times(run,phase,started) VALUES (?,?,?)", (run, name, now))
                self._clock_samples[("phase_times", cursor.lastrowid)] = time.monotonic()

    def _end_spans(self, db, table, run, now):
        if table not in ("phase_times", "remote_waits"):
            raise ValueError("Invalid span table")
        for row in db.execute("SELECT id,started FROM " + table + " WHERE run=? AND ended IS NULL", (run,)).fetchall():
            began = self._clock_samples.pop((table, row["id"]), None)
            # _clock_samples 命中时用单调时钟。未命中（重启后由新进程收尾、或跨进程
            # 代收尾）时 span 的真实执行时长无法还原：started 到 death 之间夹了进程
            # 停机窗口，墙钟差必然高估。phase_times 记 -1 作为「未测量」标记——
            # 读模型用 max(0,duration) 折算为 0 贡献，phase_seconds 不被停机时长
            # 抬高；duration<0 可机器判别。remote_waits 语义不同：远端在停机期间
            # 确实仍在等待，保留墙钟差。started 为 NULL 时按 0 计，不虚构时长。
            if began is not None:
                elapsed = max(0, time.monotonic() - began)
            elif row["started"] is not None:
                elapsed = -1 if table == "phase_times" else max(0, now - row["started"])
            else:
                elapsed = 0
            db.execute("UPDATE " + table + " SET ended=?,duration=? WHERE id=?", (now, elapsed, row["id"]))

    def remote_wait(self, run, reason, now):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM runs WHERE id=? AND ended IS NULL", (run,)).fetchone():
                # 与 phase() 同一守卫：已结束 run 不再开新 span，只顺手收掉残留
                # 的 open span，否则 ended IS NULL 的孤儿行会让清理逻辑永远跳过。
                self._end_spans(db, "remote_waits", run, now)
                return
            active = db.execute("SELECT reason FROM remote_waits WHERE run=? AND ended IS NULL ORDER BY id DESC LIMIT 1", (run,)).fetchone()
            if active and active["reason"] == reason:
                return
            self._end_spans(db, "remote_waits", run, now)
            if reason:
                cursor = db.execute("INSERT INTO remote_waits(run,reason,started) VALUES (?,?,?)", (run, reason, now))
                self._clock_samples[("remote_waits", cursor.lastrowid)] = time.monotonic()

    @staticmethod
    def queue_order(display=False):
        rank = "(priority + min(20, (? - created)/86400.0))"
        if display:
            return ("CASE WHEN " + Store.ready_clause() + " THEN 0 WHEN state='queued' THEN 1 ELSE 2 END,"
                    "CASE WHEN state='queued' THEN urgency ELSE 0 END DESC,"
                    "CASE WHEN state='queued' THEN " + rank + " ELSE NULL END DESC,"
                    "CASE WHEN state='queued' THEN created ELSE -updated END,id")
        return "urgency DESC," + rank + " DESC,created,id"

    @staticmethod
    def ready_clause():
        return ("state='queued' AND available<=? AND NOT EXISTS "
                "(SELECT 1 FROM task_dependencies d LEFT JOIN tasks p ON p.id=d.dependency "
                "WHERE d.task=tasks.id AND (p.id IS NULL OR p.state<>'merged')) AND " + settlement.NO_HOLD)

    @staticmethod
    def claim_keys(fair=False):
        """claim 候选分页的排序键：DESC 列取负归一为升序，ORDER BY 与续页谓词共用同一组表达式。

        COALESCE 只为 NULL 行给出确定值（priority 的列默认值是 50）：键里出现 NULL
        会让 keyset 比较结果为 NULL，续页会静默跳过其后的候选。非 NULL 行的顺序与
        queue_order() 一致。
        """
        rank = "(COALESCE(priority,50) + min(20, (? - COALESCE(created,0))/86400.0))"
        keys = ["-COALESCE(urgency,0)", "-" + rank, "COALESCE(created,0)", "id"]
        if fair:
            keys.insert(0, "CASE WHEN source='system_delivery' THEN 1 ELSE 0 END")
        return keys

    @staticmethod
    def claim_key(row, now, fair=False):
        """按 claim_keys 的表达式在 Python 侧重算同一行键，供 keyset 续页使用。"""
        created = row["created"] or 0
        priority = row["priority"] if row["priority"] is not None else 50
        key = [-(row["urgency"] or 0),
               -(priority + min(20, (now - created) / 86400.0)),
               created, row["id"]]
        if fair:
            key.insert(0, 1 if row["source"] == "system_delivery" else 0)
        return tuple(key)

    @staticmethod
    def project_claim_key(now, waiting_since, worker_seconds, weight, service):
        age = max(0, now - waiting_since)
        if age >= 3600:
            return (0, -age, service)
        return (1, worker_seconds / max(1, weight), service)

    @staticmethod
    def compatible_source_clause(active_sources):
        if len(active_sources) >= 2:
            return None
        if not active_sources:
            return ""
        # Remote delivery and Issue synchronization share candidate state; serialize
        # them, while allowing Issue polling beside work in an isolated snapshot.
        if active_sources[0] in ("system_publish", "system_delivery"):
            return None
        return (" AND source NOT IN ('system_issues','system_publish','system_delivery')"
                if active_sources[0] == "system_issues" else " AND source='system_issues'")

    @staticmethod
    def compatible_source(active_sources, source):
        if len(active_sources) >= 2:
            return False
        if not active_sources:
            return True
        active = active_sources[0]
        return ((active == "system_issues" and source not in ("system_issues", "system_publish", "system_delivery")) or
                (source == "system_issues" and active not in ("system_issues", "system_publish", "system_delivery")))

    def claim(self, project, config, *, single_goal=None):
        # 候选扫描与状态改写分段：队列被坏任务污染时，单次 claim 若在同一个
        # BEGIN IMMEDIATE 内逐条拉黑全部坏任务，写锁持有时间会随坏任务数线性
        # 增长，期间所有其他写者被 busy-timeout 挡住。改为只读快照扫描 +
        # 每条坏任务一个条件写的短事务：拉黑与事件落库语义不变，但每段写锁
        # 持有有上界，其他连接的写入可以插进分段间隙。
        from .config import merge, validate
        if single_goal is not None and len(single_goal) != 2:
            raise ValueError("Invalid single goal")
        with self.connect() as db:
            corrupt_sync = False
            run = None
            rescanned = False
            while True:
                now = time.time()
                p = db.execute("SELECT paused FROM projects WHERE id=?", (project,)).fetchone()
                active = db.execute("SELECT t.source FROM runs r JOIN tasks t ON t.id=r.task "
                                    "WHERE r.project=? AND r.ended IS NULL", (project,)).fetchall()
                archived = db.execute("SELECT 1 FROM settings WHERE key=?", ("project-archived:" + project,)).fetchone()
                # At most one Issue synchronization may overlap one ordinary task;
                # two code/delivery/inspection workers remain mutually exclusive.
                source_filter = self.compatible_source_clause([row["source"] for row in active])
                if not p or bool(p["paused"]) != (single_goal is not None) or archived or source_filter is None:
                    break
                task = None
                effective = None
                recent = db.execute("SELECT t.source FROM runs r JOIN tasks t ON t.id=r.task "
                                    "WHERE r.project=? ORDER BY r.started DESC,r.id DESC LIMIT 3", (project,)).fetchall()
                fair = (len(recent) == 3 and
                        all(row["source"] == "system_delivery" for row in recent))
                # 候选分页扫描：一次取一页（CLAIM_PAGE 条），pending publish 在内存里
                # 跳过，整页无果时按 (queue_order, id) 的 keyset 续页。旧实现为每条被
                # 跳过的候选重拼一次变长 NOT IN 并重跑整条扫描，成本随 pending 数平方
                # 增长（800 条 pending 约 1 秒）。
                keys = self.claim_keys(fair)
                order = ", ".join(keys)
                base = "SELECT * FROM tasks WHERE project=? AND " + self.ready_clause() + source_filter
                single_filter = " AND id=? AND updated=? AND source NOT LIKE 'system_%'" if single_goal else ""
                base += single_filter
                after = None
                rescan = False
                # pending 集合在首次遇到 publish 候选时解析一次，整段扫描复用；
                # 写锁内的最终复核仍重新读取，过期快照不会放行发布。
                sync = _LOAD_PROGRESS
                while task is None:
                    sql = base
                    args = [project, now, *(single_goal or ())]
                    if after is not None:
                        sql += " AND (" + order + ") > (" + ",".join("?" for _ in keys) + ")"
                        args += [now, *after]
                    sql += " ORDER BY " + order + " LIMIT ?"
                    args += [now, CLAIM_PAGE]
                    rows = db.execute(sql, args).fetchall()
                    if not rows:
                        break
                    for candidate in rows:
                        if candidate["source"] == "system_publish":
                            source = db.execute("SELECT task FROM runs WHERE id=?", (candidate["body"],)).fetchone()
                            if source:
                                if sync is _LOAD_PROGRESS:
                                    sync = issue_sync_progress(db, project)
                                pending = issue_snapshot_pending(db, project, source["task"], sync)
                                if pending == "corrupt":
                                    corrupt_sync = True
                                if pending:
                                    continue
                        # evidence 预解析不依赖 sources 开关：两条路径对损坏行同款隔离，
                        # 否则裸解析异常会让项目所有任务永远领不到。
                        try:
                            evidence = json.loads(candidate["evidence"] or "[]")
                            if not isinstance(evidence, list):
                                raise ValueError("Task evidence must be an array")
                        except (ValueError, TypeError) as exc:
                            reason = str(exc)[:300] or "Invalid task evidence"
                            if not self._block_candidate(
                                    db, project, candidate["id"],
                                    "Task was blocked because its evidence is invalid: ", reason,
                                    candidate["evidence"], candidate["overrides"]):
                                rescan = True
                            continue
                        source_key = {"system_light": "inspection", "system_issues": "issues"}.get(candidate["source"])
                        if (source_key and not config.get("sources", {}).get(source_key, True) and
                                any(isinstance(item, dict) and item.get("scan_trigger") == "automatic"
                                    for item in evidence)):
                            # 快照与写锁之间 evidence 可能已被改写（request 会把排队任务的
                            # 自动触发升级为 manual，见 runtime.request）：条件写要求作废
                            # 依据在写锁下仍是扫描时那一份，未命中就交还重扫凭新快照重判。
                            db.execute("BEGIN IMMEDIATE")
                            changed = db.execute("UPDATE tasks SET state='obsolete',updated=? WHERE id=? "
                                                 "AND state='queued' AND evidence IS ?",
                                                 (time.time(), candidate["id"], candidate["evidence"]))
                            db.commit()
                            if not changed.rowcount:
                                rescan = True
                            continue
                        try:
                            overrides = json.loads(candidate["overrides"])
                            if not isinstance(overrides, dict):
                                raise ValueError("Task configuration overrides must be an object")
                            effective = validate(merge(config, overrides))
                        except ZoneInfoNotFoundError:
                            reason = "Unknown schedule timezone"
                        except (ValueError, TypeError, AttributeError) as exc:
                            reason = str(exc)[:300] or "Invalid task configuration overrides"
                        else:
                            task = candidate
                            break
                        if not self._block_candidate(
                                db, project, candidate["id"],
                                "Task was blocked because its configuration overrides are invalid: ",
                                reason, candidate["evidence"], candidate["overrides"]):
                            rescan = True
                    if task is not None or len(rows) < CLAIM_PAGE:
                        break
                    after = self.claim_key(rows[-1], now, fair)
                if task is None:
                    # 条件写未命中说明候选在扫描后被改写：凭新快照重扫一次，
                    # 与旧实现在同处 continue 重查的行为一致。
                    if rescan and not rescanned:
                        rescanned = True
                        continue
                    break
                # 扫描与认领之间写锁已让出：paused/archived/active sources/依赖
                # 可能已变化，必须在短事务内复核再条件 UPDATE；更新未命中说明
                # 已被并发认领或不再 ready，回滚后用全新快照重扫而不是误报空。
                db.execute("BEGIN IMMEDIATE")
                now = time.time()
                p = db.execute("SELECT paused FROM projects WHERE id=?", (project,)).fetchone()
                archived = db.execute("SELECT 1 FROM settings WHERE key=?", ("project-archived:" + project,)).fetchone()
                active = db.execute("SELECT t.source FROM runs r JOIN tasks t ON t.id=r.task "
                                    "WHERE r.project=? AND r.ended IS NULL", (project,)).fetchall()
                if (not p or bool(p["paused"]) != (single_goal is not None) or archived or
                        not self.compatible_source([row["source"] for row in active], task["source"])):
                    db.rollback()
                    continue
                if task["source"] == "system_publish":
                    source = db.execute("SELECT task FROM runs WHERE id=?", (task["body"],)).fetchone()
                    if source:
                        pending = issue_snapshot_pending(db, project, source["task"])
                        if pending == "corrupt":
                            corrupt_sync = True
                        if pending:
                            db.rollback()
                            continue
                claimed = db.execute("UPDATE tasks SET state='planning',attempts=attempts+1,updated=? "
                                     "WHERE id=? AND project=? AND " + self.ready_clause() + single_filter,
                                     (now, task["id"], project, now, *(single_goal or ())))
                if not claimed.rowcount:
                    db.rollback()
                    continue
                run = uid()
                # Read the queue metadata under the claim write lock. A pending
                # system trigger can have been promoted to manual during the scan.
                claimed_task = db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                origin = self._run_origin(db, claimed_task, now)
                db.execute("INSERT INTO runs(id,task,project,state,config,started,origin) VALUES (?,?,?,?,?,?,?)",
                           (run, task["id"], project, "planning", encode(effective), now, origin))
                cursor = db.execute("INSERT INTO phase_times(run,phase,started) VALUES (?,?,?)", (run, "planning", now))
                self._clock_samples[("phase_times", cursor.lastrowid)] = time.monotonic()
                db.commit()
                break
        # 损坏事件用独立连接在 claim 事务之外落库：阻塞语义不变，事件不再依赖
        # 借入事务的命运（与 _deliver 回滚后仍能留下诊断同一条路径）。
        if corrupt_sync:
            try:
                record_issue_sync_corrupt(self, project)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Failed to record corrupt issue sync progress for %s", project)
        if run is None:
            return None
        return self.one("SELECT * FROM runs WHERE id=?", (run,))

    @staticmethod
    def _run_origin(db, task, now):
        prior = db.execute("SELECT started,state,result FROM runs WHERE task=? "
                           "ORDER BY started DESC,rowid DESC LIMIT 1", (task["id"],)).fetchone()
        manual = db.execute("SELECT 1 FROM events WHERE project=? AND kind='manual_retry' AND created>=? AND created<=? "
                            "AND json_valid(data) AND json_extract(data,'$.task')=? LIMIT 1",
                            (task["project"], prior["started"] if prior else task["created"], now, task["id"])).fetchone()
        if manual:
            return "manual_retry"
        if task["source"].startswith("system_"):
            from .discovery import evidence_anchors
            for row in evidence_anchors(task["evidence"]):
                trigger = row.get("scan_trigger")
                if trigger in ("manual", "automatic"):
                    return "manual_scan" if trigger == "manual" else "scheduled_scan"
        if prior:
            failure = decode_evidence(prior["result"]).get("failure") or {}
            if task["available"] and task["available"] == failure.get("retry_at"):
                if failure.get("retry_kind") == "provider_cooldown":
                    return "provider_cooldown"
                return {"provider": "provider_retry", "budget": "budget_retry"}.get(failure.get("code"), "automatic_retry")
            if prior["state"] == "failed" and task["available"]:
                return "automatic_retry"
        return task["source"]

    def _block_candidate(self, db, project, task, message, reason, evidence, overrides):
        """一条坏任务一个短写事务：条件 UPDATE 命中才补事件，保证不整段持锁。

        evidence/overrides 回传扫描快照的原始值：拉黑依据来自快照，条件写要求
        决策字段在写锁下仍与扫描时一致；并发改写（如 request 升级 evidence）会
        让 UPDATE 未命中，外层重扫后按新值重新判定，不会误拉黑改写后的任务。
        返回条件写是否命中，供调用方决定是否重扫。"""
        now = time.time()
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("UPDATE tasks SET state='blocked',updated=? WHERE id=? AND state='queued' "
                             "AND evidence IS ? AND overrides IS ?",
                             (now, task, evidence, overrides))
        applied = bool(changed.rowcount)
        if applied:
            db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
                       (project, None, "task_configuration_error", message + reason,
                        encode({"task": task, "reason": reason}), now))
        db.commit()
        return applied

    def transition(self, run, state, result=None, terminal=False, task_fields=None,
                   clear_failure_on_stop=False, failure_monitor=None, admission_backoff=None):
        """Persist a transition, resolving stop requests atomically; return whether a write occurred."""
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
            if not row or row["ended"] is not None:
                return False
            task = db.execute("SELECT state,updated,attempts FROM tasks WHERE id=?", (row["task"],)).fetchone()
            if (admission_backoff is not None and task and task["state"] == "planning"
                    and task["updated"] == row["started"]):
                task_fields = {"state": "queued", "available": admission_backoff,
                               "attempts": max(0, (task["attempts"] or 0) - 1)}
            revision_key = "revision-pending:" + run
            revision_pending = db.execute("SELECT 1 FROM settings WHERE key=?", (revision_key,)).fetchone()
            issue_revision_key = "issue-revision-pending:" + run
            issue_revision_pending = db.execute("SELECT 1 FROM settings WHERE key=?", (issue_revision_key,)).fetchone()
            # 已发出的远端操作保留事实；其余状态和自动重试必须服从同事务读取的停止请求。
            stop_requested = False
            if state not in ["merged", "pr_open"]:
                if task and task["state"] == "cancelled":
                    stop_requested = True
                    state, terminal, task_fields = "cancelled", True, None
                    result = {**(result or {}), "reason": "Task cancellation requested"}
                elif db.execute("SELECT 1 FROM settings WHERE key=?", ("run-stop:" + run,)).fetchone():
                    stop_requested = True
                    state, terminal, task_fields = "interrupted", True, None
                    result = {**(result or {}), "reason": "Project pause requested; retry creates a fresh run"}
                elif revision_pending or issue_revision_pending:
                    state, terminal = "superseded", True
                    task_fields = {"state": "blocked" if issue_revision_pending else "queued", "available": 0, "attempts": 0,
                                   "infra_retries": 0, "budget_waits": 0, "cooldown_waits": 0}
                    reason = ("Issue changed; synchronize before fresh planning" if issue_revision_pending else
                              "Requirements changed; fresh run scheduled")
                    result = {**(result or {}), "reason": reason}
            if terminal:
                hold = settlement.protect_terminal(db, row, (result or {}).get("failure"), now)
                if hold:
                    problem = settlement.blocked_failure(hold)
                    result = {**(result or {}), "failure": problem, "reason": problem["detail"]}
                    state, task_fields, stop_requested = "blocked", None, False
            if terminal and revision_pending:
                db.execute("DELETE FROM settings WHERE key=?", (revision_key,))
            if terminal and issue_revision_pending:
                db.execute("DELETE FROM settings WHERE key=?", (issue_revision_key,))
            # result 列允许 NULL（schema 未加 NOT NULL）；历史写入的 'null'/'[]' 等
            # 非对象 JSON 也不是 dict。两种都必须降级为空 dict，否则 transition
            # 抛 TypeError、recover() 在第一行坏数据上中止，剩余待恢复的运行
            # 永远卡在 planning/executing 并跳过 calls/candidates 中断扫描。
            try:
                previous = json.loads(row["result"] or "{}")
            except (TypeError, ValueError):
                previous = None
            if not isinstance(previous, dict):
                previous = {}
            if clear_failure_on_stop and stop_requested:
                previous.pop("failure", None)
                result = {**(result or {})}
                result.pop("failure", None)
            phase = (result or {}).get("stage", state)
            active_phase = db.execute("SELECT phase FROM phase_times WHERE run=? AND ended IS NULL ORDER BY id DESC LIMIT 1", (run,)).fetchone()
            if not active_phase or active_phase["phase"] != phase or terminal:
                self._end_spans(db, "phase_times", run, now)
                if terminal:
                    self._end_spans(db, "remote_waits", run, now)
                if not terminal:
                    cursor = db.execute("INSERT INTO phase_times(run,phase,started) VALUES (?,?,?)", (run, phase, now))
                    self._clock_samples[("phase_times", cursor.lastrowid)] = time.monotonic()
            result = {**{key: previous[key] for key in ["value", "scope", "plan_reason", "plan_decision", "failure", "stage"] if key in previous}, **(result or {})}
            if terminal and state == "awaiting_approval":
                # This immutable evidence is also part of the approval version.
                result["pipeline_passed"] = True
            db.execute("UPDATE runs SET state=?,result=?,ended=? WHERE id=?",
                       (state, encode(result or {}), now if terminal else None, run))
            if terminal and state == "awaiting_approval":
                # Passing fixed checks is an observation, never a routing vote or human adoption.
                from .adaptive_routing import settle_difficulty
                settle_difficulty(db, row["project"], run, "verified")
            if terminal and state in ("failed", "rejected", "merged", "reverted", "pr_closed"):
                from .adaptive_routing import observe_terminal
                label = {"failed": "verification_failed", "pr_closed": "rejected"}.get(state, state)
                if state != "failed" or result.get("decision") == "fail" or failure_monitor is not None:
                    observe_terminal(self, row["project"], run, label, db=db)
            if terminal and state == "failed" and failure_monitor is not None:
                db.execute("INSERT INTO failure_monitor_outbox(run,project,attributable,created) VALUES (?,?,?,?)",
                           (run, row["project"], int(failure_monitor), now))
            # task_fields 必须与状态变更同事务写入（如 waiting_budget 的退避时间），
            # 否则调度器可能在两条语句之间按旧值把任务立即重排。
            extra = ""
            values = []
            if task_fields and task and task["state"] != "cancelled":
                allowed_fields = {"state", "available", "infra_retries", "attempts", "budget_waits", "cooldown_waits"}
                safe_fields = {k: v for k, v in task_fields.items() if k in allowed_fields}
                if safe_fields:
                    extra = "," + ",".join(field + "=?" for field in safe_fields)
                    values = [safe_fields[field] for field in safe_fields]
            db.execute("UPDATE tasks SET state=?,updated=?" + extra + " WHERE id=?",
                       (state, now, *values, row["task"]))
            if terminal and db.execute("SELECT 1 FROM graph_checkpoints WHERE run=? AND branch='main' LIMIT 1",
                                       (run,)).fetchone():
                from .graph_engine import ExecutionGraph
                ExecutionGraph(self, run, row["project"]).terminal(db, state, result, task_fields)
            if state == "deferred":
                db.execute("INSERT OR REPLACE INTO task_decisions VALUES (?,?,?)", (row["task"], encode(result), now))
            if terminal and state in ("awaiting_approval", "pr_open", "merged", "completed"):
                db.execute("INSERT OR IGNORE INTO task_completions SELECT id,project,? FROM tasks "
                           "WHERE id=? AND source NOT LIKE 'system_%'", (now, row["task"]))
            db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
                       (row["project"], run, state, (result or {}).get("reason", state), encode(result or {}), now))
        return True

    def recover(self):
        rows = self.query("SELECT id FROM runs WHERE ended IS NULL")
        for row in rows:
            self.transition(row["id"], "interrupted", {"reason": "Runtime restarted; artifacts retained. Retry creates a fresh isolated run."}, True)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE calls SET state='interrupted' WHERE state='reserved'")
            settlement.recover_holds(db)
        # 提案预留实际写入 status='reserved'；'proposing' 只为兼容历史数据库保留。
        # 启动恢复必须一并中断，否则重启后残留预留会阻塞该项目一小时。
        self.execute("UPDATE candidates SET status='interrupted' "
                     "WHERE status IN ('reserved','proposing','evaluating')")
        return len(rows)

    def catalog_entry(self, project, provider_id, signature, legacy_signature):
        """First persisted catalog entry for an identity; returns (value, from_legacy_key)."""
        for key, legacy in catalog_keys(project, provider_id, signature, legacy_signature):
            value = self.setting(key)
            if isinstance(value, dict):
                return value, legacy
        return None, False

    def reserve_call(self, project, run, role, route, config):
        now = time.time()
        from .engine_adapters import engine_for
        from .config import BUILTIN_PROVIDERS
        provider_id = route.get("provider", "openai")
        provider = next((p for p in (config.get("providers") or []) if p["id"] == provider_id), None)
        provider = provider or next((p for p in BUILTIN_PROVIDERS if p["id"] == provider_id), {"id": provider_id})
        # 与模型中心目录使用同一身份（含该供应商自己的凭据代次）；冻结运行仍按
        # 其封存配置里的供应商解析，不套用当前配置的代次。
        signature = provider_identity(provider, credential_generation(self.root, provider))
        directory, _ = self.catalog_entry(project, provider_id, signature, provider_identity(provider))
        models = directory.get("models") if isinstance(directory, dict) else None
        entry = next((item for item in (models if isinstance(models, list) else [])
                      if isinstance(item, dict) and item.get("id") == route.get("model")), {})
        price = entry.get("unit_price")
        if isinstance(price, (int, float)) and not isinstance(price, bool):
            price = float(price)
            if not math.isfinite(price) or not 0 <= price <= 1000000:
                price = None
        else:
            price = None
        from .usage import unit_prices
        prices = unit_prices(entry.get("prices"))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Parallel roles may already be in flight in this run. A failed request,
            # a prior run or a second attempt at the same role must never be resent.
            hold = db.execute("SELECT s.call_id FROM call_settlements s JOIN calls c ON c.id=s.call_id "
                              "WHERE s.task=(SELECT task FROM runs WHERE id=? AND project=?) AND " +
                              settlement.HOLD + " AND (s.run<>? OR s.role=? OR c.state<>'reserved') LIMIT 1",
                              (run, project, run, role)).fetchone()
            if hold:
                raise settlement.SettlementError("settlement_unknown", "Reconcile the model request before retrying.")
            ceiling = _CALL_CEILING.get()
            if ceiling and ceiling[0] == run:
                used = db.execute("SELECT calls FROM runs WHERE id=?", (run,)).fetchone()
                if not used or used[0] >= ceiling[1]:
                    raise CallLimitExceeded("Host search call budget exhausted")
            call = uid()
            db.execute("INSERT INTO calls(id,project,run,role,model,effort,state,created,provider,unit_price,unit,"
                       "input_price,output_price,cache_read_price,cache_write_price,price_basis) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (call, project, run, role, route.get("model"), route.get("effort"), "reserved", now, provider_id, price,
                        engine_for(provider.get("protocol", "codex")).unit,
                        prices.get("input"), prices.get("output"), prices.get("cache_read"),
                        prices.get("cache_write"), None))
            from .adaptive_routing import bind_call
            bind_call(db, project, run, role, route, call)
            db.execute("UPDATE runs SET calls=calls+1 WHERE id=?", (run,))
        return call

    def record_usage(self, call, run, details, seconds):
        raw = details if isinstance(details, dict) else {}
        counts = {}
        rejected = []
        for field in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
            counts[field], invalid = _token_count(raw.get(field, 0))
            if invalid:
                rejected.append(field)
        if "tokens" in raw and raw["tokens"] is not None:
            tokens, invalid = _token_count(raw["tokens"])
            if invalid:
                rejected.append("tokens")
        else:
            tokens = sum(counts.values())
        # 任一计数超出可记账范围时，这笔记账的用量不再可信，费用估算同样按未知处理。
        known = not rejected and bool(raw.get("usage_known"))
        values = {
            "tokens": tokens,
            **counts,
            "usage_known": int(known),
            "usage_components_known": int(known and raw.get("usage_components_known", True)),
        }
        fields = list(values)
        from .usage import PRICE_FIELDS, estimate, unit_prices
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT tokens,run,project,unit_price,input_price,output_price,"
                                  "cache_read_price,cache_write_price FROM calls WHERE id=?", (call,)).fetchone()
            if previous is None or previous["run"] != run:
                raise ValueError("Usage call does not belong to run")
            prices = unit_prices({field: previous[field + "_price"] for field in PRICE_FIELDS})
            _, basis = estimate(values, prices, previous["unit_price"])
            db.execute("UPDATE calls SET state='completed'," + ",".join(field + "=?" for field in fields) +
                       ",seconds=?,price_basis=? WHERE id=?",
                       (*[values[field] for field in fields], seconds, basis, call))
            prev_tokens = previous["tokens"] or 0
            db.execute("UPDATE runs SET tokens=max(0,tokens+?) WHERE id=?",
                       (values["tokens"] - prev_tokens, run))
            for field in rejected:
                # 与记账同一事务落库：事件与 completed 状态要么都生效，要么都不生效。
                db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
                           (previous["project"], run, "usage_rejected",
                            "Provider usage count exceeds the recording limit; recorded as unknown",
                            encode({"call": call, "run": run, "field": field,
                                    "reported": repr(raw.get(field))[:64]}), time.time()))
