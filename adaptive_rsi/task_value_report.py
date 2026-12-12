"""Describe fixed task-creation cohorts using evidence in an offline snapshot."""
from collections import Counter, defaultdict
from itertools import groupby
import json
import math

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


def _events(db, cohort, args, end):
    ratings = {}
    implementation = defaultdict(set)
    rows = db.execute(
        cohort + "SELECT t.id AS task,t.created AS task_created,r.id AS run,r.started,r.ended,"
        "e.kind,e.data,e.created FROM cohort t JOIN runs r ON r.task=t.id AND r.project=t.project "
        "JOIN events e ON e.run=r.id AND e.project=t.project WHERE e.created<? AND "
        "e.kind IN ('value_feedback','stage_started') ORDER BY e.created,e.seq", (*args, end))
    for row in rows:
        data = decode_object(row['data'])
        if row['kind'] == 'value_feedback':
            if (_in_window(row['ended'], row['task_created'], end) and row['ended'] <= row['created']
                    and data.get('task') == row['task']):
                # A deletion or invalid replacement supersedes the earlier rating.
                ratings[row['run']] = recorded_rating(data)
        elif (data.get('stage') == 'implementation' and _in_window(row['started'], row['task_created'], end)
              and row['started'] <= row['created'] and (row['ended'] is None or row['created'] <= row['ended'])):
            implementation[row['task']].add(row['run'])
    return ratings, implementation


def _window_groups(db, start, end, project):
    cohort = 'WITH cohort AS (SELECT id,project,source,state,created,updated FROM tasks WHERE created>=? AND created<?'
    args = (start, end)
    if project is not None:
        cohort += ' AND project=?'
        args += (project,)
    cohort += ') '
    ratings, implementation = _events(db, cohort, args, end)
    rows = db.execute(cohort + 'SELECT t.id AS task,t.project,t.source,t.state,t.created,t.updated,'
                      'r.id AS run,r.state AS run_state,r.started,r.ended,r.result,r.calls AS recorded_calls,'
                      + HISTORY_CALL_COLUMNS +
                      ' FROM cohort t LEFT JOIN runs r ON r.task=t.id AND r.project=t.project '
                      'LEFT JOIN calls c ON c.run=r.id AND c.project=t.project ORDER BY t.id,r.id,c.id', args)
    groups = defaultdict(Counter)
    reverts = []
    for task, task_rows in groupby(rows, key=lambda row: row['task']):
        costs, cost_issues, merge_sources = [], set(), set()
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
                    bucket['rated_runs'] += 1
                    bucket[rating] += 1
                    rated = True
                    helpful |= rating == 'helpful'
            # A GitHub merge can precede both the poll and the recorded run end.
            if first['run_state'] in ('merged', 'reverted', 'unverified_merge'):
                evidence = decode_evidence(first['result'])
                if evidence.get('includes_external_changes') is True:
                    _, _, observed = _merge_time(first['run_state'], evidence, first['started'], end, external=True)
                    external_adoption |= observed is not None
                source, earliest, latest = _merge_time(first['run_state'], evidence, first['started'], end)
                merge_sources.add(source)
                if latest is not None and first['run_state'] == 'reverted' and isinstance(evidence.get('reverted_by'), str):
                    reverts.append((evidence['reverted_by'], task, key, source, earliest, latest))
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
        receipts = {row['id']: row for row in db.execute(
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
        for (key, _), sources in rollback_sources.items():
            if 'github' in sources:
                groups[key]['rollback_github_tasks'] += 1
            elif 'local_observation' in sources:
                groups[key]['rollback_local_observation_tasks'] += 1
            elif 'uncertain' in sources:
                groups[key]['rollback_uncertain_tasks'] += 1
    return [_group_result(key, bucket) for key, bucket in sorted(groups.items(), key=lambda item: repr(item[0]))]


def _group_result(key, bucket):
    tasks, runs = bucket['tasks'], bucket['finished_runs']
    adopted = bucket['adoption_github_tasks'] + bucket['adoption_local_observation_tasks']
    rolled_back = bucket['rollback_github_tasks'] + bucket['rollback_local_observation_tasks']
    known_usd = bucket['known_cost_usd'] if bucket['priced_calls'] else None
    per_adoption = (known_usd / adopted if known_usd is not None and adopted
                    and not bucket['incomplete_cost_tasks'] else None)
    return dict(
        project=key[0], source=key[1], tasks=tasks,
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
        groups = _window_groups(db, start, end, project)
        windows.append(dict(start=start, end=end, observed_tasks=sum(row['tasks'] for row in groups), groups=groups))
    return dict(format=1, provenance='local_sqlite_snapshot', project=project, cohort='task_created',
                windows=windows, coverage='limited',
                limitations=['snapshot_continuity_unverified', 'mutable_task_state', 'merge_records_only',
                             'feedback_events_only', 'implementation_start_events_only',
                             'linked_merge_rollbacks_only', 'recorded_call_cost_estimates_only',
                             'call_usage_may_be_recorded_after_cutoff'])
