"""Project-scoped read models; pagination cannot hide another project's work."""
import json
from .store import decode_object, decode_evidence
from .settlement import CODE_SQL


ACTIVE = ["queued", "planning", "executing", "evaluating", "pr_open", "releasing", "deploying"]
ATTENTION = ["waiting_budget", "awaiting_approval", "blocked", "failed", "insufficient_evidence", "interrupted", "regressed", "unverified_merge", "ci_failed", "release_failed", "deploy_failed", "expired"]

# Derive attention from the latest attempt without changing the PR tracking state.
# decision_reason 来自 task_decisions：批量初筛或规划暂缓/不采纳的理由，供无运行记录的任务显示。
# started 可能逐毫秒相同；latest run 一律用 rowid 决胜（随插入单调），避免各读模型选中不同的 run。
TASKS = """(SELECT t.*, json_extract(CASE WHEN json_valid(d.data) THEN d.data ELSE '{}' END,'$.reason') AS decision_reason, CASE
    WHEN t.state='pr_open' AND json_extract(CASE WHEN json_valid(r.result) THEN r.result ELSE '{}' END, '$.delivery_status')='ci_failed' THEN 'ci_failed'
    WHEN t.state='merged' AND json_extract(CASE WHEN json_valid(r.result) THEN r.result ELSE '{}' END, '$.feedback.state')='regressed' THEN 'regressed'
    WHEN t.state='merged' AND json_extract(CASE WHEN json_valid(r.result) THEN r.result ELSE '{}' END, '$.automation.deploy.state') IN ('failed','health_failed','health_unconfirmed','rollback_health_unconfirmed','rollback_failed','blocked','blocked_verification','dispatch_unknown','rerun_unknown','reconciliation_blocked') THEN 'deploy_failed'
    WHEN t.state='merged' AND json_extract(CASE WHEN json_valid(r.result) THEN r.result ELSE '{}' END, '$.automation.release.state') IN ('failed','blocked','blocked_verification','dispatch_unknown','rerun_unknown','reconciliation_blocked') THEN 'release_failed'
    WHEN t.state='merged' AND json_extract(CASE WHEN json_valid(r.result) THEN r.result ELSE '{}' END, '$.automation.deploy.state') IN ('pending','dispatching','submitted','queued','running','rerunning','rolling_back','waiting_target','waiting_verification','waiting_release') THEN 'deploying'
    WHEN t.state='merged' AND json_extract(CASE WHEN json_valid(r.result) THEN r.result ELSE '{}' END, '$.automation.release.state') IN ('pending','dispatching','submitted','queued','running','rerunning','waiting_verification') THEN 'releasing'
    ELSE t.state END AS display_state FROM tasks t LEFT JOIN runs r
    ON r.id=(SELECT id FROM runs WHERE task=t.id ORDER BY started DESC,rowid DESC LIMIT 1)
    LEFT JOIN task_decisions d ON d.task=t.id)"""


DETAIL_ONLY = ("body", "evidence")


def list_columns(store):
    """列表列裁剪：正文与证据只在详情接口下发，避免每次轮询重复传输整页任务原文。"""
    names = [row["name"] for row in store.query("PRAGMA table_info(tasks)")]
    return ", ".join(["tasks." + name for name in names if name not in DETAIL_ONLY] +
                     ["tasks.decision_reason", "tasks.display_state", CODE_SQL])


def records(store, project=None, limit=50, offset=0, group="all", include_system=True):
    limit = max(1, min(200, int(limit)))
    offset = max(0, int(offset))
    clause, args = ("project=?", [project]) if project else ("1=1", [])
    count_clause = clause
    if not include_system:
        count_clause += " AND source NOT LIKE 'system_%'"
    task_clause = count_clause
    if group in ["active", "attention", "history"]:
        states = ACTIVE if group == "active" else ATTENTION if group == "attention" else ACTIVE + ATTENTION
        task_clause += " AND display_state " + ("NOT " if group == "history" else "") + "IN (" + ",".join("?" for _ in states) + ")"
        args += states
    total = store.one("SELECT count(*) AS n FROM " + TASKS + " WHERE " + task_clause, args)["n"]
    import time
    from .experience import queue_status
    tasks = store.query("SELECT " + list_columns(store) + " FROM " + TASKS + " tasks WHERE " + task_clause +
                        " ORDER BY " + store.queue_order(display=True) +
                        " LIMIT ? OFFSET ?", (*args, time.time(), time.time(), limit, offset))
    queue = {row["id"]: row for row in queue_status(store, project)} if project else {}
    for task in tasks:
        if task["id"] in queue:
            task.update({k: queue[task["id"]][k] for k in ["wait_reason", "queue_position", "dependency", "dependencies"]})
    base_args = (project,) if project else ()
    # Include the latest attempt for every visible task, even if it is older than the history window.
    task_ids = [t["id"] for t in tasks]
    runs = store.query("SELECT id,project,task,state,calls,tokens,started,ended,base,result FROM runs WHERE " + clause +
                       " ORDER BY started DESC,rowid DESC LIMIT 100", base_args)
    if task_ids:
        latest = store.query("SELECT r.id,r.project,r.task,r.state,r.calls,r.tokens,r.started,r.ended,r.base,r.result "
                             "FROM runs r WHERE r.task IN (" + ",".join("?" for _ in task_ids) + ") "
                             "AND r.id=(SELECT id FROM runs WHERE task=r.task ORDER BY started DESC,rowid DESC LIMIT 1)", task_ids)
        runs = sorted({r["id"]: r for r in runs + latest}.values(), key=lambda r: r["started"] or 0, reverse=True)
    active = store.query("SELECT id,project,task,state,calls,tokens,started,ended,base,result FROM runs WHERE " + clause + " AND ended IS NULL", base_args)
    runs = sorted({r["id"]: r for r in runs + active}.values(), key=lambda r: r["started"] or 0, reverse=True)
    # 运行中任务可能不在当前分页/分组的任务列表里，标题随运行行一起返回，
    # 避免工作台「当前任务」退化成状态词。只标注未结束的运行，开销有界。
    running_tasks = {row["task"] for row in runs if row["ended"] is None}
    if running_tasks:
        titles = {row["id"]: row["title"] for row in store.query(
            "SELECT id,title FROM tasks WHERE id IN (" + ",".join("?" for _ in running_tasks) + ")",
            tuple(running_tasks))}
        for row in runs:
            if row["ended"] is None:
                row["task_title"] = titles.get(row["task"])
        active_ids = [row["id"] for row in runs if row["ended"] is None]
        calls = store.query("SELECT run,role,provider,model FROM calls WHERE state='reserved' AND run IN (" +
                            ",".join("?" for _ in active_ids) + ") ORDER BY created DESC,id DESC", active_ids)
        current_models = {}
        for call in calls:
            current_models.setdefault(call["run"], {key: call[key] for key in ("role", "provider", "model")})
        for row in runs:
            if row["ended"] is None:
                row["current_model"] = current_models.get(row["id"])
    if runs:
        stage_rows = store.query(
            "SELECT s.run,s.stage,s.created,json_extract(CASE WHEN json_valid(s.data) THEN s.data ELSE '{}' END,'$.decision') AS decision "
            "FROM stages s JOIN (SELECT run,max(rowid) AS rowid FROM stages WHERE run IN ("
            + ",".join("?" for _ in runs) + ") GROUP BY run) latest ON latest.rowid=s.rowid",
            tuple(r["id"] for r in runs))
        latest_stage = {}
        for stage in stage_rows:
            latest_stage[stage["run"]] = stage
        by_run = {run["id"]: latest_stage.get(run["id"]) for run in runs}
    else:
        by_run = {}
    for row in runs:
        result = decode_evidence(row.pop("result"))
        row["evidence_error"] = result.get("evidence_error")
        for key in ["summary", "reason", "pr", "value", "plan_reason", "plan_decision", "failure", "stage", "delivery_status", "automation"]:
            row[key] = result.get(key)
        row["scope"] = result.get("scope", result.get("files", []))
        row["review_decision"] = result.get("review", {}).get("decision")
        row["evaluation_decision"] = result.get("evaluation", {}).get("decision")
        stage = by_run.get(row["id"])
        row["last_stage"] = stage["stage"] if stage else None
        row["last_stage_at"] = stage["created"] if stage else None
        row["last_stage_decision"] = stage["decision"] if stage else None
    from .config_history import public_events
    return {"tasks": tasks, "runs": runs,
            "events": public_events(store.query("SELECT * FROM events WHERE " + ("(project=? OR project IS NULL)" if project else "1=1") + " ORDER BY seq DESC LIMIT 100", base_args)),
            "pagination": {"total": total, "limit": limit, "offset": offset, "has_more": offset + limit < total},
            "task_counts": store.query("SELECT display_state AS state,count(*) AS count FROM " + TASKS + " WHERE " + count_clause + " GROUP BY display_state", base_args)}
