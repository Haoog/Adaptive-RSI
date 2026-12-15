"""Bounded desktop projections. Keep decisions in the scheduler and delivery APIs."""
from collections import OrderedDict
import json
import re
import threading
import time
import uuid

from .config import BUILTIN_PROVIDERS
from .dashboard import TASKS
from .knowledge import PRODUCTION_STOP
from .store import decode_object
from .settlement import CODE_SQL, summary as settlement_summary
from .task_revisions import task_version


QUEUE_PAGE = 200
_QUEUE_LOCK = threading.Lock()


def _queue_window(runtime, project, offset, cursor, now, head_only):
    """Freeze membership and order only. No SQLite reader survives a request.

    State, urgency and even the aging rank can move across a keyset boundary.
    A bounded process-local ID snapshot keeps continuation repeatable while
    detail rows (including cancellations) are always read from the current DB.
    """
    store = runtime.store
    if cursor is None:
        ids = tuple(row["id"] for row in store.stream(
            "SELECT id FROM " + TASKS + " tasks WHERE project=? AND (display_state IN "
            "('queued','planning','executing','evaluating','waiting_budget','blocked','failed',"
            "'insufficient_evidence','deferred','awaiting_approval','pr_open','interrupted',"
            "'releasing','deploying','ci_failed') OR id IN "
            "(SELECT task FROM runs WHERE project=? AND ended IS NULL)) "
            "ORDER BY display_state IN ('planning','executing','evaluating') DESC,display_state='queued' DESC,"
            + ",".join(store.claim_keys()) + " LIMIT ? OFFSET ?",
            (project, project, now, QUEUE_PAGE + 1 if head_only else -1, offset)))
        if head_only or len(ids) <= QUEUE_PAGE:
            # Live overlays must not allocate a new snapshot or evict the
            # original traversal on every scheduler notification.
            return ids[:QUEUE_PAGE], None, len(ids) > QUEUE_PAGE
        offset = 0
    with _QUEUE_LOCK:
        snapshots = vars(runtime).setdefault("_queue_snapshots", OrderedDict())
        clock = time.monotonic()
        while snapshots and next(iter(snapshots.values()))[0] <= clock:
            snapshots.popitem(last=False)
        if cursor is not None:
            if offset or not isinstance(cursor, str) or not re.fullmatch(r"[0-9a-f]{32}\.[1-9][0-9]{0,8}", cursor):
                raise ValueError("Invalid queue cursor")
            key, position = cursor.split(".")
            saved = snapshots.get(key)
            offset = int(position)
            if not saved or saved[1] != project or offset >= len(saved[2]) or offset % QUEUE_PAGE:
                raise ValueError("Unknown or expired queue cursor")
            ids = saved[2]
        else:
            key = next((key for key, (_, owner, rows) in reversed(snapshots.items())
                        if owner == project and rows == ids), None) or uuid.uuid4().hex
        snapshots[key] = (clock + 600, project, ids)
        snapshots.move_to_end(key)
        while len(snapshots) > 1 and (len(snapshots) > 32 or
                                      sum(len(row[2]) for row in snapshots.values()) > 500_000):
            snapshots.popitem(last=False)
    end = offset + QUEUE_PAGE
    more = end < len(ids)
    return ids[offset:end], f"{key}.{end}" if more else None, more


def task_queue(runtime, project, offset=0, cursor=None, *, head_only=False):
    if (type(offset) is not int or not 0 <= offset <= 999999999 or
            head_only and (offset or cursor is not None)):
        raise ValueError("Invalid queue window")
    store = runtime.store
    now = time.time()
    with runtime.dispatch_lock:
        grants = runtime._single_goals.get(project, {}).copy()
    with store.snapshot():
        owner = runtime.project(project)
        active = store.query("SELECT r.id,r.task,t.source FROM runs r JOIN tasks t ON t.id=r.task "
                             "WHERE r.project=? AND r.ended IS NULL", (project,))
        busy = [row["source"] for row in active]
        capacity = store.one("SELECT count(*) AS n FROM runs WHERE ended IS NULL")["n"]
        at_capacity = capacity >= runtime.config()["limits"]["concurrency"]
        pressure = runtime.resource_pressure.projects.get(project)
        constrained = pressure and not pressure["admitted"] and now - pressure["checked_at"] < 60
        outside_hours = runtime.next_effective_schedule(project, now) > now + 1
        ids, next_cursor, more = _queue_window(runtime, project, offset, cursor, now, head_only)
        rows = store.query(
            "SELECT id,title,source,display_state AS state,available,updated," + CODE_SQL + ","
            "(SELECT r.id FROM runs r INDEXED BY task_runs WHERE r.task=tasks.id AND r.project=tasks.project "
            "ORDER BY r.started DESC,r.rowid DESC LIMIT 1) AS run,"
            "(SELECT d.dependency FROM task_dependencies d LEFT JOIN tasks p ON p.id=d.dependency "
            "WHERE d.task=tasks.id AND (p.id IS NULL OR p.state<>'merged') LIMIT 1) AS dependency "
            "FROM (SELECT key AS position,value AS wanted FROM json_each(?)) CROSS JOIN " + TASKS +
            " tasks WHERE tasks.id=wanted AND tasks.project=? ORDER BY position",
            (json.dumps(ids), project)) if ids else []
        for row in rows:
            single = grants.get(row["id"]) == row["updated"]
            reasons = []
            if row["settlement_code"]:
                single = False
                reasons.append(row["settlement_code"])
            if row["state"] in ("queued", "waiting_budget"):
                if row["dependency"]:
                    reasons.append("dependency")
                if row["available"] > now:
                    reasons.append("backoff")
                if owner["paused"] and not single:
                    reasons.append("paused")
                if at_capacity or not store.compatible_source(busy, row["source"]):
                    reasons.append("running")
                if constrained:
                    reasons.append("resource_pressure")
                if outside_hours:
                    reasons.append("working_hours")
            row.update(run_once=single, reasons=reasons or [
                "ready" if row["state"] == "queued" else row["state"]])
    return {"project": project, "tasks": rows, "has_more": more, "next_cursor": next_cursor}


def run_task_context(store, run, task):
    """Bind writes to the displayed attempt, even when viewing historical evidence."""
    return {"expected_run_id": run["id"], "task_revision": task_version(task) if task else None,
            "task_status": {key: task[key] for key in ("source", "state")} if task else None,
            "settlement": settlement_summary(store, run["task"])}


def run_evidence(store, run, config):
    """Count direct provenance only. A simulated guard hit is never a production stop."""
    args = (run["project"], run["id"])
    counts = {row["kind"]: row["n"] for row in store.query(
        "SELECT kind,count(*) AS n FROM knowledge_events WHERE project=? AND run_id=? "
        "AND (kind<>'prevented_regression' OR " + PRODUCTION_STOP + ") GROUP BY kind", args)}
    drafts = store.query("SELECT id,status,knowledge_id FROM learning_candidates WHERE project=? AND "
                         "CASE WHEN json_valid(evidence_json) THEN json_extract(evidence_json,'$.run_id')=? END", args)
    # Confirming a draft records the same fact. Count it once at discovery.
    recorded = store.query("SELECT knowledge_id FROM knowledge_events WHERE project=? AND run_id=? "
                           "AND kind='recorded'", args)
    independent = {r["knowledge_id"] for r in recorded} - {d["knowledge_id"] for d in drafts}
    calls = store.query("SELECT role,provider,model,effort,state,created,seconds FROM calls "
                        "WHERE project=? AND run=? ORDER BY created,rowid", args)
    providers = {p["id"]: p.get("protocol", "codex") for p in BUILTIN_PROVIDERS}
    for provider in run["config"].get("providers") or []:
        if isinstance(provider, dict) and isinstance(provider.get("id"), str):
            providers[provider["id"]] = provider.get("protocol", "codex")
    models = run["config"].get("models") or {}
    for call in calls:
        call["protocol"] = providers.get(call["provider"], call["provider"])
        route = models.get(call["role"]) if isinstance(models, dict) else None
        fallback = route.get("fallback") if isinstance(route, dict) else None
        if isinstance(fallback, dict):
            call["fallback"] = all(call[k] == fallback.get(k) for k in ("provider", "model", "effort"))
    return {"calls": calls,
            "delivery_policy": {key: config["delivery"].get(key) for key in ("mode", "auto_merge")},
            "learning_trace": {"events": counts, "drafts": drafts, "discovered": len(independent) + len(drafts)}}


def stage_summary(stage):
    data = decode_object(stage.pop("data"))
    # Stage payloads can contain large prompts. Expose only the recorded verdict.
    stage.update({key: data[key] for key in ("decision", "summary", "reason", "failure") if key in data})
    stage.setdefault("decision", None)
