"""Bounded desktop projections. Keep decisions in the scheduler and delivery APIs."""
import time

from .config import BUILTIN_PROVIDERS
from .dashboard import TASKS
from .knowledge import PRODUCTION_STOP
from .store import decode_object
from .settlement import CODE_SQL, summary as settlement_summary
from .task_revisions import task_version


def task_queue(runtime, project, offset):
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
        rows = store.query(
            "SELECT id,title,source,display_state AS state,available,updated," + CODE_SQL + ","
            "(SELECT r.id FROM runs r WHERE r.task=tasks.id AND r.project=tasks.project "
            "ORDER BY r.started DESC,r.rowid DESC LIMIT 1) AS run,"
            "(SELECT d.dependency FROM task_dependencies d LEFT JOIN tasks p ON p.id=d.dependency "
            "WHERE d.task=tasks.id AND (p.id IS NULL OR p.state<>'merged') LIMIT 1) AS dependency "
            "FROM " + TASKS + " tasks WHERE project=? AND (display_state IN ('queued','planning','executing',"
            "'evaluating','waiting_budget','blocked','failed','insufficient_evidence','deferred','awaiting_approval','pr_open','interrupted',"
            "'releasing','deploying','ci_failed') "
            "OR id IN (SELECT task FROM runs WHERE project=? AND ended IS NULL)) "
            "ORDER BY state IN ('planning','executing','evaluating') DESC,state='queued' DESC,"
            + store.queue_order() + " LIMIT 201 OFFSET ?", (project, project, now, offset))
        for row in rows[:200]:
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
    return {"project": project, "tasks": rows[:200], "has_more": len(rows) > 200}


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
