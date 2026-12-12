"""Describe fixed task-creation cohorts using evidence in an offline snapshot."""
from collections import Counter, defaultdict
from itertools import groupby
import json
import math

from .maintenance_evidence import full_sha
from .store import decode_evidence, decode_object
from .task_feedback import RATINGS, recorded_rating
from .telemetry import delivery_sha
from .usage_report import HISTORY_CALL_COLUMNS, HISTORY_FINAL_STATES, _history_cost


MAX_UNIX_SECONDS = 4102444800


def _in_window(at, start, end):
    return type(at) in (int, float) and start <= at < end


def _merge_time(state, evidence, started, cutoff, *, external=False):
    if external:
        eligible = (state in ('merged', 'reverted', 'unverified_merge')
                    and evidence.get('delivery_status') in ('merged', 'unverified_merge')
                    and evidence.get('includes_external_changes') is True
                    and evidence.get('remote_merged') is True and evidence.get('merge_target_verified') is True)
    else:
        # Legacy direct receipts predate explicit attribution. A stale head
        # recorded by the old close path is ambiguous and cannot prove adoption.
        stale = evidence.get('delivery_stale')
        ambiguous = isinstance(stale, dict) and stale.get('cause') == 'head'
        eligible = (state in ('merged', 'reverted') and evidence.get('delivery_status') == 'merged'
                    and evidence.get('merged_verified_candidate', not ambiguous) is True
                    and evidence.get('includes_external_changes', False) is False)
    if not eligible or not delivery_sha(evidence):
        return 'missing_receipt', None, None
    actual = evidence.get('github_merged_at')
    if _in_window(actual, started, math.inf) and actual <= MAX_UNIX_SECONDS:
        return ('github', actual, actual) if actual < cutoff else ('after_cutoff', None, None)
    observed = evidence.get('merged_at')
    if _in_window(observed, started, cutoff):
        # The poll establishes an upper bound on the merge time.
        return 'local_observation', started, observed
    return 'uncertain', None, None


ATTRIBUTIONS = ("direct_merge", "modified_merge", "human_takeover", "rejected", "reverted", "unknown")


def _read(db, sql, args=()):
    # Support both a standalone offline snapshot and the dashboard's shared read transaction.
    return db.stream(sql, args) if hasattr(db, "stream") else db.execute(sql, args)


def delivery_attribution(state, evidence):
    """Final observed head takes precedence over an earlier sticky takeover flag."""
    status = evidence.get("delivery_status")
    if state in ("pr_closed", "rejected") or status in ("closed", "rejected"):
        return "unknown" if evidence.get("remote_merged") else "rejected"
    if state == "pr_open" and (status == "human_takeover" or evidence.get("human_takeover") is True):
        return "unknown" if evidence.get("remote_merged") else "human_takeover"
    versions = evidence.get("pr_versions", {})
    if (not isinstance(versions, dict) or not delivery_sha(evidence)
            or state not in ("merged", "unverified_merge", "reverted")
            or status not in ("merged", "unverified_merge")
            or evidence.get("remote_merged", True) is not True
            or evidence.get("merge_target_verified", True) is not True
            or versions and versions.get("merge_sha") != delivery_sha(evidence)):
        return "unknown"
    if state == "reverted" and versions.get("post_merge_outcome") == "reverted":
        return "reverted"
    if evidence.get("includes_external_changes") is True:
        head = versions.get("external_head_sha")
        heads = versions.get("external_heads", [])
        if (evidence.get("remote_merged") is True and evidence.get("merge_target_verified") is True
                and evidence.get("merged_verified_candidate") is False
                and evidence.get("merged_initial_candidate") is not True and full_sha(head)
                and head not in (versions.get("initial_candidate_sha"), versions.get("agent_revised_sha"))
                and isinstance(heads, list) and (not heads or heads[-1] == head)):
            return "modified_merge"
    elif (state in ("merged", "reverted") and status == "merged"
          and evidence.get("includes_external_changes", False) is False
          and evidence.get("merged_verified_candidate") is True
          and evidence.get("merged_initial_candidate", not versions.get("agent_revised_sha")) is True
          and (not versions or full_sha(versions.get("initial_candidate_sha")))):
        return "direct_merge"
    return "unknown"


def _passed(evidence):
    return (evidence.get("evaluation", {}).get("decision") == "pass"
            and evidence.get("review", {}).get("decision") == "pass")


def _events(db, cohort, args, end):
    ratings = {}
    implementation = defaultdict(set)
    passed = set()
    rows = _read(db,
        cohort + "SELECT t.id AS task,t.created AS task_created,r.id AS run,r.started,r.ended,"
        "e.kind,e.data,e.created FROM cohort t JOIN runs r ON r.task=t.id AND r.project=t.project "
        "JOIN events e ON e.run=r.id AND e.project=t.project WHERE e.created<? AND "
        "e.kind IN ('value_feedback','stage_started','awaiting_approval') ORDER BY e.created,e.seq", (*args, end))
    for row in rows:
        data = decode_object(row['data'])
        if row['kind'] == 'value_feedback':
            if (_in_window(row['ended'], row['task_created'], end) and row['ended'] <= row['created']
                    and data.get('task') == row['task']):
                # A deletion or invalid replacement supersedes the earlier rating.
                ratings[row['run']] = recorded_rating(data)
        elif row["kind"] == "awaiting_approval":
            if (_in_window(row["started"], row["task_created"], end) and row["started"] <= row["created"]
                    and _passed(decode_evidence(row["data"]))):
                passed.add(row["run"])
        elif (data.get('stage') == 'implementation' and _in_window(row['started'], row['task_created'], end)
              and row['started'] <= row['created'] and (row['ended'] is None or row['created'] <= row['ended'])):
            implementation[row['task']].add(row['run'])
    return ratings, implementation, passed


def _window_groups(db, start, end, project):
    cohort = 'WITH cohort AS (SELECT id,project,source,state,created,updated FROM tasks WHERE created>=? AND created<?'
    args = (start, end)
    if project is not None:
        cohort += ' AND project=?'
        args += (project,)
    cohort += ') '
    ratings, implementation, accepted = _events(db, cohort, args, end)
    # SQLite otherwise picks project_runs for every task in a single-project cohort.
    # Unary + excludes that index term without requiring named indexes in offline copies.
    rows = _read(db, cohort + 'SELECT t.id AS task,t.project,t.source,t.state,t.created,t.updated,'
                      'r.id AS run,r.state AS run_state,r.started,r.ended,r.result,r.calls AS recorded_calls,'
                      + HISTORY_CALL_COLUMNS +
                      ' FROM cohort t LEFT JOIN runs r ON r.task=t.id AND +r.project=t.project '
                      'LEFT JOIN calls c ON c.run=r.id AND +c.project=t.project ORDER BY t.id,r.started,r.id,c.id', args)
    groups = defaultdict(Counter)
    reverts = []
    revert_outcomes = {}
    for task, task_rows in groupby(rows, key=lambda row: row['task']):
        costs, cost_issues, merge_sources = [], set(), set()
        attempts, passes, outcomes = [], set(), []
        latest_rating = None
        revised = False
        rated = helpful = active_at_cutoff = has_run = external_adoption = False
        for run, run_rows in groupby(task_rows, key=lambda row: row['run']):
            records = list(run_rows)
            first = records[0]
            key = (first['project'], first['source'])
            bucket = groups[key]
            if run is None or not _in_window(first['started'], first['created'], end):
                # A later run belongs beyond the cutoff. An undated run cannot be placed.
                if run is not None and not _in_window(first['started'], end, math.inf):
                    cost_issues.add('missing_call_evidence')
                continue
            has_run = True
            finished = _in_window(first['ended'], first['started'], end)
            active_at_cutoff |= not finished
            if finished:
                bucket['finished_runs'] += 1
                if rating := ratings.get(run):
                    latest_rating = rating
                    bucket['rated_runs'] += 1
                    bucket[rating] += 1
                    rated = True
                    helpful |= rating == 'helpful'
            evidence = decode_evidence(first["result"])
            state = first["run_state"]
            versions = evidence.get("pr_versions")
            if finished and isinstance(versions, dict) and _in_window(first["updated"], first["created"], end):
                revised |= full_sha(versions.get("agent_revised_sha"))
            if ((finished and _passed(evidence)) or
                    (run in accepted and not any(k in evidence for k in ("evaluation", "review", "evidence_error")))):
                passes.add(run)
            outcome = delivery_attribution(state, evidence)
            if outcome in ("human_takeover", "rejected") and not _in_window(first["updated"], first["created"], end):
                outcome = "unknown"
            # A GitHub merge can precede both the poll and the recorded run end.
            if first['run_state'] in ('merged', 'reverted', 'unverified_merge'):
                observed = None
                if evidence.get('includes_external_changes') is True:
                    _, _, observed = _merge_time(first['run_state'], evidence, first['started'], end, external=True)
                    external_adoption |= observed is not None
                source, earliest, latest = _merge_time(first['run_state'], evidence, first['started'], end)
                merge_sources.add(source)
                if latest is None and observed is None:
                    outcome = "unknown"
                elif outcome == "reverted" and not _in_window(first["updated"], first["created"], end):
                    outcome = "unknown"
                if latest is not None and first['run_state'] == 'reverted' and isinstance(evidence.get('reverted_by'), str):
                    reverts.append((evidence['reverted_by'], task, key, source, earliest, latest))
                    revert_outcomes[task] = None
            if (run in implementation[task] or run in passes or finished and evidence.get("evaluation")
                    or outcome in ("direct_merge", "modified_merge", "human_takeover", "reverted")
                    or any(c["role"] == "implementation" and _in_window(c["call_created"], first["started"], end)
                           for c in records)):
                attempts.append(run)
            outcomes.append(outcome)
            calls = [row for row in records if row['call'] is not None]
            if not calls or (first['recorded_calls'] or 0) > len(calls):
                cost_issues.add('missing_call_evidence')
            for call in calls:
                at = call['call_created']
                if not _in_window(at, first['started'], end):
                    if not _in_window(at, end, math.inf):
                        cost_issues.add('missing_call_evidence')
                    continue
                _, cost, _, issue = _history_cost(dict(call))
                bucket['recorded_calls'] += 1
                if issue:
                    bucket[issue + '_calls'] += 1
                    cost_issues.add(issue)
                else:
                    bucket['priced_calls'] += 1
                    costs.append(cost)
        outcome = next((v for v in reversed(outcomes) if v in ("direct_merge", "modified_merge", "reverted")),
                       outcomes[-1] if outcomes else "unknown")
        if (outcome == "unknown" and first["state"] in ("rejected", "pr_closed")
                and _in_window(first["updated"], first["created"], end)):
            outcome = "rejected"
        bucket[outcome] += 1
        if task in revert_outcomes:
            revert_outcomes[task] = outcome
        bucket["executed"] += bool(attempts)
        bucket["first_pass"] += bool(attempts and attempts[0] in passes)
        bucket["reworked"] += len(attempts) > 1 or revised or outcome == "modified_merge"
        bucket["deferred"] += first["state"] == "deferred" and _in_window(first["updated"], first["created"], end)
        bucket["filtered"] += outcome == "rejected" and not attempts
        if latest_rating:
            bucket["task_" + latest_rating] += 1
        bucket['tasks'] += 1
        if active_at_cutoff:
            state = 'unfinished_tasks'
        elif _in_window(first['updated'], first['created'], end) and first['state']:
            state = 'terminal_tasks' if first['state'] in HISTORY_FINAL_STATES else 'unfinished_tasks'
        else:
            state = 'unknown_state_tasks'
        bucket[state] += 1
        bucket['rated_tasks'] += rated
        bucket['helpful_tasks'] += helpful
        if 'github' in merge_sources:
            bucket['adoption_github_tasks'] += 1
        elif 'local_observation' in merge_sources:
            bucket['adoption_local_observation_tasks'] += 1
        elif external_adoption:
            bucket['external_takeover_tasks'] += 1
        elif 'uncertain' in merge_sources:
            bucket['adoption_uncertain_tasks'] += 1
        elif 'after_cutoff' in merge_sources:
            bucket['adoption_after_cutoff_receipt_tasks'] += 1
        bucket['rework_tasks'] += len(implementation[task]) > 1
        if not has_run:
            cost_issues.add('missing_call_evidence')
        bucket['incomplete_cost_tasks'] += bool(cost_issues) or active_at_cutoff
        for issue in cost_issues:
            bucket[issue + '_tasks'] += 1
        bucket['known_cost_usd'] += math.fsum(costs)

    if reverts:
        # Resolve linked rollback receipts independently of their task-creation window.
        receipts = {row['id']: row for row in _read(db,
            "SELECT r.id,r.task,r.project,r.state,r.started,r.result,t.created "
            "FROM json_each(?) ids JOIN runs r ON r.id=ids.value "
            "JOIN tasks t ON t.id=r.task AND t.project=r.project WHERE t.source='rollback'",
            (json.dumps(sorted({entry[0] for entry in reverts})),))}
        rollback_sources = defaultdict(set)
        for rollback_run, task, key, original_source, original_earliest, original_latest in reverts:
            rollback = receipts.get(rollback_run)
            if (rollback is None or rollback['task'] == task or rollback['project'] != key[0]
                    or not _in_window(rollback['started'], start, end)
                    or not _in_window(rollback['created'], 0, end) or rollback['created'] > rollback['started']):
                continue
            source, earliest, latest = _merge_time(rollback['state'], decode_evidence(rollback['result']),
                                                   rollback['started'], end)
            sources = rollback_sources[key, task]
            if earliest is not None and original_latest <= earliest:
                sources.add('github' if source == original_source == 'github' else 'local_observation')
            elif source == 'uncertain' or (latest is not None and original_earliest <= latest):
                sources.add('uncertain')
        for (key, task), sources in rollback_sources.items():
            if sources.intersection(("github", "local_observation")):
                # Old delivery receipts may have a verified rollback link but no pr_versions field.
                groups[key][revert_outcomes[task]] -= 1
                groups[key]["reverted"] += 1
            if 'github' in sources:
                groups[key]['rollback_github_tasks'] += 1
            elif 'local_observation' in sources:
                groups[key]['rollback_local_observation_tasks'] += 1
            elif 'uncertain' in sources:
                groups[key]['rollback_uncertain_tasks'] += 1
    metrics = _maintenance_metrics(db, groups, cohort, args, project, end)
    return ([_group_result(key, bucket) for key, bucket in sorted(groups.items(), key=lambda item: repr(item[0]))],
            metrics)


def _maintenance_metrics(db, groups, cohort, args, project, end):
    totals, findings = Counter(), Counter()
    for (_, source), bucket in groups.items():
        if source == "inspection":
            findings.update(bucket)
        if source != "rollback" and not (source or "").startswith("system_"):
            totals.update(bucket)
    tables = {row["name"] for row in _read(db, "SELECT name FROM sqlite_master WHERE type='table'")}
    duplicates = requeued = 0
    if "inspection_observations" in tables:
        for item in _read(db, cohort + "SELECT o.data FROM inspection_observations o JOIN cohort t ON t.id=o.task "
                          "WHERE t.source='inspection' AND o.observed>=t.created AND o.observed<?", (*args, end)):
            reason = decode_object(item["data"]).get("reason")
            duplicates += reason in ("retained", "manual_review_wait", "environment_wait")
            requeued += reason in ("rediscovered", "reported_recurrence")
    prevented = None
    if "knowledge_events" in tables:
        from .knowledge import PRODUCTION_STOP
        where = " AND project=?" if project is not None else ""
        prevented = next(iter(_read(db, "SELECT count(*) AS n FROM knowledge_events WHERE "
                                     + PRODUCTION_STOP + " AND created>=? AND created<?" + where, args)))["n"]
    adopted = totals["direct_merge"] + totals["modified_merge"]
    known = totals["known_cost_usd"] if totals["priced_calls"] else None
    issue = ("no_confirmed_adoption" if not adopted else "incomplete_call_costs"
             if known is None or totals["incomplete_cost_tasks"] else None)
    return {
        "attribution": {k: totals[k] for k in ATTRIBUTIONS},
        "first_pass": totals["first_pass"], "rework": totals["reworked"], "executed": totals["executed"],
        "confirmed_adoptions": adopted, "known_cost_usd": known,
        "usd_per_confirmed_adoption": None if issue else known / adopted, "cost_reason": issue,
        "prevented_regressions": prevented, "prevention_reason": "no_event_history" if prevented is None else None,
        "funnel": {"discovered": findings["tasks"] + duplicates + requeued, "deduplicated": duplicates,
                   "rediscovered": requeued, "unique_tasks": findings["tasks"], "deferred": findings["deferred"],
                   "filtered": findings["filtered"], "executed": findings["executed"],
                   "confirmed_adoptions": findings["direct_merge"] + findings["modified_merge"],
                   "false_positive": findings["task_false_positive"], "unnecessary": findings["task_unnecessary"]},
        "saved_hours": None, "intelligence_improvement_percent": None, "reason": "no_matched_human_control",
    }


def _group_result(key, bucket):
    tasks, runs = bucket['tasks'], bucket['finished_runs']
    adopted = bucket['adoption_github_tasks'] + bucket['adoption_local_observation_tasks']
    rolled_back = bucket['rollback_github_tasks'] + bucket['rollback_local_observation_tasks']
    known_usd = bucket['known_cost_usd'] if bucket['priced_calls'] else None
    per_adoption = (known_usd / adopted if known_usd is not None and adopted
                    and not bucket['incomplete_cost_tasks'] else None)
    return dict(
        project=key[0], source=key[1], tasks=tasks, attribution={k: bucket[k] for k in ATTRIBUTIONS},
        terminal_tasks=bucket['terminal_tasks'], unfinished_tasks=bucket['unfinished_tasks'],
        unknown_state_tasks=bucket['unknown_state_tasks'],
        feedback=dict(finished_runs=runs, rated_runs=bucket['rated_runs'],
                      missing_rating_runs=runs - bucket['rated_runs'], rated_tasks=bucket['rated_tasks'],
                      helpful_tasks=bucket['helpful_tasks'], missing_rating_tasks=tasks - bucket['rated_tasks'],
                      ratings={rating: bucket[rating] for rating in sorted(RATINGS)}),
        adoption=dict(confirmed_tasks=adopted, external_takeover_tasks=bucket['external_takeover_tasks'],
                      without_evidence_tasks=tasks - adopted - bucket['external_takeover_tasks'],
                      github_time_tasks=bucket['adoption_github_tasks'],
                      local_observation_tasks=bucket['adoption_local_observation_tasks'],
                      uncertain_time_tasks=bucket['adoption_uncertain_tasks'],
                      after_cutoff_receipt_tasks=bucket['adoption_after_cutoff_receipt_tasks']),
        rework=dict(confirmed_tasks=bucket['rework_tasks'],
                    without_evidence_tasks=tasks - bucket['rework_tasks']),
        rollback=dict(eligible_adopted_tasks=adopted, confirmed_tasks=rolled_back,
                      without_evidence_tasks=adopted - rolled_back,
                      github_time_tasks=bucket['rollback_github_tasks'],
                      local_observation_tasks=bucket['rollback_local_observation_tasks'],
                      uncertain_time_tasks=bucket['rollback_uncertain_tasks']),
        cost=dict(known_usd=known_usd, usd_per_confirmed_adoption=per_adoption,
                  recorded_calls=bucket['recorded_calls'], priced_calls=bucket['priced_calls'],
                  unknown_usage_calls=bucket['unknown_usage_calls'], unknown_price_calls=bucket['unknown_price_calls'],
                  fully_priced_tasks=tasks - bucket['incomplete_cost_tasks'],
                  incomplete_cost_tasks=bucket['incomplete_cost_tasks'],
                  unknown_usage_tasks=bucket['unknown_usage_tasks'], unknown_price_tasks=bucket['unknown_price_tasks'],
                  missing_call_evidence_tasks=bucket['missing_call_evidence_tasks']),
    )


def report(db, boundaries, project=None):
    if (len(boundaries) < 2 or any(not math.isfinite(at) or not 0 <= at <= MAX_UNIX_SECONDS for at in boundaries)
            or any(start >= end for start, end in zip(boundaries, boundaries[1:]))):
        raise ValueError('Task value boundaries must be finite, strictly increasing Unix seconds')
    windows = []
    for start, end in zip(boundaries, boundaries[1:]):
        groups, metrics = _window_groups(db, start, end, project)
        windows.append(dict(start=start, end=end, maintenance=metrics, observed_tasks=sum(row['tasks'] for row in groups), groups=groups))
    return dict(format=1, provenance='local_sqlite_snapshot', project=project, cohort='task_created',
                windows=windows, coverage='limited',
                limitations=['snapshot_continuity_unverified', 'mutable_task_state', 'merge_records_only',
                             'feedback_events_only', 'implementation_start_events_only',
                             'linked_merge_rollbacks_only', 'recorded_call_cost_estimates_only',
                             'call_usage_may_be_recorded_after_cutoff'])
