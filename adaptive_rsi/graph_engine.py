"""Durable directed execution. The journal never grants publication rights.

The production pipeline observes existing decisions. A replay copies references,
not workspaces, mutable stage rows, or delivery authorizations. A scheduler calls
step once per available slot and yields immediately on an Interrupt.
"""
from dataclasses import dataclass
import json
import math
import time
import uuid

from .config import fingerprint


@dataclass(frozen=True)
class NodeSpec:
    id: str
    deps: tuple = ()
    effect: str = "read"
    guard: str = ""
    retry_budget: int = 0


@dataclass(frozen=True)
class Checkpoint:
    seq: int
    run: str
    branch: str
    node: str
    attempt: int
    parent_ids: tuple
    input_digest: str
    output_ref: str
    status: str
    version: int
    created: float

    @classmethod
    def load(cls, row):
        data = dict(row)
        data["parent_ids"] = tuple(json.loads(data.pop("parent_ids_json")))
        return cls(**data)


@dataclass(frozen=True)
class Interrupt:
    id: str
    run: str
    project: str
    branch: str
    node: str
    reason: str
    options: tuple
    digest: str
    revision: int
    expires: float

    @classmethod
    def load(cls, row):
        return cls(*(row[k] for k in ("id", "run", "project", "branch", "node", "reason")),
                   tuple(json.loads(row["options_json"])), row["digest"], row["revision"], row["expires"])


STANDARD = (
    NodeSpec("ready"),
    NodeSpec("freeze_baseline", ("ready",)),
    NodeSpec("plan", ("freeze_baseline",)),
    NodeSpec("scope_gate", ("plan",)),
    NodeSpec("acceptance_baseline", ("scope_gate",)),
    NodeSpec("implement", ("scope_gate",), "write", retry_budget=1),
    NodeSpec("verify", ("acceptance_baseline", "implement")),
    NodeSpec("review", ("verify",)),
    NodeSpec("risk_review", ("review",)),
    NodeSpec("delivery_auth", ("risk_review",), guard="delivery"),
    NodeSpec("delivery_receipt", ("delivery_auth",), "remote"),
)
DELIVERY = {"delivery_auth", "delivery_receipt"}
SUCCESS = {"completed", "pass", "ready", "reused", "not_required"}
CHANGE_ROOTS = {"baseline": "freeze_baseline", "requirements": "plan", "scope": "scope_gate",
                "patch": "implement", "acceptance": "acceptance_baseline", "checks": "verify",
                "review_prompt": "review", "risk_prompt": "risk_review"}


def _binding(db, run):
    row = db.execute("""SELECT r.project,r.state,r.base,r.result,r.config,t.id,t.title,t.body,t.evidence,
                               t.acceptance,t.state,t.overrides,p.config,
                               (SELECT value FROM settings WHERE key='delivery-generation:'||r.id),
                               (SELECT value FROM settings WHERE key='run-baseline:'||r.id)
                        FROM runs r LEFT JOIN tasks t ON t.id=r.task
                        LEFT JOIN projects p ON p.id=r.project WHERE r.id=?""", (run,)).fetchone()
    return fingerprint(list(row) if row else None)


def _takeover(db, run):
    row = db.execute("SELECT result FROM runs WHERE id=?", (run,)).fetchone()
    if row:
        try:
            result = json.loads(row[0] or "{}")
            if not isinstance(result, dict) or result.get("human_takeover"):
                return True
        except (ValueError, TypeError):
            return True
    return db.execute("SELECT 1 FROM graph_interrupts WHERE run=? AND status='takeover'", (run,)).fetchone() is not None


class ExecutionGraph:
    def __init__(self, store, run, project="", *, branch="main", experiment=False, retry_budget=1):
        if type(retry_budget) is not int or retry_budget < 0 or not branch:
            raise ValueError("Invalid graph settings")
        self.store, self.run, self.project = store, run, project
        self.branch = "experiment/" + branch if experiment and not branch.startswith("experiment/") else branch
        self.experiment = self.branch.startswith("experiment/")
        self.nodes = {n.id: n for n in STANDARD}
        self.nodes["implement"] = NodeSpec("implement", ("scope_gate",), "write", retry_budget=retry_budget)

    @property
    def key(self):
        return self.run, self.branch

    def _spec(self, node):
        if node not in self.nodes or self.experiment and node in DELIVERY:
            raise ValueError("Unknown or forbidden execution node")
        return self.nodes[node]

    def _state(self, db):
        rows = db.execute("""SELECT * FROM graph_checkpoints WHERE seq IN
                             (SELECT max(seq) FROM graph_checkpoints WHERE run=? AND branch=? GROUP BY node)
                             ORDER BY seq""", self.key)
        return {row["node"]: Checkpoint.load(row) for row in rows}

    def state(self):
        with self.store.connect() as db:
            return self._state(db)

    def _append(self, db, node, digest, ref, status, parents=None):
        spec = self._spec(node)
        state = self._state(db)
        previous = state.get(node)
        attempt = 1
        if previous:
            finishing = previous.status in ("running", "deferred") and status != previous.status
            attempt = previous.attempt if finishing else previous.attempt + 1
        if parents is None:
            parents = [state[k].seq for k in spec.deps if k in state]
        cursor = db.execute("""INSERT INTO graph_checkpoints
            (run,branch,node,attempt,parent_ids_json,input_digest,output_ref,status,version,created)
            VALUES (?,?,?,?,?,?,?,?,1,?)""",
            (*self.key, node, attempt, json.dumps(parents), digest, ref, status, time.time()))
        return Checkpoint.load(db.execute("SELECT * FROM graph_checkpoints WHERE seq=?", (cursor.lastrowid,)).fetchone())

    def observe(self, node, inputs, output, status="completed", *, db=None):
        """Append a factual observation, never executable model text or raw evidence."""
        if db is None:
            with self.store.connect() as writer:
                writer.execute("BEGIN IMMEDIATE")
                return self.observe(node, inputs, output, status, db=writer)
        return self._append(db, node, fingerprint(inputs), "sha256:" + fingerprint(output), status)

    def _last_interrupt(self, db):
        return db.execute("SELECT * FROM graph_interrupts WHERE run=? AND branch=? ORDER BY revision DESC LIMIT 1",
                          self.key).fetchone()

    def can_write(self, db, *, authorizing_delivery=False):
        last = self._last_interrupt(db)
        if _takeover(db, self.run) or last and last["status"] == "rejected":
            return False
        if last and last["status"] in {"pending", "expired", "approved"}:
            # No automatic workspace or remote write while a decision is
            # outstanding. Runtime._deliver independently verifies a fresh grant.
            return authorizing_delivery and last["node"] == "delivery_auth"
        return True

    def ensure_writable(self):
        with self.store.connect() as db:
            if not self.can_write(db):
                raise PermissionError("Automatic writes require an active grant without human takeover")

    def terminal(self, db, status, result, task_fields):
        """Mirror only committed outcomes after cancellation/revision arbitration."""
        state = self._state(db)
        last = max(state.values(), key=lambda cp: cp.seq)
        for cp in state.values():
            if cp.status == "running" or cp.node == "acceptance_baseline" and cp.status == "deferred":
                self._append(db, cp.node, cp.input_digest, "sha256:" + fingerprint(result), status, [cp.seq])
        if status == "awaiting_approval":
            self.interrupt("delivery_auth", "delivery", result, db=db)
        elif status in {"blocked", "insufficient_evidence", "waiting_budget", "failed"} and not (
                task_fields and task_fields.get("state") == "queued"):
            failed = next((cp for cp in reversed(list(state.values())) if cp.status not in SUCCESS), last)
            reason = failed.status if failed.status in ("scope_expansion", "privilege_escalation") else status
            if status in {"waiting_budget", "failed"}:
                reason = "budget_exceeded"
            self.interrupt(failed.node, reason, result, options=("supplement", "reject", "takeover"), db=db)

    def authorized(self, db, bound, task, automatic):
        # Called exclusively inside Runtime._deliver after all production checks.
        row = self._last_interrupt(db)
        if row and row["node"] == "delivery_auth" and row["status"] in {"pending", "approved", "expired"}:
            if row["status"] == "expired" or not self._valid(db, row):
                # Keep the old decision invalid. The independently checked grant
                # gets its own revision, even when the candidate did not change.
                db.execute("UPDATE graph_interrupts SET status='expired' WHERE id=?", (row["id"],))
                self.interrupt("delivery_auth", "delivery", bound, db=db)
                row = self._pending(db)
            db.execute("""UPDATE graph_interrupts SET status='consumed',resolution_json=?,resolved_at=?,resolved_by=?
                          WHERE id=?""", (json.dumps(task), time.time(), "policy" if automatic else "operator", row["id"]))
        self.observe("delivery_auth", bound, task, db=db)

    def _pending(self, db):
        return db.execute("SELECT * FROM graph_interrupts WHERE run=? AND branch=? AND status='pending'",
                          self.key).fetchone()

    def _valid(self, db, row):
        head = db.execute("SELECT coalesce(max(seq),0) FROM graph_checkpoints WHERE run=? AND branch=?",
                          self.key).fetchone()[0]
        return (row["expires"] > time.time() and row["head"] == head and
                row["binding"] == _binding(db, self.run) and not _takeover(db, self.run))

    def interrupt(self, node, reason, inputs=None, *, options=("approve", "reject", "takeover"),
                  ttl=86400, db=None):
        self._spec(node)
        if not isinstance(reason, str) or not reason or len(reason) > 128:
            raise ValueError("Invalid interrupt reason")
        if not math.isfinite(ttl) or ttl <= 0 or not options or not set(options) <= {
                "approve", "reject", "takeover", "supplement", "retry"}:
            raise ValueError("Invalid interrupt")
        if db is None:
            with self.store.connect() as writer:
                writer.execute("BEGIN IMMEDIATE")
                return self.interrupt(node, reason, inputs, options=options, ttl=ttl, db=writer)
        prior = self._pending(db)
        head = max((cp.seq for cp in self._state(db).values()), default=0)
        binding = _binding(db, self.run)
        digest = fingerprint([self.key, self.project, node, reason, inputs, options, head, binding])
        if prior:
            if self._valid(db, prior):
                if prior["digest"] == digest:
                    return Interrupt.load(prior)
                raise ValueError("Resolve the active interrupt first")
            db.execute("UPDATE graph_interrupts SET status='expired' WHERE id=?", (prior["id"],))
        revision = db.execute("SELECT coalesce(max(revision),0)+1 FROM graph_interrupts WHERE run=? AND branch=?",
                              self.key).fetchone()[0]
        now, identifier = time.time(), uuid.uuid4().hex
        db.execute("""INSERT INTO graph_interrupts
            (id,run,project,branch,node,reason,options_json,digest,revision,status,created,expires,head,binding)
            VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?,?,?)""",
            (identifier, self.run, self.project, self.branch, node, reason, json.dumps(options),
             digest, revision, now, now + ttl, head, binding))
        return Interrupt.load(self._pending(db))

    def resume(self, identifier, digest, revision, resolution, resolved_by):
        """Consume once under the same write lock as the version read. No external action here."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._pending(db)
            if (not row or row["id"] != identifier or row["project"] != self.project or
                    row["digest"] != digest or type(revision) is not int or row["revision"] != revision):
                return False
            if not self._valid(db, row):
                db.execute("UPDATE graph_interrupts SET status='expired' WHERE id=?", (identifier,))
                return False
            if resolution not in json.loads(row["options_json"]) or not isinstance(resolved_by, str) or not resolved_by.strip():
                raise ValueError("Invalid interrupt resolution")
            status = {"reject": "rejected", "takeover": "takeover"}.get(resolution, "approved")
            db.execute("""UPDATE graph_interrupts SET status=?,resolution_json=?,resolved_by=?,resolved_at=?
                          WHERE id=? AND status='pending'""",
                       (status, json.dumps(resolution), resolved_by, time.time(), identifier))
            if not self.experiment and resolution in {"reject", "takeover", "supplement", "retry"}:
                from .adaptive_routing import observe_terminal
                label = {"reject": "rejected", "takeover": "takeover"}.get(resolution, "rework")
                observe_terminal(self.store, self.project, self.run, label, source="human_action", db=db)
            if resolution in {"supplement", "retry"}:
                restart = "implement" if row["reason"] == "budget_exceeded" else row["node"]
                state = self._state(db)
                for name in self._affected({restart}):
                    if name in state:
                        self._append(db, name, digest, "", "invalidated", [state[name].seq])
                db.execute("UPDATE graph_interrupts SET status='consumed' WHERE id=?", (identifier,))
            return True

    def _affected(self, roots):
        affected = set(roots)
        for spec in self.nodes.values():
            if affected.intersection(spec.deps):
                affected.add(spec.id)
        return affected

    def replay_from_node(self, node, *, changed=(), branch=None, experiment=False):
        """Fork from an immutable cut. Only completed, compatible evidence can cross it."""
        self._spec(node)
        roots = {node, "delivery_auth"}
        for key in changed:
            root = CHANGE_ROOTS.get(key, key)
            self._spec(root)
            roots.add(root)
        affected = self._affected(roots)
        target = ExecutionGraph(self.store, self.run, self.project, branch=branch or uuid.uuid4().hex,
                                experiment=self.experiment or experiment, retry_budget=self.nodes["implement"].retry_budget)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if target.branch == self.branch or target.branch == "main" or target._state(db) or target._pending(db):
                raise ValueError("Replay requires a fresh branch")
            state = self._state(db)
            copied = set()
            for spec in self.nodes.values():
                cp = state.get(spec.id)
                if (cp and cp.status in SUCCESS and spec.id not in affected and cp.version == 1
                        and all(dep in copied and state[dep].seq < cp.seq for dep in spec.deps)):
                    target._append(db, spec.id, cp.input_digest, cp.output_ref, "reused", [cp.seq])
                    copied.add(spec.id)
            if not copied:
                target._append(db, "ready", fingerprint([]), "", "invalidated", [])
        return target

    def _ready(self, state):
        done = set()
        for spec in self.nodes.values():
            if self.experiment and spec.id in DELIVERY or not set(spec.deps) <= done:
                continue
            cp = state.get(spec.id)
            if not cp or cp.status == "invalidated" or any(state[dep].seq > cp.seq for dep in spec.deps):
                yield spec.id
            elif cp.status in SUCCESS:
                done.add(spec.id)

    def next_nodes(self):
        with self.store.connect() as db:
            prior = self._last_interrupt(db)
            if _takeover(db, self.run) or prior and prior["status"] in {"pending", "rejected", "expired"}:
                return ()
            return tuple(self._ready(self._state(db)))

    def step(self, actions, inputs, *, guard=None, lookup_receipt=None):
        """Claim one node. Callbacks get sealed refs. No waiting worker or lock across calls."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = self._last_interrupt(db)
            if _takeover(db, self.run) or prior and prior["status"] == "rejected":
                raise PermissionError("Human takeover or rejected decision")
            if prior and prior["status"] == "pending":
                if self._valid(db, prior):
                    return Interrupt.load(prior)
                # Expired requests never turn into implicit permission, even if
                # the caller omitted the original guard on a restarted worker.
                db.execute("UPDATE graph_interrupts SET status='expired' WHERE id=?", (prior["id"],))
            state = self._state(db)
            receipt = state.get("delivery_receipt")
            if receipt and receipt.status in {"unknown", "running"}:
                node = "delivery_receipt"
            else:
                node = next(self._ready(state), None)
            if prior and prior["status"] in ("pending", "expired", "approved") and prior["node"] != node:
                return self.interrupt(prior["node"], prior["reason"], inputs,
                                      options=json.loads(prior["options_json"]), db=db)
            if not node:
                return None
            if node == "delivery_receipt" and not receipt:
                # Authorization is scoped to the same inputs and run revision, and
                # may expire between a successful authorization and publication.
                authorization = state["delivery_auth"]
                expected = fingerprint([inputs, [state["risk_review"].seq]])
                if (not prior or prior["node"] != "delivery_auth" or prior["status"] != "consumed"
                        or prior["expires"] <= time.time() or prior["binding"] != _binding(db, self.run)
                        or authorization.input_digest != expected):
                    node = "delivery_auth"
                    state[node] = self._append(db, node, expected, "", "invalidated")
            spec = self._spec(node)
            parents = tuple(state[d] for d in spec.deps)
            identity = fingerprint([inputs, [p.seq for p in parents]])
            reason = spec.guard or guard
            if prior and prior["status"] in ("pending", "expired", "approved"):
                reason = reason or prior["reason"]
            if reason:
                options = ("approve", "reject", "takeover")
                expected = fingerprint([self.key, self.project, node, reason, identity, options,
                                        max((cp.seq for cp in state.values()), default=0), _binding(db, self.run)])
                if not prior or prior["status"] != "approved" or prior["digest"] != expected or not self._valid(db, prior):
                    return self.interrupt(node, reason, identity, db=db)
                db.execute("UPDATE graph_interrupts SET status='consumed' WHERE id=?", (prior["id"],))
            if spec.effect == "remote":
                if not lookup_receipt:
                    raise ValueError("Delivery receipt lookup required")
                # A running or unknown write can only be reconciled, never reissued.
                reconcile = bool(receipt) or db.execute(
                    "SELECT 1 FROM graph_checkpoints WHERE run=? AND node='delivery_receipt' LIMIT 1",
                    (self.run,)).fetchone() is not None
            claim = self._append(db, node, identity, "", "running")
        try:
            result = lookup_receipt() if spec.effect == "remote" else None
            if result is None:
                if spec.effect == "remote" and reconcile:
                    result = {"decision": "unknown"}
                else:
                    if spec.effect in ("write", "remote"):
                        self.ensure_writable()
                    result = actions[node](inputs, parents)
            decision = result.get("decision", "completed")
            if not isinstance(decision, str) or not decision or len(decision) > 64:
                raise ValueError("Invalid graph decision")
            ref = "sha256:" + fingerprint(result)
        except BaseException:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if self._state(db)[node].seq == claim.seq:
                    self._append(db, node, identity, "", "unknown" if spec.effect == "remote" else "failed", [claim.seq])
            raise
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._state(db)[node].seq != claim.seq:
                raise RuntimeError("Stale graph claim")
            cp = self._append(db, node, identity, ref, decision, [claim.seq])
            if decision == "repairable" and node in {"verify", "review", "risk_review"}:
                count = db.execute("""SELECT count(*) FROM graph_checkpoints
                    WHERE run=? AND branch=? AND status='repairable'""", self.key).fetchone()[0]
                if count <= self.nodes["implement"].retry_budget:
                    self._append(db, "implement", identity, "", "invalidated", [cp.seq])
                    self._append(db, "verify", identity, "", "invalidated", [cp.seq])
                    for name in ("review", "risk_review"):
                        if name in self._state(db):
                            self._append(db, name, identity, "", "invalidated", [cp.seq])
                    return cp
                decision = "budget_exceeded"
            if decision in {"insufficient_evidence", "budget_exceeded", "scope_expansion", "privilege_escalation"}:
                return self.interrupt(node, decision, cp.seq, options=("supplement", "reject", "takeover"), db=db)
            return cp


def summary(store, run):
    active = []
    with store.snapshot() as db:
        rows = store.query("SELECT * FROM graph_checkpoints WHERE run=? ORDER BY seq DESC LIMIT 257", (run,))
        for row in db.execute("SELECT * FROM graph_interrupts WHERE run=? AND status='pending' LIMIT 32", (run,)):
            if ExecutionGraph(store, run, row["project"], branch=row["branch"])._valid(db, row):
                active.append(vars(Interrupt.load(row)))
    for row in rows:
        row["parent_ids"] = json.loads(row.pop("parent_ids_json"))
    return {"graph_checkpoints": list(reversed(rows[:256])), "graph_truncated": len(rows) > 256,
            "graph_interrupts": active}
