import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from adaptive_rsi.queue_replay import evaluate
from adaptive_rsi.store import Store, encode
from adaptive_rsi.task_value_report import report as task_value_report
from adaptive_rsi.usage_report import policy_history
from scripts.benchmark_history import main, read_policy_history


TRACE = Path(__file__).with_name('fixtures') / 'policy_queue_trace.json'


class PolicyEvaluationTest(unittest.TestCase):
    def test_queue_cli_replays_isolation_aging_and_urgent_budget(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['--policy-replay', str(TRACE), '--workers', '1',
                                   '--old-after', '30', '--quota-window', '100']), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result['urgent_origins'], {'user': 2, 'system': 1, 'unknown': 1})
        baseline, isolated, aging, urgent = (result['scenarios'][name] for name in
                                            ('baseline', 'isolated_planning', 'old_task_opportunity',
                                             'cross_project_user_urgency'))
        self.assertEqual(isolated['claim_seconds_saved'], 30)
        self.assertEqual(isolated['work_start_seconds_saved'], 45)
        self.assertEqual(isolated['stale_tasks'], 1)
        self.assertEqual(isolated['tasks']['stale']['rework_seconds'], 10)
        self.assertTrue(isolated['tasks']['fresh']['isolated_plan_used'])
        for scenario in result['scenarios'].values():
            entries = sorted(scenario['tasks'].values(), key=lambda row: row['claimed_at'])
            self.assertTrue(all(previous['finished_at'] <= following['claimed_at']
                                for previous, following in zip(entries, entries[1:])))
        self.assertEqual(aging['promotions'], 1)
        self.assertEqual(aging['tasks']['old']['promotion'], 'old_task_opportunity')
        old = aging['tasks']['old']
        self.assertEqual(old['claimable_wait_seconds'], old['claimed_at'] - old['ready_at'] - 5)
        self.assertLess(old['claimable_wait_seconds'], baseline['tasks']['old']['claimable_wait_seconds'])
        self.assertEqual(urgent['promotions'], 1)
        self.assertEqual(urgent['tasks']['user-one']['claim_seconds_saved'], 10)
        self.assertIsNone(urgent['tasks']['user-two']['promotion'])
        self.assertIsNone(urgent['tasks']['system']['promotion'])
        self.assertIsNone(urgent['tasks']['unknown']['promotion'])
        self.assertEqual(urgent['projects']['b']['ordinary_wait_delta_seconds'], 10)
        relaxed = evaluate(json.loads(TRACE.read_text()), workers=1, old_after=30, old_quota=2,
                           urgent_quota=2, quota_window=100)['scenarios']
        self.assertEqual(relaxed['old_task_opportunity']['promotions'], 2)
        self.assertEqual(relaxed['cross_project_user_urgency']['tasks']['user-two']['promotion'],
                         'cross_project_user_urgency')

    def test_writer_slots_are_exclusive_across_project_aliases(self):
        trace = {'format': 1, 'provenance': 'fixed_fixture',
                 'projects': {'a': {'repo': 'shared'}, 'b': {'repo': 'shared'}, 'c': {'repo': 'other'}},
                 'mainline_changes': {'shared': [], 'other': []},
                 'tasks': [dict(id=key, project=key, source='goal', created=1, ready_at=1,
                                plan_seconds=4, work_seconds=10) for key in ('a', 'b', 'c')]}
        baseline, isolation = (evaluate(trace)['scenarios'][name]
                               for name in ('baseline', 'isolated_planning'))
        original, candidate = baseline['tasks'], isolation['tasks']
        self.assertEqual(original['c']['claimed_at'], original['a']['claimed_at'])
        self.assertEqual(candidate['b']['claimed_at'], candidate['a']['finished_at'])
        self.assertLess(candidate['b']['plan_started'], candidate['a']['finished_at'])
        self.assertEqual(candidate['b']['work_start_seconds_saved'], 4)

    def test_disabled_quotas_and_missing_coverage(self):
        trace = json.loads(TRACE.read_text())
        scenarios = evaluate(trace, workers=1, old_quota=0, urgent_quota=0)['scenarios']
        base = scenarios['baseline']['tasks']
        for name in ('old_task_opportunity', 'cross_project_user_urgency'):
            self.assertEqual({key: row['claimed_at'] for key, row in base.items()},
                             {key: row['claimed_at'] for key, row in scenarios[name]['tasks'].items()})
        del trace['mainline_changes']['repo-a']
        with self.assertRaisesRegex(ValueError, 'mainline coverage'):
            evaluate(trace)

    def test_history_cli_keeps_cost_unknowns_and_quality_denominators(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = root / 'redacted.sqlite3'
            store = Store(root / 'state')
            try:
                with store.connect() as db:
                    self._seed_history(db)
                with store.connect() as db, contextlib.closing(sqlite3.connect(snapshot)) as copy:
                    db.backup(copy)
            finally:
                store.close()
            before = snapshot.read_bytes()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(['--policy-history', str(snapshot), '--start', '90', '--end', '200']), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(snapshot.read_bytes(), before)
            self.assertFalse(list(root.glob('redacted.sqlite3-*')))
            self.assertEqual(read_policy_history(snapshot, 190, 200)['automatic_task_cost']['status'],
                             'insufficient_samples')
            self.assertEqual(read_policy_history(snapshot, 90, 200, 'other')['stage_history']['groups'], [])
            Path(str(snapshot) + '-wal').touch()
            with self.assertRaisesRegex(ValueError, 'standalone'):
                read_policy_history(snapshot, 90, 200)
        history = report['stage_history']['groups']
        comparable = next(row for row in history if row['model'] == 'fixture' and row['effort'] == 'low' and
                          row['prices_usd_per_million']['mixed'] == 2)
        self.assertEqual(comparable['samples'], 11)
        self.assertEqual(comparable['distinct_tasks'], 10)
        self.assertEqual(comparable['unknown_usage_samples'], 1)
        self.assertEqual(comparable['quality'], {'observed_runs': 10, 'distinct_tasks': 9, 'passed_runs': 9,
                                                'missing_runs': 1, 'pass_fraction': 0.9, 'status': 'observed'})
        automatic = report['automatic_task_cost']
        groups = automatic['groups']
        priced = next(row for row in groups if row['routes'] and row['routes'][0]['effort'] == 'low' and
                      row['routes'][0]['prices_usd_per_million']['mixed'] == 2)
        self.assertEqual(priced['samples'], 10)
        self.assertEqual(priced['known_cost_samples'], 9)
        self.assertEqual(priced['cost_usd'], {'p25': 0.006, 'median': 0.01, 'p75': 0.014, 'samples': 9})
        self.assertEqual(priced['unknown_usage_samples'], 1)
        unknown_price = next(row for row in groups if row['routes'] and
                             row['routes'][0]['prices_usd_per_million']['mixed'] is None)
        self.assertEqual(unknown_price['unknown_price_samples'], 1)
        self.assertIsNone(unknown_price['cost_usd'])
        free = next(row for row in groups if row['routes'] and row['routes'][0]['prices_usd_per_million']['mixed'] == 0)
        self.assertEqual(free['known_cost_samples'], 1)
        self.assertIsNone(free['cost_usd'])
        self.assertIsNone(next(row for row in groups if not row['routes'])['cost_usd'])
        self.assertEqual(automatic['coverage'][0]['excluded_incomplete_or_window_boundary'], 1)

    def test_automatic_cost_includes_inconclusive_tasks_and_excludes_unfinished_tasks(self):
        # An inconclusive evolution task can follow an earlier failed, paid attempt.
        tasks = ([('completed', [('completed', 'completed', 1000)])] * 5 +
                 [('insufficient_evidence', [('failed', 'failed', 2000),
                                             ('insufficient_evidence', 'completed', 3000)])] * 3 +
                 [(state, [(run_state, 'completed', 100000)]) for state, run_state in
                  [('queued', 'failed'), ('waiting_budget', 'waiting_budget'), ('interrupted', 'interrupted')]])
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            try:
                with store.connect() as db:
                    db.execute("INSERT INTO projects VALUES ('p','Fixture','fixture','{}',1,90)")
                    for index, (state, attempts) in enumerate(tasks):
                        task = str(index)
                        db.execute("INSERT INTO tasks(id,project,source,state,created,updated) "
                                   "VALUES (?,'p','system_evolve',?,100,160)", (task, state))
                        for attempt, (run_state, call_state, tokens) in enumerate(attempts):
                            run = f'{task}-{attempt}'
                            start = 110 + 30 * attempt
                            db.execute("INSERT INTO runs(id,task,project,state,started,ended,calls) "
                                       "VALUES (?,?,'p',?,?,?,1)", (run, task, run_state, start, start + 20))
                            db.execute("INSERT INTO calls(id,run,project,state,created,role,provider,model,effort,"
                                       "unit,tokens,usage_known,unit_price) VALUES (?,?,'p',?,?,'planner','mock',"
                                       "'fixture','low','http_request',?,1,2)", (run, run, call_state, start + 10, tokens))
                    automatic = policy_history(db, 90, 200)['automatic_task_cost']
            finally:
                store.close()
        self.assertEqual(automatic['coverage'], [{
            'project': 'p', 'source': 'system_evolve', 'tasks_with_ended_attempt': 11,
            'eligible_tasks': 8, 'excluded_incomplete_or_window_boundary': 3, 'unknown_cost_tasks': 0,
        }])
        group, = automatic['groups']
        self.assertEqual(group['samples'], 8)
        self.assertEqual(group['known_cost_samples'], 8)
        self.assertEqual(group['priced_calls_by_basis'], {'mixed': 11})
        self.assertEqual(group['cost_usd'], {'p25': 0.002, 'median': 0.002, 'p75': 0.01, 'samples': 8})

    def test_task_value_uses_fixed_cohorts_and_only_confirmed_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = root / 'redacted.sqlite3'
            store = Store(root / 'state')
            try:
                with store.connect() as db:
                    self._seed_task_value(db)
                with store.connect() as db, contextlib.closing(sqlite3.connect(snapshot)) as copy:
                    db.backup(copy)
            finally:
                store.close()
            before = snapshot.read_bytes()
            args = ['--task-value', str(snapshot), '--boundaries', '100', '200', '300', '400']
            output_path = root / 'value.json'
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main([*args, '--output', str(output_path)]), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(json.loads(output_path.read_text()), report)
            self.assertEqual(snapshot.read_bytes(), before)
            self.assertFalse(list(root.glob('redacted.sqlite3-*')))
            with contextlib.redirect_stderr(io.StringIO()):
                for invalid in (['100'], ['100', '200', '200'], ['100', 'NaN'], ['200', '100']):
                    with self.assertRaises(SystemExit):
                        main(['--task-value', str(snapshot), '--boundaries', *invalid])
                for invalid_output in (snapshot, Path(str(snapshot) + '-wal'), output_path):
                    with self.assertRaises(SystemExit):
                        main([*args, '--output', str(invalid_output)])
                Path(str(snapshot) + '-shm').touch()
                with self.assertRaises(SystemExit):
                    main(args)
            Path(str(snapshot) + '-shm').unlink()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                main([*args, '--project', 'q'])
            self.assertEqual([w['observed_tasks'] for w in json.loads(output.getvalue())['windows']], [1, 0, 0])

        self.assertEqual(report['coverage'], 'limited')
        first, second, empty = report['windows']
        self.assertEqual([(w['start'], w['end'], w['observed_tasks']) for w in report['windows']],
                         [(100, 200, 8), (200, 300, 1), (300, 400, 0)])
        self.assertEqual(empty['groups'], [])
        by_group = {(g['project'], g['source']): g for g in first['groups']}
        self.assertEqual(set(by_group), {('p', 'issue'), ('p', 'rollback'), ('q', 'issue')})
        issue = by_group['p', 'issue']
        self.assertEqual((issue['tasks'], issue['terminal_tasks'], issue['unfinished_tasks'],
                          issue['unknown_state_tasks']), (6, 2, 2, 2))
        self.assertEqual(issue['feedback'], {
            'finished_runs': 5, 'rated_runs': 2, 'missing_rating_runs': 3, 'rated_tasks': 1,
            'helpful_tasks': 1, 'missing_rating_tasks': 5,
            'ratings': {'helpful': 1, 'unnecessary': 1, 'false_positive': 0},
        })
        self.assertEqual(issue['adoption'], {'confirmed_tasks': 1, 'external_takeover_tasks': 0,
                                             'without_evidence_tasks': 5, 'github_time_tasks': 0, 'local_observation_tasks': 1,
                                             'uncertain_time_tasks': 1, 'after_cutoff_receipt_tasks': 0})
        self.assertEqual(issue['rework'], {'confirmed_tasks': 1, 'without_evidence_tasks': 5})
        self.assertEqual(issue['rollback'], {'eligible_adopted_tasks': 1, 'confirmed_tasks': 1,
                                             'without_evidence_tasks': 0, 'github_time_tasks': 0,
                                             'local_observation_tasks': 1, 'uncertain_time_tasks': 0})
        self.assertEqual(issue['cost'], {
            'known_usd': 0.004, 'usd_per_confirmed_adoption': None,
            'recorded_calls': 4, 'priced_calls': 2, 'unknown_usage_calls': 1,
            'unknown_price_calls': 1, 'fully_priced_tasks': 1, 'incomplete_cost_tasks': 5, 'unknown_usage_tasks': 1,
            'unknown_price_tasks': 1, 'missing_call_evidence_tasks': 3,
        })
        self.assertIsNone(by_group['q', 'issue']['cost']['known_usd'])
        free, = second['groups']
        self.assertEqual(free['adoption']['confirmed_tasks'], 1)
        self.assertEqual(free['cost']['known_usd'], 0)
        self.assertEqual(free['cost']['usd_per_confirmed_adoption'], 0)
        self.assertEqual(free['cost']['incomplete_cost_tasks'], 0)

    def test_task_value_uses_github_time_before_poll_and_run_end(self):
        merged = dict(delivery_status='merged', merged_sha='a' * 40)
        cases = (
            ({'github_merged_at': 199, 'merged_at': 201}, 'github_time_tasks'),
            ({'merged_at': 199}, 'local_observation_tasks'),
            ({'merged_at': 201}, 'uncertain_time_tasks'),
            ({}, 'uncertain_time_tasks'),
            ({'github_merged_at': '199', 'merged_at': 201}, 'uncertain_time_tasks'),
            ({'github_merged_at': 200, 'merged_at': 199}, 'after_cutoff_receipt_tasks'),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'state')
            try:
                with store.connect() as db:
                    self._seed_task_value(db)
                    db.execute("UPDATE runs SET ended=201 WHERE id='late-merge'")
                    for times, expected in cases:
                        with self.subTest(times=times):
                            db.execute("UPDATE runs SET result=? WHERE id='late-merge'", (encode(merged | times),))
                            window, = task_value_report(db, [108, 200], project='p')['windows']
                            issue = next(group for group in window['groups'] if group['source'] == 'issue')
                            confirmed = int(expected in ('github_time_tasks', 'local_observation_tasks'))
                            self.assertEqual(issue['adoption'], {
                                'confirmed_tasks': confirmed, 'external_takeover_tasks': 0,
                                'without_evidence_tasks': issue['tasks'] - confirmed,
                                **{field: int(field == expected) for _, field in cases},
                            })
                            self.assertEqual(issue['feedback']['finished_runs'], 1)
            finally:
                store.close()

    def test_external_adoption_is_separate_from_confirmed_candidate_cost_and_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'state')
            try:
                with store.connect() as db:
                    self._seed_task_value(db)
                    external = dict(remote_merged=True, merged_verified_candidate=False, merge_target_verified=True,
                                    includes_external_changes=True, merged_sha='b' * 40, merged_at=150,
                                    delivery_status='unverified_merge')
                    for changes, count in (({}, 1), ({'github_merged_at': 201}, 0),
                                           ({'merge_target_verified': False}, 0), ({'merged_sha': ''}, 0)):
                        with self.subTest(changes=changes):
                            db.execute("UPDATE runs SET state='unverified_merge',result=? WHERE id='late-merge'",
                                       (encode({**external, **changes}),))
                            window, = task_value_report(db, [108, 200], project='p')['windows']
                            issue = next(g for g in window['groups'] if g['source'] == 'issue')
                            self.assertEqual(issue['adoption']['confirmed_tasks'], 0)
                            self.assertEqual(issue['adoption']['external_takeover_tasks'], count)
                            self.assertEqual(issue['rollback']['eligible_adopted_tasks'], 0)
                            self.assertIsNone(issue['cost']['usd_per_confirmed_adoption'])
            finally:
                store.close()

    def test_task_value_requires_evidence_for_rollback_order(self):
        merged = dict(delivery_status='merged', merged_sha='a' * 40)
        cases = (
            ({'github_merged_at': 190, 'merged_at': 202}, {'github_merged_at': 199, 'merged_at': 201},
             'github_time_tasks'),
            ({'merged_at': 150}, {'github_merged_at': 199, 'merged_at': 201}, 'local_observation_tasks'),
            ({'github_merged_at': 160}, {'merged_at': 199}, 'local_observation_tasks'),
            ({'merged_at': 195}, {'github_merged_at': 194, 'merged_at': 201}, 'uncertain_time_tasks'),
            ({'merged_at': 195}, {'merged_at': 199}, 'uncertain_time_tasks'),
            ({'github_merged_at': 195}, {'merged_at': 199}, 'uncertain_time_tasks'),
            ({'github_merged_at': 190}, {'merged_at': 201}, 'uncertain_time_tasks'),
            ({'github_merged_at': 195}, {'github_merged_at': 194, 'merged_at': 201}, None),
            ({'github_merged_at': 195}, {'github_merged_at': 200, 'merged_at': 199}, None),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'state')
            try:
                with store.connect() as db:
                    self._seed_task_value(db)
                    db.execute("UPDATE runs SET ended=202 WHERE id IN ('delivery','undo')")
                    for original, undo, expected in cases:
                        with self.subTest(original=original, undo=undo):
                            db.execute("UPDATE runs SET result=? WHERE id='delivery'",
                                       (encode(merged | original | {'reverted_by': 'undo'}),))
                            db.execute("UPDATE runs SET result=? WHERE id='undo'", (encode(merged | undo),))
                            window, = task_value_report(db, [100, 200], project='p')['windows']
                            issue = next(group for group in window['groups'] if group['source'] == 'issue')
                            confirmed = int(expected in ('github_time_tasks', 'local_observation_tasks'))
                            self.assertEqual(issue['rollback'], {
                                'eligible_adopted_tasks': 1, 'confirmed_tasks': confirmed,
                                'without_evidence_tasks': 1 - confirmed,
                                **{field: int(field == expected) for field in
                                   ('github_time_tasks', 'local_observation_tasks', 'uncertain_time_tasks')},
                            })
            finally:
                store.close()

    @staticmethod
    def _seed_task_value(db):
        db.execute("INSERT INTO projects VALUES ('p','P','fixture-p','{}',1,90),"
                   "('q','Q','fixture-q','{}',1,90)")
        tasks = [
            ('adopted', 'p', 'issue', 'reverted', 100, 170),
            ('pending', 'p', 'issue', 'pr_open', 105, 180),
            ('late', 'p', 'issue', 'merged', 108, 200),
            ('active', 'p', 'issue', 'completed', 110, 205),
            ('queued', 'p', 'issue', 'queued', 115, None),
            ('no-sha', 'p', 'issue', 'merged', 120, 155),
            ('rollback', 'p', 'rollback', 'merged', 160, 170),
            ('other', 'q', 'issue', 'queued', 140, 141),
            ('free', 'p', 'issue', 'merged', 200, 250),
            ('before', 'p', 'issue', 'completed', 99, 150),
            ('after', 'p', 'issue', 'queued', 400, 400),
        ]
        db.executemany("INSERT INTO tasks(id,project,source,state,created,updated) VALUES (?,?,?,?,?,?)", tasks)
        merged = dict(delivery_status='merged', merged_sha='a' * 40)
        runs = [
            ('old', 'adopted', 'failed', 101, 110, {}, 1),
            ('delivery', 'adopted', 'reverted', 120, 140, dict(merged, merged_at=150, reverted_by='undo'), 1),
            ('open', 'pending', 'pr_open', 110, 120, dict(merged, merged_at=130), 2),
            ('late-merge', 'late', 'merged', 115, 125, dict(merged, merged_at=200), 1),
            ('running', 'active', 'completed', 130, 200, {}, 1),
            ('missing', 'no-sha', 'merged', 130, 140, dict(delivery_status='merged', merged_at=150), 0),
            ('undo', 'rollback', 'merged', 161, 165, dict(merged, merged_at=170), 0),
            ('free-run', 'free', 'merged', 210, 230, dict(merged, merged_at=235), 1),
        ]
        db.executemany("INSERT INTO runs(id,task,project,state,started,ended,result,calls) VALUES (?,?,'p',?,?,?,?,?)",
                       [(run, task, state, start, end, encode(result), calls)
                        for run, task, state, start, end, result, calls in runs])
        calls = [
            ('old', 'failed', 105, 1, 2), ('delivery', 'completed', 125, 1, 2),
            ('open', 'completed', 111, 0, 2), ('late-merge', 'completed', 125, 1, None),
            ('running', 'completed', 200, 1, 99), ('free-run', 'completed', 220, 1, 0),
        ]
        db.executemany("INSERT INTO calls(id,run,project,state,created,tokens,usage_known,unit_price) "
                       "VALUES (?,?,'p',?,?,1000,?,?)",
                       [(run, run, state, at, known, price) for run, state, at, known, price in calls])
        events = [
            ('old', 'stage_started', 102, {'stage': 'implementation'}),
            ('delivery', 'stage_started', 122, {'stage': 'implementation'}),
            ('open', 'stage_started', 112, {'stage': 'implementation'}),
            ('open', 'stage_started', 113, {'stage': 'implementation'}),
            ('old', 'value_feedback', 116, {'task': 'adopted', 'rating': 'unnecessary'}),
            ('delivery', 'value_feedback', 145, {'task': 'adopted', 'rating': 'false_positive'}),
            ('delivery', 'value_feedback', 145, {'task': 'adopted', 'rating': 'helpful'}),
            ('delivery', 'value_feedback', 200, {'task': 'adopted', 'rating': None}),
            ('open', 'value_feedback', 155, {'task': 'pending', 'rating': 'helpful'}),
            ('open', 'value_feedback', 156, {'task': 'pending', 'rating': None}),
            ('late-merge', 'value_feedback', 155, {'task': 'other', 'rating': 'helpful'}),
            (None, 'manual_retry', 156, {'task': 'pending'}),
        ]
        db.executemany("INSERT INTO events(project,run,kind,created,data) VALUES ('p',?,?,?,?)",
                       [(run, kind, at, encode(data)) for run, kind, at, data in events])

    @staticmethod
    def _seed_history(db):
        db.execute("INSERT INTO projects VALUES ('p','Fixture','fixture','{}',1,90)")
        for i in range(14):
            task = str(i)
            db.execute("INSERT INTO tasks(id,project,source,state,created,updated) "
                       "VALUES (?,'p','system_light','completed',?,150)", (task, 80 if i == 13 else 100))
            for attempt in range(2 if i == 0 else 1):
                run = f'{task}-{attempt}'
                state = 'failed' if i == 0 and attempt == 0 else 'completed'
                evidence = {} if i == 9 else {'evaluation': {'decision': 'pass',
                                                               'checks': {'fixed': [{'passed': True}]}},
                                               'review': {'decision': 'fail' if state == 'failed' else 'pass'}}
                db.execute("INSERT INTO runs(id,task,project,state,started,ended,result,calls) "
                           "VALUES (?,?,'p',?,110,140,?,?)", (run, task, state, encode(evidence), int(i != 12)))
                if i != 12:
                    db.execute("INSERT INTO calls(id,run,project,state,created,role,provider,model,effort,unit,"
                               "tokens,usage_known,unit_price) VALUES (?,?,'p',?,120,'planner','mock','fixture',?,"
                               "'http_request',?,?,?)",
                               (run, run, state, 'high' if i == 13 else 'low',
                                (i + 1) * 1000, int(i != 9), None if i == 10 else 0 if i == 11 else 2))
