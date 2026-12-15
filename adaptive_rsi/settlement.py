"""Write-ahead receipts for model requests. Only explicit reconciliation releases a hold."""
import contextlib
import re
import time


RISK = "request_outcome='unknown' AND retry_may_duplicate=1"
HOLD = RISK + " AND resolution IN ('pending','confirmed_executed')"
NO_HOLD = "NOT EXISTS (SELECT 1 FROM call_settlements WHERE task=tasks.id AND " + HOLD + ")"


class SettlementError(ValueError):
    def __init__(self, code, message, status=409):
        self.code, self.status = code, status
        super().__init__(message)


def held(db, task):
    return db.execute("SELECT * FROM call_settlements WHERE task=? AND " + HOLD +
                      " ORDER BY resolution='pending' DESC,created,call_id LIMIT 1", (task,)).fetchone()


def require_clear(db, task):
    row = held(db, task)
    if row:
        if row["resolution"] == "confirmed_executed":
            raise SettlementError("settlement_executed", "Execution confirmed. Take over this task manually.")
        raise SettlementError("settlement_unknown", "Reconcile the pending model request before retrying.")


def blocked_failure(row):
    pending = row["resolution"] == "pending"
    return {"code": "settlement_unknown" if pending else "settlement_executed",
            "action": "resolve_settlement" if pending else "manual_takeover",
            "detail": ("Model request may have been billed. Reconcile it before retrying." if pending else
                       "Execution confirmed. Take over this task manually."),
            "settlement_unknown": pending, "call_id": row["call_id"],
            "request_outcome": "unknown", "retry_may_duplicate": True,
            **({"provider_request_id": row["provider_request_id"]} if row["provider_request_id"] else {})}


def request_id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else None


def uncertain(exc):
    return bool(getattr(exc, "settlement_unknown", False) or
                (getattr(exc, "request_outcome", None) == "unknown" and getattr(exc, "retry_may_duplicate", False)))


class CallSettlement:
    """One reservation, at most one send. A crash after start() leaves a pending intent."""
    def __init__(self, store, call):
        self.store, self.call = store, call
        self.outcome = "not_sent"
        self.started = False
        self.provider_id = None

    @contextlib.contextmanager
    def _transaction(self):
        # Always acquire an independent writer, even inside a read snapshot.
        # Standalone transports can also supply a direct SQL executor.
        connection = self.store.connect() if hasattr(self.store, "connect") else contextlib.nullcontext(self.store)
        with connection as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")

    def start(self):
        # A missing reservation or duplicate intent must abort before dispatch.
        with self._transaction() as db:
            db.execute(
                "INSERT INTO call_settlements(call_id,project,task,run,role,request_outcome,retry_may_duplicate,created) "
                "SELECT c.id,c.project,r.task,c.run,c.role,'unknown',1,? FROM (SELECT ? AS id) intent "
                "LEFT JOIN calls c ON c.id=intent.id LEFT JOIN runs r ON r.id=c.run AND r.project=c.project",
                (time.time(), self.call))
            db.execute("UPDATE calls SET remote_attempt=1 WHERE id=?", (self.call,))
        self.started = True
        self.outcome = "unknown"

    def finish(self, outcome="confirmed", provider_id=None):
        now = time.time()
        self.provider_id = request_id(provider_id)
        pending = outcome == "unknown"
        resolution = ("pending" if pending else "confirmed_executed" if outcome == "confirmed"
                      else "confirmed_not_executed")
        with self._transaction() as db:
            if self.started:
                db.execute(
                    "UPDATE call_settlements SET request_outcome=?,retry_may_duplicate=?,provider_request_id=?,"
                    "resolution=?,resolved_by=?,resolved_at=? WHERE call_id=? AND resolution='pending'",
                    (outcome, int(pending), self.provider_id, resolution, None if pending else "transport",
                     None if pending else now, self.call))
                if outcome == "not_sent":
                    db.execute("UPDATE calls SET remote_attempt=0 WHERE id=?", (self.call,))
            else:
                db.execute(
                    "INSERT OR IGNORE INTO call_settlements(call_id,project,task,run,role,request_outcome,"
                    "retry_may_duplicate,resolution,resolved_by,created,resolved_at) "
                    "SELECT c.id,c.project,r.task,c.run,c.role,'not_sent',0,'confirmed_not_executed','transport',?,? "
                    "FROM calls c LEFT JOIN runs r ON r.id=c.run AND r.project=c.project WHERE c.id=?",
                    (now, now, self.call))
        self.outcome = outcome

    def failed(self, exc, seconds):
        # A local parse/tool failure after a complete response cannot change that receipt.
        if self.outcome != "confirmed":
            outcome = self.outcome
            if outcome == "unknown":
                reported = getattr(exc, "request_outcome", None)
                if reported in ("not_sent", "rejected", "confirmed"):
                    outcome = reported
            self.finish(outcome, getattr(exc, "provider_request_id", None))
        exc.call_id = self.call
        exc.request_outcome = self.outcome
        exc.settlement_unknown = exc.retry_may_duplicate = self.outcome == "unknown"
        exc.possibly_billed = self.outcome in ("unknown", "confirmed")
        if self.provider_id:
            exc.provider_request_id = self.provider_id
        self.store.execute("UPDATE calls SET state='failed',seconds=? WHERE id=?", (seconds, self.call))


def protect_terminal(db, run, problem, now):
    """Catch cancellation, secondary failures and adapters reporting uncertainty without a receipt."""
    task = run["task"]
    row = held(db, task)
    if row or not isinstance(problem, dict) or problem.get("code") != "settlement_unknown":
        return row
    # A third-party adapter may have reported a lost request without reserving a call.
    # Record only explicit live evidence, never legacy missing usage or remote_attempt.
    from .store import uid
    call = request_id(problem.get("call_id")) or uid()
    existing = db.execute("SELECT project,run,role FROM calls WHERE id=?", (call,)).fetchone()
    if existing and (existing["project"] != run["project"] or existing["run"] != run["id"] or
                     db.execute("SELECT 1 FROM call_settlements WHERE call_id=?", (call,)).fetchone()):
        call, existing = uid(), None
    role = existing["role"] if existing else "unknown"
    if not existing:
        db.execute("INSERT INTO calls(id,project,run,role,state,created,remote_attempt,provider) "
                   "VALUES (?,?,?,?,'failed',?,1,'unknown')", (call, run["project"], run["id"], role, now))
        db.execute("UPDATE runs SET calls=calls+1 WHERE id=?", (run["id"],))
    db.execute("INSERT INTO call_settlements(call_id,project,task,run,role,request_outcome,"
               "retry_may_duplicate,provider_request_id,created) VALUES (?,?,?,?,?,'unknown',1,?,?)",
               (call, run["project"], task, run["id"], role, request_id(problem.get("provider_request_id")), now))
    return held(db, task)


def recover_holds(db):
    """Intents already have the crash-safe outcome. Also repair a stale queued task or ended run."""
    from .store import decode_object, encode
    now = time.time()
    db.execute("UPDATE calls SET remote_attempt=1 WHERE remote_attempt<>1 AND id IN "
               "(SELECT call_id FROM call_settlements WHERE " + RISK + " AND resolution='pending')")
    for row in db.execute("SELECT DISTINCT task FROM call_settlements WHERE " + HOLD + " AND task IS NOT NULL").fetchall():
        hold = held(db, row["task"])
        db.execute("UPDATE tasks SET state='blocked',updated=? WHERE id=? AND state NOT IN ('blocked','cancelled')",
                   (now, row["task"]))
        if hold["resolution"] != "pending":
            continue
        run = db.execute("SELECT result FROM runs WHERE id=? AND task=?", (hold["run"], row["task"])).fetchone()
        if run:
            result = decode_object(run["result"])
            if not isinstance(result.get("failure"), dict) or result["failure"].get("code") != "settlement_unknown":
                failure = blocked_failure(hold)
                result.update(failure=failure, reason=failure["detail"])
                db.execute("UPDATE runs SET state='blocked',result=? WHERE id=?", (encode(result), hold["run"]))


def resolve(runtime, db, body):
    """Caller holds dispatch_lock and BEGIN IMMEDIATE. A replay never issues another grant."""
    import json
    import uuid
    from .config import fingerprint
    from .store import encode

    fields = {"task", "call_id", "expected_run_id", "resolution", "reason", "request_id"}
    if (set(body) - {"run_once"} != fields or type(body.get("run_once", False)) is not bool
            or any(not isinstance(body[key], str) or not body[key].strip() for key in fields)
            or len(body["reason"]) > 2000
            or body["resolution"] not in ("confirmed_executed", "confirmed_not_executed", "retry_authorized")):
        raise SettlementError("invalid_request", "Invalid settlement request or missing reason.", 400)
    try:
        request = str(uuid.UUID(body["request_id"]))
    except ValueError:
        raise SettlementError("invalid_request", "A UUID request_id is required.", 400) from None
    once = body.get("run_once", False)
    signature = fingerprint({**body, "run_once": once, "request_id": request})
    prior = db.execute("SELECT signature,receipt FROM settlement_receipts WHERE request_id=?", (request,)).fetchone()
    if prior:
        if prior["signature"] != signature:
            raise SettlementError("settlement_conflict", "Request ID already used with different content.")
        return json.loads(prior["receipt"]), None

    task, run, call = body["task"], body["expected_run_id"], body["call_id"]
    row = db.execute("SELECT t.*,p.paused FROM tasks t JOIN projects p ON p.id=t.project WHERE t.id=?",
                     (task,)).fetchone()
    if (not row or row["state"] not in ("blocked", "queued", "interrupted", "failed", "cancelled")
            or db.execute("SELECT 1 FROM runs WHERE task=? AND ended IS NULL", (task,)).fetchone()
            or db.execute("SELECT 1 FROM settings WHERE key=?", ("project-archived:" + row["project"],)).fetchone()
            or once and (not row["paused"] or row["source"].startswith("system_"))):
        raise SettlementError("settlement_conflict", "Task or project state changed. Refresh the task.")
    now = time.time()
    resolution = body["resolution"]
    changed = db.execute(
        "UPDATE call_settlements SET resolution=?,resolved_by='human:console',resolution_reason=?,resolved_at=? "
        "WHERE call_id=? AND task=? AND run=? AND project=? AND " + RISK + " AND resolution='pending' "
        "AND run=(SELECT id FROM runs WHERE task=? AND project=? ORDER BY started DESC,rowid DESC LIMIT 1) "
        "AND EXISTS (SELECT 1 FROM calls c WHERE c.id=call_id AND c.project=call_settlements.project "
        "AND c.run=call_settlements.run AND c.role=call_settlements.role)",
        (resolution, body["reason"].strip(), now, call, task, run, row["project"], task, row["project"]))
    if not changed.rowcount:
        raise SettlementError("settlement_conflict", "Request or run changed. Refresh the task.")
    pending = db.execute("SELECT count(*) FROM call_settlements WHERE task=? AND " + RISK +
                         " AND resolution='pending'", (task,)).fetchone()[0]
    remaining = held(db, task)
    queued = not remaining and row["state"] != "cancelled"
    grant = None
    if queued:
        version = runtime._queue_retry(db, row)
        if once:
            grant = (row["project"], task, version)
    elif row["state"] != "cancelled":
        db.execute("UPDATE tasks SET state='blocked',updated=? WHERE id=?", (now, task))
    receipt = {"saved": True, "task": task, "call_id": call, "run": run, "resolution": resolution,
               "pending": pending, "queued": queued, "run_once": bool(grant), "request_id": request,
               "manual_takeover": bool(remaining and remaining["resolution"] == "confirmed_executed")}
    db.execute("INSERT INTO settlement_receipts VALUES (?,?,?)", (request, signature, encode(receipt)))
    db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
               (row["project"], run, "settlement_resolved", "Model request reconciled", encode(receipt), now))
    return receipt, grant


# Inline the same indexed predicate into list projections without a query per task.
CODE_SQL = ("CASE WHEN tasks.state NOT IN ('planning','executing','evaluating') THEN "
            "(SELECT CASE resolution WHEN 'pending' THEN 'settlement_unknown' ELSE 'settlement_executed' END "
            "FROM call_settlements WHERE task=tasks.id AND " + HOLD +
            " ORDER BY resolution='pending' DESC LIMIT 1) END AS settlement_code")


def summary(store, task):
    """One actionable request at a time. Never offer reconciliation for a live worker."""
    return store.one(
        "SELECT s.call_id,s.run,s.role,s.created,s.provider_request_id,c.provider,c.model,"
        "CASE s.resolution WHEN 'pending' THEN 'settlement_unknown' ELSE 'settlement_executed' END AS code,"
        "sum(s.resolution='pending') OVER () AS pending,"
        "max(s.resolution='confirmed_executed') OVER () AS manual_takeover "
        "FROM call_settlements s JOIN calls c ON c.id=s.call_id WHERE s.task=? AND " + HOLD +
        " AND NOT EXISTS (SELECT 1 FROM runs WHERE task=s.task AND ended IS NULL) "
        "ORDER BY s.resolution='pending' DESC,s.created,s.call_id LIMIT 1", (task,))
