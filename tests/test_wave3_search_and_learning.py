"""Host-side Wave 3 regressions. No provider calls or model quality claims."""
from dataclasses import FrozenInstanceError, replace
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from adaptive_rsi import discovery, knowledge, observatory, schema_migrations
from adaptive_rsi.adaptive_routing import (LogisticDifficultyModel, beta_lower_bound, extract_precall_features,
                                           record_difficulty_observation, route_by_difficulty)
from adaptive_rsi.agent import CodexAgent
from adaptive_rsi.evolution import Evolution
from adaptive_rsi.gitops import snapshot
from adaptive_rsi.graph_engine import ExecutionGraph
from adaptive_rsi.hypothesis_search import (DualHypothesisController, Hypothesis, select_diagnostic_action,
                                            selection_regret, store_selection_regret, verify_counterexample)
from adaptive_rsi.session_tree import SessionTree
from adaptive_rsi.solver_policy import (IMMUTABLE_BOUNDARIES, POLICY_SPACE, SolverPolicy, adjacent_mutations,
                                        mutate_policy, policy_fingerprint)
from scripts import evaluate_learning as benchmark
from tests.test_observatory_and_shadow import Project
from tests.test_runtime import CHECKS


FIRST = Hypothesis("H1", ("parse", "normalize"), "Input parsing drops the sign.", ("case:sign",),
                   {"trace": "missing"}, ("trace:positive",), ("calculator.py",), 1.)
SECOND = Hypothesis("H2", ("add",), "Incorrect operator in add", ("calculator.py:2",),
                    {"trace": "present"}, ("test:add",), ("calculator.py",), 2.)
ECONOMICS = dict(remaining_budget=4, rescue_prob=.5, solve_value=10, branch_cost=2, verify_cost=1, latency_cost=1)


class SearchTest(unittest.TestCase):
    def test_entropy_cost_prior_and_immutable_evidence(self):
        with self.assertRaises(FrozenInstanceError):
            FIRST.causal_claim = "new"
        with self.assertRaises(TypeError):
            FIRST.predicted_observations["trace"] = "new"
        probes = [{"action_id": "slow", "cost": 4, "predictions": {"H1": "yes", "H2": "no"}},
                  {"action_id": "cheap", "cost": 1, "predictions": {"H1": "a", "H2": "b"}},
                  {"action_id": "useless", "cost": 0, "predictions": {"H1": "a", "H2": "a"}}]
        decision = select_diagnostic_action([FIRST, SECOND], probes)
        self.assertEqual((decision["action_id"], decision["information_gain"], decision["divergence_count"]),
                         ("cheap", 1., 1))
        self.assertAlmostEqual(decision["score"], .8)
        result = select_diagnostic_action([FIRST, SECOND], probes, prior={"H1": 3, "H2": 1})
        self.assertAlmostEqual(result["information_gain"], .811278124459)
        self.assertIsNone(select_diagnostic_action([FIRST, SECOND], probes[-1:]))
        third = replace(SECOND, hypothesis_id="H3")
        action = {"action_id": "partial", "cost": 0, "predictions": {"H1": "a", "H2": "a", "H3": "b"}}
        result = select_diagnostic_action([FIRST, SECOND, third], [action])
        self.assertAlmostEqual(result["information_gain"], math.log2(3) - 2/3)

    def test_divergence_gate_and_shared_cost(self):
        controller = DualHypothesisController()
        self.assertTrue(controller.validate_divergent_hypothesis(FIRST, SECOND))
        for duplicate in (replace(SECOND, root_symbols=("parse",)),
                          replace(SECOND, causal_claim="  INPUT parsing DROPS the sign! ")):
            with self.assertRaises(ValueError):
                controller.validate_divergent_hypothesis(FIRST, duplicate)
        for local in ({"level": "L0"}, {"level": "L1"}, {"failure_kind": "import"},
                      {"failure_kind": "assertion", "in_scope": True}):
            self.assertEqual(controller.should_branch(local, **ECONOMICS)["decision"], "fix_first")
        for failure in ({"root_falsified": True}, {"failure_kind": "assertion", "repeated_failure": True}):
            self.assertEqual(controller.should_branch(failure, **ECONOMICS)["decision"], "branch_second")
            for limits in ({"remaining_budget": 3.99}, {"rescue_prob": .4}):
                self.assertEqual(controller.should_branch(failure, **{**ECONOMICS, **limits})["decision"], "stop_budget")
        self.assertEqual(controller.should_branch({"failure_kind": "environment", "root_falsified": True},
                                                  **ECONOMICS)["decision"], "stop_budget")

    def test_counterexample_needs_valid_discriminating_execution(self):
        code = "assert add(2, 0) == 2"
        fail, ok = lambda _: {"passed": False}, lambda _: {"passed": True}
        self.assertTrue(verify_counterexample(code, fail, run_on_reference=ok, run_on_baseline=ok)["veto"])
        self.assertEqual(verify_counterexample("assert (", self.fail)["reason"], "invalid_test")
        self.assertFalse(verify_counterexample(code, lambda _: {})["veto"])
        for candidate, reference, reason in ((ok, ok, "non_discriminating"), (fail, fail, "non_discriminating"),
                (lambda _: {"environment_error": True}, ok, "environment_error"),
                (fail, lambda _: {"error": "timeout"}, "timeout")):
            self.assertEqual(verify_counterexample(code, candidate, run_on_reference=reference),
                             {"veto": False, "reason": reason})

    def test_regret_counts_choice_sets(self):
        records = [{"any_correct": a, "selected_correct": s} for a, s in [(1, 0), (1, 1), (1, 0), (0, 0)]]
        report = selection_regret(records)
        self.assertEqual((report["sample_count"], report["oracle_rate"], report["selected_rate"],
                          report["selection_regret"], report["diagnosis"]), (4, .75, .25, .5, "selection_bottleneck"))
        self.assertIsNone(selection_regret([])["oracle_rate"])
        self.assertEqual(selection_regret(records[-1:])["diagnosis"], "generator_bottleneck")


class PolicyTest(unittest.TestCase):
    def test_bounded_adjacent_only_and_round_trip(self):
        policy = SolverPolicy()
        self.assertEqual(policy, SolverPolicy.from_json(policy.to_json()))
        with self.assertRaises(FrozenInstanceError):
            policy.graph_hops = 2
        for neighbor in adjacent_mutations(policy):
            self.assertNotEqual(policy_fingerprint(policy), policy_fingerprint(neighbor))
            delta = [k for k in POLICY_SPACE if getattr(policy, k) != getattr(neighbor, k)]
            self.assertEqual(len(delta), 1)
            self.assertIn(policy, adjacent_mutations(neighbor, delta[0]))
        for field in IMMUTABLE_BOUNDARIES | {"unknown"}:
            with self.assertRaises(ValueError):
                mutate_policy(policy, field, "override")
            with self.assertRaises(ValueError):
                SolverPolicy.from_dict({field: "override"})
        for key, value in [("graph_hops", True), ("hypothesis_limit", 3), ("context_budget", 12),
                           ("retrieval_weights", "graph_heavy"), ("guidance_ids", ["unverified"])]:
            with self.assertRaises(ValueError):
                mutate_policy(policy, key, value)
        # Verified IDs remain readable, but no production stage consumes this coordinate.
        with self.assertRaisesRegex(ValueError, "production consumer"):
            mutate_policy(policy, "guidance_ids", ("fact",), verified_guidance_ids={"fact"})
        with self.assertRaises(ValueError):
            SolverPolicy(guidance_ids=tuple(map(str, range(9))))
        with self.assertRaises(ValueError):
            Evolution.validate_solver_candidate(policy, replace(policy, graph_hops=2, hypothesis_limit=2))
        self.assertTrue(Evolution.validate_proposal({"kind": "strategy", "guidance": "check", "triggers": []})[0])


class PersistedTest(Project):
    def test_trace_19_tables_and_idempotence(self):
        self.assertIn(19, schema_migrations.MIGRATION_TRACES)
        before = self.store.schema_migrations()
        with self.store.connect() as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"hypothesis_runs", "memory_exposures", "routing_difficulty_observations"} <= tables)
            self.assertEqual(schema_migrations.heal(db), ())
            schema_migrations.apply(db)
        self.assertEqual(self.store.schema_migrations(), before)

    def test_solver_archive_and_observatory(self):
        evolution = Evolution(self.runtime)
        policy = SolverPolicy(hypothesis_limit=2)
        evolution.archive_policy(self.project, "v1", "solver", policy, ["math"], [])
        self.assertEqual(evolution.load_solver_policy(self.project, "v1"), policy)
        evolution.archive_policy(self.project, "v2", "solver", replace(policy, graph_hops=2).to_dict(),
                                 ["math"], [], parent="v1")
        with self.assertRaises(ValueError):
            evolution.archive_policy(self.project, "v3", "solver", {"permissions": "all"}, ["math"], [])
        with self.assertRaises(ValueError):
            evolution.archive_policy(self.project, "v3", "solver", SolverPolicy(guidance_ids=("none",)), ["math"], [])
        brief = observatory.summary(self.runtime, self.runtime.project(self.project))
        self.assertEqual(brief["policy_evolution"]["solver_candidates"], 2)
        self.assertEqual(brief["selection_regret"]["sample_count"], 0)

    def test_runtime_prioritizes_risk_and_advances_only_completed_visits(self):
        modules = [{"cwd": "cold", "churn": 0.}, {"cwd": "hot", "churn": 1.}]
        run = {"id": "scan", "config": json.dumps(self.runtime.config(self.project))}
        key = "inspection-head:" + self.project + ":light:visits"
        with patch("adaptive_rsi.runtime.detect", return_value={"modules": modules}), \
             patch.object(self.runtime, "invoke", side_effect=[None, {"findings": []}]) as invoke:
            self.runtime.inspect(self.runtime.project(self.project), self.repo, "light", run, [])
            self.assertIsNone(self.store.setting(key))
            payload = json.loads(invoke.call_args.args[1].split("\n", 1)[1])
            self.assertEqual(payload["selected_module"]["cwd"], "hot")
            self.runtime.inspect(self.runtime.project(self.project), self.repo, "light", run, [])
        self.assertEqual(sorted(self.store.setting(key).values()), [0, 2])
        self.assertEqual(self.store.setting("rotation:" + self.project), 2)

    def test_memory_rule_exemption_and_shrinkage(self):
        mandatory = [{"id": k, "kind": k} for k in ("guardrail", "safety", "contract_rule")]
        mandatory.append({"id": "other", "mandatory": True})
        kept, log = knowledge.select_memories_with_attribution(
            mandatory + [{"id": "optional"}, {"id": "stale", "verified": False}], drop_prob=1)
        self.assertEqual(kept, mandatory)
        self.assertEqual([r["assignment_prob"] for r in log], [1, 1, 1, 1, 0])
        with self.assertRaises(ValueError):
            knowledge.record_memory_exposure(self.store, self.project, "run", "task", "guard", item_kind="safety",
                                             exposed=False, selected=False, assignment_prob=.8)
        ranked = knowledge.rank_memories_by_utility([
            {"id": "a", "utility": .8, "n": 20, "kept_n": 10, "dropped_n": 10, "eligible": True,
             "relevance": .3, "token_cost": 50},
            {"id": "b", "utility": -1, "n": 20, "kept_n": 10, "dropped_n": 10, "eligible": True, "relevance": .4}, {"id": "c", "kind": "guardrail"}])
        self.assertEqual([r["id"] for r in ranked], ["c", "a", "b"])
        self.assertAlmostEqual(ranked[1]["score"], .57)

    def test_weighted_memory_effect_excludes_unfinished_and_deterministic_rows(self):
        for i, (kept, p, y) in enumerate([(True, .25, 1), (True, .5, 0), (False, .5, 1),
                                           (False, .75, 0), (True, 1., 0), (False, .5, None)]):
            knowledge.record_memory_exposure(self.store, self.project, str(i), "t", "fact", exposed=kept,
                                             selected=kept, assignment_prob=p)
            if y is not None:
                self.assertEqual(knowledge.record_memory_outcome(self.store, str(i), y), 1)
                self.assertEqual(knowledge.record_memory_outcome(self.store, str(i), 1-y), 0)
        self.assertFalse(knowledge.estimate_memory_utility(self.store, self.project, "fact")["eligible"])
        effect = knowledge.estimate_memory_utility(self.store, self.project, "fact", diagnostic=True)
        self.assertAlmostEqual(effect["utility"], 1/3)
        self.assertAlmostEqual(effect["n"], 144/40)
        self.assertEqual(effect["sample_count"], 4)
        self.assertIsNone(knowledge.estimate_memory_utility(self.store, "other", "fact")["utility"])

    def test_randomized_pool_logged_without_posthoc_features(self):
        context = {"n_files": 4, "actual_changed_files": 5000, "risk": "medium", "has_migration": True,
                   "code_map": {"retrieval_meta": {"retrieval_entropy": .35}}, "history_failure_rate": 2}
        features = extract_precall_features(context)
        self.assertEqual(len(features), 10)
        self.assertEqual(features, extract_precall_features(dict(context, actual_changed_files=-10)))
        self.assertEqual((features["log_files"], features["risk_score"], features["retrieval_entropy"],
                          features["has_migration"], features["history_failure_rate"]), (math.log1p(4), .5, .35, 1, 1))
        routes = [{"model_key": "cheap", "cost": .1}, {"model_key": "strong", "cost": 2., "strong": True}]
        decision = route_by_difficulty(context, routes)
        self.assertEqual((decision["model_key"], decision["reason"]), ("strong", "cold_start_strong_fallback"))
        rng = random.Random(5)
        for i in range(60):
            d = route_by_difficulty(context, routes, eval_pool_prob=1, rng=rng)
            self.assertTrue(d["is_eval_pool"])
            self.assertEqual(d["assignment_prob"], .5)
            task_id = str(i)
            record_difficulty_observation(self.store, self.project, task_id, task_id, d["model_key"],
                                          d["features"], assignment_prob=d["assignment_prob"], is_eval_pool=True,
                                          passed=d["model_key"] == "cheap", marginal_cost=.1, latency_seconds=2)
        rows = self.store.query("SELECT * FROM routing_difficulty_observations")
        self.assertEqual(len(rows), 60)
        self.assertTrue(all(row["assignment_prob"] == .5 and json.loads(row["features_json"]) == features for row in rows))
        decision = route_by_difficulty(context, routes, store=self.store, project=self.project, q_min=.4)
        self.assertEqual(decision["model_key"], "cheap")
        with self.assertRaises(ValueError):
            route_by_difficulty(context, routes[:1], eval_pool=True)


class RoutingRiskTest(unittest.TestCase):
    def test_logistic_lcb_beta_fallback_and_escalation_cost(self):
        easy, hard = [extract_precall_features({"risk": r}) for r in ("low", "high")]
        model = LogisticDifficultyModel().fit([(easy, True), (hard, False)] * 100)
        self.assertGreater(model.predict_proba(easy), .9)
        self.assertLess(model.predict_proba(hard), .1)
        self.assertLess(model.lcb(easy), model.predict_proba(easy))
        cold = LogisticDifficultyModel().fit([(easy, 1), (easy, 0)])
        self.assertAlmostEqual(cold.lcb(easy), beta_lower_bound(1, 1))
        strong = LogisticDifficultyModel().fit([easy] * 500, [1] * 500)
        routes = [{"model_key": "cheap", "cost": .1}, {"model_key": "strong", "cost": .5}]
        models = {"cheap": model, "strong": strong}
        low = route_by_difficulty(easy, routes, models=models, q_min=.8)
        self.assertEqual(low["model_key"], "cheap")
        high = route_by_difficulty(easy, routes, models=models, q_min=.8, escalation_cost=100)
        self.assertEqual(high["model_key"], "strong")
        fallback = route_by_difficulty(hard, routes, models=models, q_min=1)
        self.assertEqual((fallback["model_key"], fallback["reason"]), ("strong", "difficulty_escalated"))

    def test_additive_risk_unknown_coverage_exploration_and_learning(self):
        self.assertEqual(discovery.risk_features({"coverage": None})["coverage_unknown"], 1.)
        self.assertEqual(discovery.risk_features({"coverage": None, "coverage_gap": 1})["coverage_gap"], 0.)
        self.assertEqual(discovery.risk_features({"coverage": 0})["coverage_gap"], 1.)
        self.assertEqual(discovery.risk_features({"coverage": 1})["coverage_unknown"], 0.)
        features = {"churn": 1., "complexity": 0., "regression": 0., "coverage": 1}
        p = discovery.defect_risk_probability(features)
        self.assertGreater(p, discovery.defect_risk_probability({"coverage": 1}))
        high = discovery.update_risk_weights(None, [(features, True)])
        low = discovery.update_risk_weights(None, [(features, False)])
        self.assertGreater(discovery.defect_risk_probability(features, high), p)
        self.assertLess(discovery.defect_risk_probability(features, low), p)
        targets = [{"id": "hot", "features": features, "impact": 10, "uncertainty": 0, "cost": 0},
                   {"id": "recent", "uncertainty": 1., "last_inspected": 2},
                   {"id": "cold", "uncertainty": 1., "last_inspected": 1}]
        normal = discovery.rank_inspection_targets(targets, rotation_tick=3)[0]
        self.assertEqual(normal["id"], "hot")
        self.assertAlmostEqual(normal["priority"], p * 100)
        explore = discovery.rank_inspection_targets(targets, rotation_tick=4)[0]
        self.assertTrue(explore["exploration"])
        self.assertEqual(explore["id"], "cold")


class SlopeTest(unittest.TestCase):
    def test_fit_retention_and_invalid_cohorts(self):
        points = [{"n_tasks": n, "gain": .05 + .1 * math.log1p(n)} for n in (9, 19, 29)]
        fit = benchmark.fit_learning_slope(points)
        self.assertAlmostEqual(fit["slope_b"], .1)
        self.assertAlmostEqual(fit["intercept_a"], .05)
        self.assertAlmostEqual(fit["r_squared"], 1.)
        data = benchmark.slope_fixtures()
        data["early"]["groups"]["Adaptive"]["frozen"] = [False] * 10
        result = benchmark.learning_slope(data)
        self.assertEqual(result["groups"]["Adaptive"]["retention_delta"], -.4)
        self.assertTrue(result["groups"]["Adaptive"]["catastrophic_forgetting"])
        data["windows"][1]["base_model_version"] = "different"
        with self.assertRaisesRegex(ValueError, "base_model_version"):
            benchmark.learning_slope(data)
        data = benchmark.slope_fixtures()
        data["early"]["groups"]["Memory"]["frozen_id"] = "Memory/P1"
        with self.assertRaisesRegex(ValueError, "final frozen"):
            benchmark.learning_slope(data)
        data = benchmark.slope_fixtures()
        data["windows"][2]["next_ids"] = data["early"]["ids"]
        with self.assertRaisesRegex(ValueError, "overlapping"):
            benchmark.learning_slope(data)

    def test_simulation_keeps_disclaimer_and_all_arms(self):
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.check_output([sys.executable, "-B", benchmark.__file__, "--experiment",
                                              "learning-slope", "--mode", "simulated", "--output", folder],
                                             cwd=folder, timeout=15)
            report = json.loads(result)
            self.assertEqual(json.loads((Path(folder) / "report.json").read_text()), report)
            self.assertIn("DISCLAIMER", (Path(folder) / "report.md").read_text())
        self.assertIn(benchmark.DISCLAIMER, report["DISCLAIMER"])
        self.assertEqual(report["real_calls"], 0)
        self.assertEqual([r["freeze"] for r in report["protocol"]], ["P1", "P2", "P3"])
        self.assertEqual([r["evaluate"] for r in report["protocol"]], ["D2", "D3", "D4"])
        self.assertEqual(set(report["groups"]), set(benchmark.SLOPE_GROUPS))
        self.assertFalse(report["groups"]["Static"]["positive_learning_slope"])
        self.assertTrue(report["groups"]["Adaptive"]["positive_learning_slope"])


class PipelineTest(Project):
    def setUp(self):
        super().setUp()
        self.runtime.configure({"checks": CHECKS, "limits": {"retries": 0}, "evolution": {"enabled": False}},
                               self.project)
        self.runtime.pause(self.project, False)
        task_id = self.runtime.goal(self.project, "Fix addition in calculator.py")
        self.task_row = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        self.run_info = self.store.claim(self.project, self.runtime.config(self.project))
        self.directory = self.root / "run"
        self.workspace = snapshot(self.repo, self.directory / "workspace", self.sha)
        self.delegate = CodexAgent(self.store)

    def execute(self, policy, options, verdicts, transport):
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True}), \
             patch.object(self.runtime.evaluator, "evaluate", side_effect=verdicts), \
             patch.object(self.runtime.agent, "delegation_runner", self.delegate.delegation_runner, create=True), \
             patch.object(self.delegate, "invoke", side_effect=transport):
            return self.runtime.execute_candidate(self.run_info, self.runtime.project(self.project), self.task_row,
                                                  self.repo, self.sha, self.directory, self.workspace, [],
                                                  solver_policy=policy, hypothesis_search=options)

    def test_separate_baseline_replay_session_and_delegation(self):
        calls = []
        invoke = self.runtime.agent.invoke

        def agent(role, prompt, workspace, *args, **kwargs):
            if role == "implementation":
                calls.append(workspace)
                self.assertIn("return a - b", (workspace / "calculator.py").read_text())
                if len(calls) == 1:
                    self.assertIn(FIRST.causal_claim, prompt)
                else:
                    self.assertIn(SECOND.causal_claim, prompt)
                    self.assertIn("inspect operator", prompt)
            result = invoke(role, prompt, workspace, *args, **kwargs)
            if role == "implementation" and len(calls) == 1:
                (workspace / "calculator.py").write_text("def add(a, b):\n    return a * b\n")
            return result

        def child(role, prompt, workspace, *args):
            self.assertEqual(role, "delegation")
            self.assertIn("diagnostician", prompt)
            self.assertFalse(list(Path(workspace).iterdir()))
            self.assertNotIn("controller-only", prompt)
            return {"conclusion": "inspect operator", "evidence_refs": ["calculator.py:2"], "uncertainties": []}

        options = {"h1": FIRST, "h2": SECOND, "economics": ECONOMICS}
        with patch.object(self.runtime.agent, "invoke", side_effect=agent):
            result = self.execute(SolverPolicy(hypothesis_limit=2), options, [
                {"decision": "fail", "checks": {}, "reason": "failed", "failures": [
                    {"failure_kind": "assertion", "check_id": "trace:positive", "fingerprint": "err1",
                     "stdout": "controller-only"}]},
                {"decision": "pass", "checks": {}}], child)
        self.assertEqual((result["decision"], result["hypothesis_search"]["branch"]), ("pass", "B"))
        self.assertEqual(len(set(calls)), 2)
        self.assertIn("a * b", (self.directory / "hypothesis-A/candidate/calculator.py").read_text())
        self.assertIn("a + b", (self.directory / "candidate/calculator.py").read_text())
        self.assertIn("a - b", (self.repo / "calculator.py").read_text())
        run_id = self.run_info["id"]
        sessions = SessionTree(self.store, run_id)
        fork, = set(sessions.leaves) - {"main"}
        self.assertEqual([e.kind for e in sessions.build_context(fork)], ["baseline", "diagnosis", "verdict"])
        self.assertEqual(result["hypothesis_search"]["replay"], fork)
        replay = ExecutionGraph(self.store, run_id, self.project, branch=fork)
        self.assertEqual(replay.state()["verify"].status, "pass")
        self.assertEqual(replay.state()["plan"].status, "reused")
        self.assertFalse("delivery_auth" in replay.state())
        rows = self.store.query("SELECT branch_label,selected,passed,any_correct FROM hypothesis_runs ORDER BY branch_label")
        self.assertEqual(rows, [{"branch_label": "A", "selected": 0, "passed": 0, "any_correct": 1},
                                {"branch_label": "B", "selected": 1, "passed": 1, "any_correct": 1}])
        self.assertEqual(store_selection_regret(self.store, self.project)["sample_count"], 1)

    def test_no_economic_authority_does_not_fork(self):
        options = {"h1": FIRST, "h2": SECOND, "root_falsified": True,
                   "economics": {**ECONOMICS, "remaining_budget": 2}}
        result = self.execute(SolverPolicy(hypothesis_limit=2), options,
                              [{"decision": "fail", "reason": "mismatch", "checks": {}}], self.fail)
        self.assertEqual(result["hypothesis_search"]["gate"]["decision"], "stop_budget")
        self.assertEqual(self.store.one("SELECT count(*) AS n FROM hypothesis_runs")["n"], 1)

    def test_cross_model_veto_uses_fresh_candidate_and_baseline(self):
        seen = []
        invoke = self.runtime.agent.invoke

        def regression(role, prompt, workspace, *args, **kwargs):
            result = invoke(role, prompt, workspace, *args, **kwargs)
            if role == "implementation":
                (workspace / "calculator.py").write_text("def add(a, b):\n    return a + b if b else -1\n")
            return result

        def child(role, prompt, workspace, *args):
            self.assertIn("reviewer", prompt)
            return {"conclusion": "from calculator import add\nassert add(2, 0) == 2",
                    "evidence_refs": [], "uncertainties": []}

        def isolated(check, target, *args, **kwargs):
            self.assertEqual(check["argv"][:3], ["python3", "-B", "-c"])
            text = (target / "calculator.py").read_text()
            seen.append(target)
            candidate = "return a + b" in text
            return {"exit_code": int(candidate), "stderr": "AssertionError" if candidate else "", "error": ""}

        self.fact()
        with patch("adaptive_rsi.process.Sandbox.check", side_effect=isolated), \
             patch.object(self.runtime.agent, "invoke", side_effect=regression):
            result = self.execute(SolverPolicy(review_mode="cross_model_counterexample"), {"memory_drop_prob": 1},
                                  [{"decision": "pass", "checks": {}}], child)
        self.assertTrue(result["counterexample"]["veto"])
        self.assertEqual(result["decision"], "fail")
        self.assertEqual(len(set(seen)), 2)
        self.assertEqual(self.store.query("SELECT mandatory,selected,assignment_prob,utility_outcome FROM memory_exposures"),
                         [{"mandatory": 1, "selected": 1, "assignment_prob": 1., "utility_outcome": 0.}])

    def test_process_keeps_approval_boundary_after_replay(self):
        self.run_info["_hypothesis_search"] = {"h1": FIRST, "h2": SECOND, "economics": ECONOMICS}
        verdicts = [{"decision": "fail", "reason": "reproduced", "checks": {},
                     "failures": [{"test_id": "trace:positive", "failure_kind": "assertion"}]},
                    {"decision": "pass", "reason": "ok", "checks": {"candidate": [{"passed": True}]}}]
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": [], "checks": CHECKS}), \
             patch.object(self.runtime.evaluator, "evaluate", side_effect=verdicts), \
             patch.object(self.runtime.agent, "delegation_runner", self.delegate.delegation_runner, create=True), \
             patch.object(self.delegate, "invoke", return_value={"conclusion": "check operator",
                          "evidence_refs": [], "uncertainties": []}):
            self.runtime.process(self.run_info)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (self.run_info["id"],))
        self.assertEqual(row["state"], "awaiting_approval", row["result"])
        result = json.loads(row["result"])
        self.assertEqual(result["hypothesis_search"]["branch"], "B")
        main = ExecutionGraph(self.store, self.run_info["id"], self.project)
        self.assertEqual(main.state()["verify"].status, "pass")
        self.assertEqual(self.store.query("SELECT branch,node,status FROM graph_interrupts"),
                         [{"branch": "main", "node": "delivery_auth", "status": "pending"}])
        self.assertIn("return a - b", (self.repo / "calculator.py").read_text())
