"""Project-scoped evidence views. GETs never refresh, consolidate, replay or run agents."""
from collections import Counter, defaultdict
import json
import re
import time

from .config import compatibility
from .contracts import GUARDRAIL_REQUESTS
from .discovery import evidence_anchors
from .evolution import ELIGIBLE_CASE, case_spec, overlay_available
from .gitops import git
from .knowledge import (MEMORY_MIN_EFFECTIVE, MEMORY_MIN_PER_ARM, MEMORY_SHRINKAGE, PRODUCTION_STOP,
                        _path, memory_utilities)
from .learning import Guardrails, decide_candidate
from .maintenance_evidence import full_sha
from .pareto_archive import ledgers
from .shadow import cohort_summary
from .settlement import CODE_SQL
from .store import decode_evidence, decode_object
from .task_value_report import report
from .usage_report import HISTORY_CALL_COLUMNS, _history_cost


WEEK = 7 * 86400
CONSOLE = "human:console"
STATES = ("recorded", "confirmed", "used", "proven")


def _recent_shadow(store, project, limit=10):
    rows = store.query("SELECT id,task,role,cohort,created,finished,context_json,input_digest,results_json,"
                       "verdict_json FROM shadow_observations WHERE project=? ORDER BY created DESC,rowid DESC LIMIT ?",
                       (project, limit))
    for row in rows:
        context = decode_object(row.pop("context_json"))
        # Neither raw model configuration nor private knowledge snapshots belong in a response.
        row["context"] = {k: context.get(k) for k in ("policy_version", "baseline_version", "repository_sha",
                          "task_family", "assigned_before_execution", "assignment_probability", "outcome_window_days")}
        for field in ("results", "verdict"):
            value = row.pop(field + "_json")
            row[field] = decode_object(value) if value else None
    return rows


def _track(store, project):
    run = store.one("SELECT r.id,r.task,r.state,r.started,r.ended,r.result,t.title FROM runs r "
                    "JOIN tasks t ON r.task=t.id AND r.project=t.project WHERE r.project=? "
                    "AND t.source NOT LIKE 'system_%' ORDER BY r.ended IS NULL DESC,r.started DESC,r.rowid DESC LIMIT 1",
                    (project,))
    evidence = decode_evidence(run.pop("result")) if run else {}
    checks = evidence.get("evaluation", {}).get("checks", {})
    totals = {name: {"passed": sum(r.get("passed") is True for r in rows),
                     "failed": sum(r.get("passed") is False for r in rows), "total": len(rows)}
              for name, rows in checks.items() if rows}
    stage = evidence.get("stage")
    phases = []
    if run:
        run["solver_policy"] = store.setting("run-solver:" + run["id"])
        phases = store.query("SELECT phase,started,ended FROM phase_times WHERE run=? ORDER BY started", (run["id"],))
        if not run["ended"]:
            active = [p["phase"] for p in phases if p["ended"] is None]
            stage = active[-1] if active else stage or run["state"]
            stage = {"executing": "implementation", "evaluating": "verification",
                     "evaluation": "verification", "publishing": "delivery"}.get(stage, stage)
        else:
            stage = None
    return {"run": run, "current_stage": stage, "phases": phases,
            "stages": ["planning", "implementation", "verification", "review", "delivery"],
            "verification": [{"branch": name, "checks": totals.get(key)} for name, key in (
                ("frozen_regression", "candidate"), ("independent_acceptance", "acceptance_candidate"),
                ("candidate_checks", "candidate_full"))],
            "baseline_failed": totals.get("baseline", {}).get("failed"),
            "candidate_passed": totals.get("candidate", {}).get("passed"), "checks": totals,
            "review": evidence.get("review", {}).get("decision"), "delivery": evidence.get("delivery_status")}


def _priorities(store, project, offset=0):
    items, counts = [], {}
    for kind, sql in (
        ("awaiting_approval", "SELECT id,title,updated FROM tasks WHERE project=? AND state='awaiting_approval'"),
        ("policy_ready", "SELECT id,kind AS title,created AS updated FROM candidates WHERE project=? AND status='ready'"),
        ("human_takeover", "SELECT r.id,r.task,t.title,r.started AS updated FROM runs r JOIN tasks t "
         "ON t.id=r.task AND t.project=r.project WHERE r.project=? AND r.state='pr_open' AND CASE WHEN "
         "json_valid(r.result) THEN json_extract(r.result,'$.human_takeover')=1 AND "
         "coalesce(json_extract(r.result,'$.remote_merged'),0)=0 END"),
        ("blocked", "SELECT id,title,updated," + CODE_SQL + " FROM tasks WHERE project=? AND state='blocked'"),
        ("needs_reverify", "SELECT id,title,updated FROM project_knowledge WHERE project=? AND status='needs_reverify'"),
        ("pending_learning", "SELECT id,rule AS title,updated FROM learning_candidates WHERE project=? AND status='pending'"),
    ):
        rows = store.query("SELECT *,count(*) OVER () AS total FROM (" + sql +
                           ") ORDER BY updated DESC,id LIMIT 25 OFFSET ?", (project, offset))
        counts[kind] = rows[0]["total"] if rows else 0
        for row in rows:
            row.pop("total")
            items.append({"kind": kind, **row})
    return items, counts


def _weekly(store, project, start, now):
    counts = {r["kind"]: r for r in store.query(
        "SELECT kind,count(*) AS n,count(DISTINCT knowledge_id) AS assets FROM knowledge_events "
        "WHERE project=? AND created>=? AND created<? AND (kind<>'prevented_regression' OR " + PRODUCTION_STOP +
        ") GROUP BY kind", (project, start, now))}
    calls = store.query("SELECT " + HISTORY_CALL_COLUMNS + " FROM calls c WHERE c.project=? AND "
                        "c.role IN ('learning','retrospective') AND c.created>=? AND c.created<?", (project, start, now))
    costs = [_history_cost(call)[1] for call in calls]
    total = sum(costs) if costs and None not in costs else None
    used = store.one("SELECT count(DISTINCT knowledge_id) AS n FROM knowledge_events WHERE project=? "
                     "AND created>=? AND created<? AND kind IN ('hit','injected','guardrail_hit')",
                     (project, start, now))["n"]
    return {"since": start, "new": counts.get("recorded", {}).get("assets", 0), "used": used,
            "compiled": counts.get("compiled_guardrail", {}).get("n", 0),
            "prevented_regressions": counts.get("prevented_regression", {}).get("n", 0),
            "extra_cost_usd": total, "cost_reason": ("no_attributed_calls" if not costs else
                                                     "incomplete_call_costs" if total is None else None)}


def _inspector(runtime, project):
    store = runtime.store
    try:
        key = compatibility(runtime.config(project))
    except (KeyError, TypeError, ValueError):
        key = None
    policies = []
    for row in store.query("SELECT id,kind,status,evidence FROM candidates WHERE project=? AND status "
                           "IN ('stable','ready') ORDER BY id", (project,)):
        expected = decode_object(row.pop("evidence")).get("compatibility")
        policies.append({**row, "compatible": expected == key if expected and key else None})
    fresh = sum(overlay_available(case_spec(row).get("overlay")) for row in store.stream(
        "SELECT spec FROM cases WHERE project=? AND split='holdout' AND uses=0 AND " + ELIGIBLE_CASE, (project,)))
    shadow = _recent_shadow(store, project, 1)
    latest = shadow[0] if shadow else None
    if latest:
        latest.pop("results")
        latest["assessment"] = cohort_summary(store, project, latest["cohort"])
    return {"policies": policies, "fresh_holdout": fresh, "shadow": latest}


def _routing_decisions(store, project):
    rows = store.query("SELECT d.*,x.value AS execution,s.value AS outcome FROM routing_decisions d "
                       "LEFT JOIN settings x ON x.key='routing-execution:'||d.id "
                       "LEFT JOIN settings s ON s.key='routing-review:'||d.id "
                       "WHERE d.project=? ORDER BY d.created DESC,d.rowid DESC LIMIT 20",
                       (project,))
    for row in rows:
        details = decode_object(row.pop("excluded_json"))
        receipt = decode_object(row.pop("execution"))
        outcome = decode_object(row.pop("outcome"))
        row.update({k: details.get(k) for k in ("assigned_route", "fallback_reason", "model_version",
                                                "reasoning_effort", "parent_decision", "using_fallback", "fallback_allowed")})
        row.update(call_ids=receipt.get("call_ids", []), actual_route=receipt.get("actual_route"),
                   terminal_outcome=outcome.get("terminal_outcome"), outcome_source=outcome.get("source"),
                   excluded=details.get("routes", []), suggestion=details.get("suggestion"),
                   unknown_rate=details.get("unknown_rate"))
    return rows


def _difficulty_observations(store, project):
    rows = store.query("SELECT o.*,d.role,d.selected_provider,d.selected_model,d.excluded_json "
                       "FROM routing_difficulty_observations o JOIN routing_decisions d "
                       "ON d.id=o.decision_id AND d.project=o.project AND d.run_id=o.run "
                       "WHERE o.project=? AND o.decision_id IS NOT NULL AND o.is_eval_pool=0 "
                       "ORDER BY o.created DESC,o.rowid DESC LIMIT 20", (project,))
    for row in rows:
        detail = decode_object(row.pop("excluded_json"))
        row.update(mode="observe_only", reasoning_effort=detail.get("reasoning_effort", "default"),
                   model_version=detail.get("model_version"), features=decode_object(row.pop("features_json")))
    return rows


def _sleep_brief(store, project):
    row = store.one("SELECT last_event_seq,last_run_at,status,summary_json FROM sleep_consolidation_cursor "
                    "WHERE project=?", (project,))
    if row:
        row["summary"] = decode_object(row.pop("summary_json"))
    return row


def _memory_summary(store, project):
    effects = memory_utilities(store, project)
    stages = store.one("SELECT count(*) AS assignments,count(CASE WHEN pipeline_passed=1 THEN 1 END) AS passed,"
                       "count(CASE WHEN pipeline_passed=0 THEN 1 END) AS failed,count(adopted_at) AS adopted,"
                       "count(rejected_at) AS rejected,count(rework_at) AS rework,count(regressed_at) AS regressed,"
                       "count(reverted_at) AS reverted FROM memory_exposures WHERE project=?", (project,))
    eligible = sum(row["eligible"] for row in effects.values())
    return {"status": "eligible" if eligible else "insufficient_samples", "eligible_items": eligible,
            "min_effective": MEMORY_MIN_EFFECTIVE, "min_per_arm": MEMORY_MIN_PER_ARM,
            "shrinkage": MEMORY_SHRINKAGE, "exposure_stages": stages,
            "randomized_items": len(effects), "truncated": len(effects) > 50,
            "items": sorted(effects.values(), key=lambda row: (not row["eligible"], row["item_id"]))[:50]}


def summary(runtime, project):
    now = time.time()
    store, identifier = runtime.store, project["id"]
    assets = store.one("SELECT (SELECT count(*) FROM project_knowledge WHERE project=? AND status='confirmed') "
                       "AS knowledge,(SELECT count(*) FROM guardrail_assets WHERE project=? AND status='active') "
                       "AS guardrails", (identifier, identifier))
    windows = report(store, [now - 2 * WEEK, now - WEEK, now], identifier)["windows"]
    priorities, counts = _priorities(store, identifier)
    from .hypothesis_search import store_selection_regret
    statuses = {row["frontier_status"]: row["n"] for row in store.query(
        "SELECT frontier_status,count(*) AS n FROM pareto_policies WHERE project=? AND kind='solver' "
        "GROUP BY frontier_status", (identifier,))}
    return {"status": {"name": project["name"], "paused": bool(project["paused"]),
                       "archived": bool(store.setting("project-archived:" + identifier))},
            "track": _track(store, identifier), "priorities": priorities, "priority_counts": counts,
            "learning": _weekly(store, identifier, now - WEEK, now),
            "maintenance": windows[-1]["maintenance"],
            "trend": [{k: w[k] for k in ("start", "end", "maintenance")} for w in windows],
            "memory_utility": _memory_summary(store, identifier),
            "routing_decisions": _routing_decisions(store, identifier),
            "difficulty_observations": _difficulty_observations(store, identifier),
            "selection_regret": store_selection_regret(store, identifier),
            "policy_evolution": {"solver_candidates": sum(statuses.values()), "by_status": statuses},
            "sleep_consolidation": _sleep_brief(store, identifier),
            "cross_model_assets": assets, "inspector": _inspector(runtime, identifier)}


def learning(store, project):
    drafts = store.query("SELECT id,branch,category,commit_sha,paths_json,rule,reason,validation_gap,status,"
                         "knowledge_id,decided_by,created,updated FROM learning_candidates WHERE project=? "
                         "ORDER BY status='pending' DESC,updated DESC,id", (project,))
    facts = store.query("SELECT id,branch,kind,title,content,scope_json,risk_level,status,hit_count,proven_count,"
                        "supersedes,last_verified_at,created,updated FROM project_knowledge WHERE project=? "
                        "ORDER BY updated DESC,id", (project,))
    guards = store.query("SELECT id,knowledge_id,name,kind,tier,true_catches,false_positives,status,confirmed_by,"
                         "created,updated,evidence_json FROM guardrail_assets WHERE project=? ORDER BY updated DESC,id",
                         (project,))
    for row in drafts:
        try:
            paths = json.loads(row.pop("paths_json"))
        except (TypeError, ValueError):
            paths = None
        row["paths"] = paths if isinstance(paths, list) else None
    for row in facts:
        row["scope"] = decode_object(row.pop("scope_json"))
    for row in guards:
        evidence = decode_object(row.pop("evidence_json"))
        row["requested_tier"] = evidence.get("requested_tier")
        row["proposed_by"] = evidence.get("proposed_by")
        row["retirement"] = evidence.get("retirement")
        replay = evidence.get("replay")
        row["replay"] = _replay_summary(replay) if isinstance(replay, dict) else None
    return {"learning_candidates": drafts, "project_knowledge": facts,
            "guardrail_assets": guards, "shadow": _recent_shadow(store, project)}


def lineage(store, project):
    nodes, edges = {}, []

    def node(key, kind, state, **data):
        nodes[key] = {"id": key, "kind": kind, "state": state, **data}
        return key

    def link(source, target, kind):
        if source in nodes and target in nodes:
            edges.append({"source": source, "target": target, "kind": kind})

    def origin(target, sha, task=None):
        if full_sha(sha):
            link(node("commit:" + sha, "commit", "recorded", commit_sha=sha), target, "source_commit")
        if task:
            link(node("task:" + task, "task", "recorded", task_id=task), target, "source_task")

    for row in store.query("SELECT id,rule,commit_sha,status,decided_by FROM learning_candidates "
                           "WHERE project=? ORDER BY created,id", (project,)):
        draft = node("draft:" + row.pop("id"), "learning_candidate", "recorded", **row)
        origin(draft, row["commit_sha"])
    for row in store.query("SELECT id,kind AS knowledge_kind,title,content,status,branch FROM project_knowledge "
                           "WHERE project=? ORDER BY created,id", (project,)):
        node("knowledge:" + row.pop("id"), "knowledge", "recorded", **row)
    for row in store.query("SELECT id,knowledge_id,name,tier,status FROM guardrail_assets WHERE project=? ORDER BY id",
                           (project,)):
        guard = node("guard:" + row.pop("id"), "guardrail", "recorded", **row)
        link("knowledge:" + row["knowledge_id"], guard, "compiled_guardrail")
    for row in store.stream("SELECT * FROM knowledge_events WHERE project=? ORDER BY seq", (project,)):
        fact = "knowledge:" + row["knowledge_id"]
        proof = decode_object(row["evidence_json"])
        kind = row["kind"]
        if kind == "prevented_regression" and proof.get("source") != "production":
            kind = "guardrail_reviewed"
        if fact not in nodes or kind == "injected":  # paired with hit at the same prompt
            continue
        if kind == "recorded":
            link("draft:" + str(proof.get("candidate")), fact, "recorded")
            nodes[fact].update(task_id=row["task_id"], commit_sha=row["commit_sha"], run_id=row["run_id"])
            origin(fact, row["commit_sha"], row["task_id"])
            continue
        state = ("proven" if kind == "prevented_regression" else
                 "used" if kind in ("hit", "guardrail_hit") else
                 "confirmed" if kind in ("confirmed", "reverified") else "recorded")
        guard = "guard:" + str(proof.get("asset"))
        event = node("event:" + str(row["seq"]), kind, state, created=row["created"], task_id=row["task_id"],
                     commit_sha=row["commit_sha"], run_id=row["run_id"],
                     evidence={key: proof[key] for key in ("asset", "stage", "confirmed_by", "reviewer", "reason",
                               "hit_seq", "tier", "confirmed", "candidate", "edited_fields", "source") if key in proof})
        link(guard if guard in nodes else fact, event, kind)
        if kind in ("hit", "guardrail_hit") and row["task_id"]:
            link(event, node("task:" + row["task_id"], "task", "recorded", task_id=row["task_id"]), "used_in")
        if kind in ("prevented_regression", "guardrail_reviewed"):
            link("event:" + str(proof.get("hit_seq")), event,
                 "blocked" if kind == "prevented_regression" else "adjudicated")
        for item in (fact, guard):
            if item in nodes and STATES.index(nodes[item]["state"]) < STATES.index(state):
                nodes[item]["state"] = state
    counts = Counter(n["state"] for n in nodes.values() if n["kind"] in ("knowledge", "learning_candidate", "guardrail"))
    policies = store.query("SELECT id,parent_id,kind,frontier_status,evaluation_status,rollback_parent,"
                           "rollback_restored,created,updated,metrics_json "
                           "FROM pareto_policies WHERE project=? ORDER BY created,id", (project,))
    for row in policies:
        status = row["frontier_status"]
        row["production_status"] = ("rolled_back" if row["rollback_restored"] is not None else
                                    status if status in ("stable", "retired") else "inactive")
        row["restored_parent"] = row["rollback_parent"] if row.pop("rollback_restored") else None
        metrics = decode_object(row.pop("metrics_json"))
        row["metrics"] = {k: metrics.get(k) for k in ("quality", "cost", "latency", "quietness", "samples",
                          "price_coverage", "tokens", "latency_p50", "inconclusive_rate", "delayed_regressions")}
        node("policy:" + row["id"], "pareto_policy", "recorded", title=row["kind"] + " · " + row["id"],
             evidence=row["metrics"], **{key: row[key] for key in (
                 "frontier_status", "evaluation_status", "production_status", "created",
                 "parent_id", "rollback_parent", "restored_parent")})
    for row in policies:
        if row["parent_id"]:
            link("policy:" + row["parent_id"], "policy:" + row["id"], "policy_parent")
        if row["restored_parent"]:
            link("policy:" + row["id"], "policy:" + row["restored_parent"], "policy_rollback")
    diagnoses = store.query("SELECT id,run_id,task_family,earliest_divergence_stage,failure_fingerprint,hypothesis,"
                            "simple_baseline_json,verification_plan,status,created FROM trace_diagnoses "
                            "WHERE project=? ORDER BY created DESC,rowid DESC LIMIT 20", (project,))
    for row in diagnoses:
        row["simple_baseline"] = decode_object(row.pop("simple_baseline_json"))
    return {"nodes": list(nodes.values()), "edges": edges, "summary": {k: counts[k] for k in STATES},
            "pareto_policies": policies, "trace_diagnoses": diagnoses, "ledgers": ledgers(store, project)}


def repo_map(store, project):
    repository, identifier = project["path"], project["id"]
    layers = ("git_activity", "confirmed_defects", "knowledge", "guardrails")
    files = defaultdict(Counter)

    def mark(path, layer=None, number=1):
        try:
            _path(path)
        except (ValueError, TypeError):
            return
        counts = files[path]
        if layer:
            counts[layer] += number

    head = None
    try:
        head = git(repository, "--no-replace-objects", "rev-parse", "--verify", "HEAD", local_only=True, timeout=5)
        if not full_sha(head):
            raise ValueError("No local head")
        tree = git(repository, "--no-replace-objects", "ls-tree", "-r", "--name-only", "-z", head,
                   local_only=True, timeout=5)
        for path in tree.split("\0"):
            mark(path)
        activity = git(repository, "--no-replace-objects", "log", "--max-count=50", "--format=", "--no-show-signature",
                       "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", head, "--",
                       local_only=True, timeout=5)
        for path in activity.split("\0"):
            mark(path, "git_activity")
    except (OSError, ValueError, RuntimeError):
        head = None
    for row in store.stream("SELECT k.scope_json,count(g.id) AS checks FROM project_knowledge k "
                            "LEFT JOIN guardrail_assets g ON k.project=g.project AND g.knowledge_id=k.id "
                            "AND g.status='active' WHERE k.project=? AND k.status='confirmed' GROUP BY k.id", (identifier,)):
        paths = decode_object(row["scope_json"]).get("paths")
        for path in paths if isinstance(paths, list) else []:
            mark(path, "knowledge")
            mark(path, "guardrails", row["checks"])
    failures = defaultdict(set)
    for row in store.stream("SELECT r.task,r.result,t.evidence FROM runs r JOIN tasks t ON t.project=r.project "
                            "AND t.id=r.task WHERE r.project=? AND r.state='failed' AND t.source NOT LIKE 'system_%'",
                            (identifier,)):
        evidence = decode_evidence(row["result"])
        if evidence.get("failure", {}).get("code") in ("provider", "credentials", "environment"):
            continue
        paths = evidence.get("files") or [a.get("path") for a in evidence_anchors(row["evidence"])]
        for path in paths if isinstance(paths, list) else []:
            if isinstance(path, str):
                failures[path].add(row["task"])
    for path, tasks in failures.items():
        mark(path, "confirmed_defects", len(tasks))
    groups = defaultdict(list)
    totals = Counter()
    for path, counts in sorted(files.items()):
        module = path.split("/", 1)[0] if "/" in path else "."
        groups[module].append({"path": path, "layers": {k: counts[k] for k in layers}})
        totals.update(counts)
    modules = [{"module": name, "files": children,
                "layers": {k: sum(child["layers"][k] for child in children) for k in layers}}
               for name, children in sorted(groups.items())]
    return {"repository_sha": head, "modules": modules, "git_commit_limit": 50,
            "layers": {k: {"available": bool(totals[k]), "count": totals[k],
                           "reason": None if totals[k] else "git_unavailable" if k == "git_activity" and not head
                           else "no_path_evidence"} for k in layers}}


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value):
        raise ValueError("Invalid identifier")
    return value


def read(runtime, view, params):
    if set(params) != {"project"} or len(params["project"]) != 1:
        raise ValueError("One project required")
    identifier = _identifier(params["project"][0])
    store = runtime.store
    with store.snapshot():
        project = runtime.project(identifier)
        if view == "summary":
            data = summary(runtime, project)
        elif view == "lineage":
            data = lineage(store, identifier)
        elif view == "repo-map":
            data = repo_map(store, project)
        elif view == "learning":
            data = learning(store, identifier)
        else:
            raise ValueError("Unknown view")
    return {"project": identifier, **data}


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate fields")
    return result


def _replay_summary(report):
    return {k: report.get(k) for k in ("digest", "mistakes", "detected", "correct", "exceptions",
                                       "false_positives", "exception_failures", "detection_rate",
                                       "false_positive_rate", "spec", "history")}


def write(runtime, action, body):
    """Only called by the authenticated console after Origin and CSRF checks."""
    fields = {"learning/decide": {"decision", "edits", "supersedes"},
              "knowledge/revoke": {"reason"},
              **{key: set(schema["properties"]) for key, schema in GUARDRAIL_REQUESTS.items()}}
    if (action not in fields or set(body) - {"project", "id", "source"} - fields[action]
            or body.get("source") != CONSOLE):
        raise ValueError("Invalid fields or console source")
    project, identifier = _identifier(body["project"]), _identifier(body["id"])
    runtime.require_active_project(project)
    if action == "learning/decide":
        decision = {"confirm": "confirmed", "dismiss": "ignored"}[body["decision"]]
        if decision == "ignored" and ("edits" in body or "supersedes" in body):
            raise ValueError("Cannot edit an ignored draft")
        if "edits" in body and not isinstance(body["edits"], dict):
            raise ValueError("Expected edited fields")
        supersedes = _identifier(body["supersedes"]) if "supersedes" in body else None
        try:
            knowledge_id = decide_candidate(runtime.store, project, identifier, decision=decision, reviewer=CONSOLE,
                                            supersedes=supersedes, edits=body.get("edits"))
        except (OSError, RuntimeError) as exc:
            raise ValueError("Cannot verify the reviewed commit") from exc
        return {"id": identifier, "status": decision, "knowledge_id": knowledge_id}
    if action == "knowledge/revoke":
        reason = body["reason"]
        if not isinstance(reason, str) or not 1 <= len(reason) <= 2000 or "\0" in reason:
            raise ValueError("Invalid reason")
        runtime.knowledge.revoke(project, identifier, reason, reviewer=CONSOLE)
        return {"id": identifier, "status": "revoked"}

    if action == "guardrails/compile":
        tier = body.get("tier", "observe")
        asset = runtime.guardrails.compile(project, identifier, body["name"], body["kind"],
                                           proposed_by=CONSOLE, tier=tier)
        return {"id": asset, "knowledge_id": identifier, "tier": "observe", "requested_tier": tier}
    if action == "guardrails/replay":
        report = runtime.guardrails.replay(project, identifier, body["mistakes"], body["correct"], body["exceptions"])
        return {"id": identifier, "replay": _replay_summary(report)}
    if action == "guardrails/retire":
        runtime.guardrails.retire(project, identifier, body["reason"], reviewer=CONSOLE)
        return {"id": identifier, "status": "retired"}

    def verify(owner, asset, digest, receipt):
        if (owner, asset, digest) == (project, identifier, receipt):
            return {"type": "human", "id": CONSOLE}

    tier, digest = body["tier"], body.get("replay_digest")
    if (tier not in ("advise", "enforce") or tier == "advise" and ("replay_digest" in body or "approval_receipt" in body)
            or tier == "enforce" and (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest))):
        raise ValueError("A matching replay digest is required for enforcement")
    if "approval_receipt" in body:
        receipt = body["approval_receipt"]
        if not isinstance(receipt, str) or not receipt.strip() or len(receipt) > 4096:
            raise ValueError("Independent human confirmation required")
        engine = runtime.guardrails
    else:
        # A console digest attests only the console identity. A console-proposed
        # asset needs a separate, host-verified human receipt.
        engine, receipt = Guardrails(runtime.store, verify), digest
    engine.promote(project, identifier, tier, receipt=receipt, source=CONSOLE, replay_digest=digest)
    return {"id": identifier, "tier": tier}
