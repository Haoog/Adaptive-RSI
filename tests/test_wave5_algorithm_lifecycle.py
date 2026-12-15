"""Wave 5. Exercise durable assignment, activation and settlement through real SQLite."""
from dataclasses import replace
import json
import sqlite3
import time

from adaptive_rsi import adaptive_routing as routing, observatory
from adaptive_rsi.agent import CodexAgent
from adaptive_rsi.config import compatibility
from adaptive_rsi.evolution import Evolution
from adaptive_rsi.pareto_archive import (archive_policy, authorize_policy, evaluate_frontier,
                                         rollback_policy)
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.solver_policy import (ACTIVE_MUTABLE_FIELDS, POLICY_SPACE, SolverPolicy, active_solver_policy,
                                        adjacent_mutations, mutate_policy, policy_fingerprint)
from adaptive_rsi.store import Store, encode
from tests.test_adaptive_evolution_phase_d import policy, route
from tests.test_observatory_and_shadow import Project
from tests.test_runtime import CHECKS, FakeAgent


class AttributionTest(Project):
    def test_effort_isolates_quality_cost_and_real_call_seconds(self):
        routes = {effort: route("shared", effort=effort) for effort in ("max", "low")}
        for i in range(21):
            task = self.store.add_task(self.project, "goal", str(i), "unique family")
            run = "run-" + str(i)
            self.run_row(task, run, "completed", {})
            effort = "max" if i < 20 else "low"
            decision = routing.decide_route(self.project, run, "planning", "low", "goal", [routes[effort]])
            decision.record(self.store)
            self.store.execute("UPDATE runs SET ended=? WHERE id=?", (time.time() + 9000, run))
            with routing.assigned_calls(decision):
                call = self.store.reserve_call(self.project, run, "planning", routes[effort],
                                               self.runtime.config(self.project))
            self.store.execute("UPDATE calls SET state='completed',seconds=?,unit_price=?,usage_known=1,"
                               "tokens=1000000 WHERE id=?", (2 if i < 20 else 7, 3 if i < 20 else 1, call))
            routing.record_outcome(self.store, self.project, decision.id, won=i < 20, invalid_interruptions=0,
                                   reviewer="human:review")
        history = routing._history(self.store, self.project, "planning", "low")
        self.assertEqual(len(history), 21)
        self.assertTrue(all(r["remaining_run_seconds"] > 8900 for r in history))
        for effort, cost, seconds in (("max", 3, 2), ("low", 1, 7)):
            stats = routing._observations(self.store, self.project, "goal", history, "openai", "shared", effort)
            self.assertEqual((stats["expected_cost_usd"], stats["p95"]), (cost, seconds))
            result = routing.decide_route(self.project, "next", "planning", "low", "goal",
                                          [{**routes[effort], **stats}], history)
            if effort == "low":
                self.assertLess(result.quality_lower_bound, .1)
                self.assertAlmostEqual(result.quality_lower_bound, routing.beta_lower_bound(0, 1))
            else:
                self.assertGreater(result.quality_lower_bound, .8)
        self.store.execute("UPDATE calls SET seconds=NULL WHERE id=?", (call,))
        history = routing._history(self.store, self.project, "planning", "low")
        self.assertIsNone(routing._observations(self.store, self.project, "goal", history,
                                                "openai", "shared", "low")["p95"])

    def test_multi_call_latency_and_mismatched_receipts_fail_closed(self):
        task = self.task()
        self.run_row(task, "assign", "planning", {}, ended=False)
        choice = route("primary", effort="max")
        decision = routing.decide_route(self.project, "assign", "planning", "unknown", "goal", [choice])
        decision.record(self.store)
        config = self.runtime.config(self.project)
        for seconds in (1, 2):
            with routing.assigned_calls(decision):
                call = self.store.reserve_call(self.project, "assign", "planning", choice, config)
            self.store.record_usage(call, "assign", {"tokens": 100, "usage_known": True}, seconds)
        self.store.transition("assign", "failed", {"decision": "fail"}, True)

        def observed():
            history = routing._history(self.store, self.project, "planning", "unknown")
            return routing._observations(self.store, self.project, "goal", history, "openai", "primary", "max")

        self.assertEqual(observed()["p95"], 3)
        self.store.execute("UPDATE calls SET effort='low' WHERE id=?", (call,))
        self.assertIsNone(observed()["p95"])
        self.store.put_setting("routing-execution:" + decision.id, {"call_ids": [call, call]})
        self.assertIsNone(observed()["p95"])


class LiveProject(Project):
    def setUp(self):
        super().setUp()
        self.runtime.configure({"checks": CHECKS, "limits": {"retries": 0},
                                "sources": {"inspection": False, "issues": False},
                                "evolution": {"enabled": False}}, self.project)
        self.serial = 0

    def restart(self):
        self.runtime.close()
        self.store = Store(self.root / "state")
        self.runtime = Runtime(self.store, FakeAgent())
        self.addCleanup(self.runtime.close)

    def ordinary(self, state="awaiting_approval"):
        self.serial += 1
        task = self.runtime.goal(self.project, "Fix addition in calculator.py, case %d" % self.serial)
        self.runtime.pause(self.project, False)
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(run["task"], task)
        self.runtime.process(run)
        row = self.store.one("SELECT * FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], state, row["result"])
        return row

    def graph(self):
        graph = observatory.lineage(self.store, self.project)
        return {p["id"]: p for p in graph["pareto_policies"]}, graph["edges"]


class PolicyLineageTest(LiveProject):
    def test_distinct_kinds_never_dominate_or_inherit(self):
        versions = [replace(policy(k, self.project, cost=i), kind=k)
                    for i, k in enumerate(("adapter", "strategy", "solver"), 1)]
        self.assertEqual(set(evaluate_frontier(versions).values()), {"frontier"})
        for version in reversed(versions):
            self.assertEqual(archive_policy(self.store, version), "frontier")
        policies, _ = self.graph()
        self.assertEqual({p["evaluation_status"] for p in policies.values()}, {"frontier"})
        with self.assertRaises(ValueError):
            archive_policy(self.store, replace(versions[1], id="illegal", parent_id="adapter"))

    def test_real_promotion_rebinds_parent_and_rollback_survives_restart(self):
        digest = compatibility(self.runtime.config(self.project))
        for key in ("first", "next", "rejected"):
            content = {"kind": "strategy", "guidance": "Check " + key, "triggers": []}
            self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                               "VALUES (?,?,'strategy','ready',?,?,?)",
                               (key, self.project, encode(content), encode({"compatibility": digest}), time.time()))
            archive_policy(self.store, replace(policy(key, self.project), kind="strategy", diff=content,
                                               compat_digest=digest))
        with self.assertRaises(ValueError):
            authorize_policy(self.store, self.project, "first", human="human:operator", independent=True)
        self.runtime.promote_strategy("first")
        self.store.execute("CREATE TRIGGER stop_promotion BEFORE UPDATE ON pareto_policies "
                           "WHEN NEW.id='next' AND NEW.frontier_status='stable' "
                           "BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.runtime.promote_strategy("next")
        self.assertEqual(self.graph()[0]["first"]["production_status"], "stable")
        self.assertEqual(self.store.one("SELECT id FROM candidates WHERE status='stable'")["id"], "first")
        self.store.execute("DROP TRIGGER stop_promotion")
        self.runtime.promote_strategy("next")
        Evolution(self.runtime).save("rejected", "fail", {"trials": []})
        self.restart()
        before = self.ordinary()
        self.assertEqual([v["id"] for v in json.loads(before["strategy"])], ["next"])
        policies, edges = self.graph()
        self.assertEqual(policies["first"]["production_status"], "retired")
        self.assertEqual(policies["next"]["production_status"], "stable")
        self.assertEqual(policies["next"]["evaluation_status"], "frontier")
        self.assertEqual(policies["rejected"]["frontier_status"], "rejected")
        self.assertEqual(self.store.one("SELECT parent FROM candidates WHERE id='next'")["parent"], "first")
        self.assertEqual(policies["next"]["parent_id"], "first")
        self.assertEqual(policies["next"]["rollback_parent"], "first")
        self.assertIn(dict(source="policy:first", target="policy:next", kind="policy_parent"), edges)
        self.runtime.rollback_strategy("next")
        self.restart()
        policies, edges = self.graph()
        self.assertEqual(policies["first"]["production_status"], "stable")
        self.assertEqual(policies["next"]["production_status"], "rolled_back")
        self.assertIn(dict(source="policy:next", target="policy:first", kind="policy_rollback"), edges)
        self.assertEqual([v["id"] for v in json.loads(self.ordinary()["strategy"])], ["first"])
        self.assertEqual(self.store.one("SELECT strategy FROM runs WHERE id=?", (before["id"],))["strategy"],
                         before["strategy"])


class SolverLifecycleTest(LiveProject):
    def archive(self, key, solver, parent=None, family="goal"):
        rows = [dict(family=str(i), task_id=str(i), version=1, base_sha=self.sha, checks_hash="checks",
                     repetition=0, passed=True, baseline_passed=False, latency=2, invalid_interruptions=0,
                     calls=[{"cost_usd": 1, "tokens": 50}]) for i in range(6)]
        self.assertEqual(Evolution(self.runtime).archive_policy(self.project, key, "solver", solver,
                                                               [family], rows, parent=parent), "frontier")

    def activate(self, key):
        authorize_policy(self.store, self.project, key, human="human:operator", independent=True)

    def run_solver(self, key, policy):
        run = self.ordinary()
        snap = self.store.setting("run-solver:" + run["id"])
        self.assertEqual(snap["id"], key)
        self.assertEqual(snap["policy"], policy.to_dict())
        self.assertEqual(snap["fingerprint"], policy_fingerprint(policy))
        self.assertEqual(snap["compat_digest"], compatibility(json.loads(run["config"])))
        self.assertEqual(observatory.summary(self.runtime, self.runtime.project(self.project))
                         ["track"]["run"]["solver_policy"], snap)
        result = json.loads(run["result"])
        if policy.hypothesis_limit == 2:
            search = result["hypothesis_search"]
            self.assertEqual(search["branch"], "A")
            self.assertEqual(search["gate"]["decision"], "stop")
            self.assertEqual(search["gate"]["reason"], "passed")
            self.assertEqual(search["gate"]["source"], "host")
            self.assertEqual(self.store.query("SELECT branch_label FROM hypothesis_runs WHERE run=?", (run["id"],)),
                             [{"branch_label": "A"}])
        else:
            self.assertNotIn("hypothesis_search", result)
        return run["id"], snap

    def test_ordinary_run_activation_restart_drift_frozen_snapshot_and_rollback(self):
        base = SolverPolicy()
        first = replace(base, hypothesis_limit=2)
        second = replace(first, memory_drop_prob=.15)
        self.archive("v1", first)
        with self.assertRaises(PermissionError):
            authorize_policy(self.store, self.project, "v1", human="human:operator")
        self.run_solver(None, base)
        self.activate("v1")
        self.run_solver("v1", first)
        self.restart()
        self.run_solver("v1", first)
        self.archive("v2", second, "v1", family="math")
        self.activate("v2")
        fact = self.runtime.knowledge.record(self.project, "repository_fact", "Addition", "Preserve signs",
                                             branch="main", snapshot=self.repo, paths=["calculator.py"])
        run, snap = self.run_solver("v2", second)
        self.assertEqual(snap["parent_id"], snap["rollback_parent"])
        self.assertEqual(snap["parent_id"], "v1")
        self.assertEqual(self.store.one("SELECT assignment_prob FROM memory_exposures WHERE run=? AND item_id=?",
                                        (run, fact)), {"assignment_prob": .85})
        self.runtime.configure({"review": {"block_on": "high"}}, self.project)
        self.run_solver(None, base)
        self.runtime.configure({"review": {"block_on": "medium"}}, self.project)
        self.assertEqual(rollback_policy(self.store, self.project, "v2", hard_regression="contract"), "v1")
        self.restart()
        self.run_solver("v1", first)
        self.assertIsNone(rollback_policy(self.store, self.project, "v1", hard_regression="safety"))
        self.run_solver(None, base)
        self.assertEqual(self.store.setting("run-solver:" + run), snap)
        self.assertEqual(active_solver_policy(self.store, self.project, snap["compat_digest"], run_id=run), second)
        policies, edges = self.graph()
        self.assertEqual(policies["v2"]["restored_parent"], "v1")
        self.assertIn(dict(source="policy:v2", target="policy:v1", kind="policy_rollback"), edges)

    def test_inactive_coordinates_readable_but_never_searchable_or_activatable(self):
        base = SolverPolicy()
        old = base.to_dict()
        old.pop("memory_drop_prob")
        self.assertEqual(SolverPolicy.from_json(encode(old)), base)
        inactive = dict(localization_mode="traceback_only", diagnostic_mode="l0_only", retry_policy="fast_local",
                        route_policy_id="cost_first", guidance_ids=("verified",))
        self.assertEqual(ACTIVE_MUTABLE_FIELDS, set(vars(base)) - set(inactive))
        self.assertEqual(set(POLICY_SPACE), ACTIVE_MUTABLE_FIELDS)
        self.assertEqual({k for variant in adjacent_mutations(base, verified_guidance_ids={"verified"})
                          for k in vars(base) if getattr(base, k) != getattr(variant, k)}, ACTIVE_MUTABLE_FIELDS)
        for key, value in inactive.items():
            legacy = replace(base, **{key: value})
            self.assertEqual(SolverPolicy.from_json(legacy.to_json()), legacy)
            with self.assertRaisesRegex(ValueError, "production consumer"):
                mutate_policy(base, key, value, verified_guidance_ids={"verified"})
            with self.assertRaisesRegex(ValueError, "production consumer"):
                Evolution.validate_solver_candidate(base, legacy, verified_guidance_ids={"verified"})
            # Even the generic archive cannot turn a historical no-op into a live solver.
            archive_policy(self.store, replace(policy(key, self.project), kind="solver", diff=legacy.to_dict()))
            with self.assertRaisesRegex(ValueError, "production consumer"):
                self.activate(key)

    def test_invalid_approval_and_changed_payload_fail_closed(self):
        solver = SolverPolicy(context_budget=16)
        digest = compatibility(self.runtime.config(self.project))
        self.archive("signed", solver)
        self.activate("signed")
        self.assertEqual(active_solver_policy(self.store, self.project, digest), solver)
        self.assertEqual(active_solver_policy(self.store, "other", digest), SolverPolicy())
        self.store.execute("UPDATE pareto_policies SET diff_json=? WHERE id='signed'",
                           (SolverPolicy(graph_hops=2).to_json(),))
        self.assertEqual(active_solver_policy(self.store, self.project, digest), SolverPolicy())
        self.store.execute("UPDATE pareto_policies SET diff_json=?,promotion_auth_json='{}' WHERE id='signed'",
                           (solver.to_json(),))
        self.assertEqual(active_solver_policy(self.store, self.project, digest), SolverPolicy())

    def test_unsupported_h1_falls_back_without_weakening_the_planning_gate(self):
        self.archive("dual", SolverPolicy(hypothesis_limit=2))
        self.activate("dual")
        task = self.runtime.goal(self.project, "Fix calculator.py addition")
        self.runtime.pause(self.project, False)
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(task, run["task"])
        run["_hypothesis_search"] = {"h1": dict(hypothesis_id="one", root_symbols=["add"],
                                               causal_claim="Wrong operator", supporting_evidence=[])}
        self.runtime.process(run)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "awaiting_approval", row["result"])
        self.assertEqual(json.loads(row["result"])["hypothesis_search"]["gate"]["reason"], "missing_h1_evidence")
        self.assertTrue(self.store.one("SELECT 1 FROM events WHERE kind='hypothesis_gate' AND run=?", (run["id"],)))


class LocalTransport(CodexAgent):
    """Substitute the provider only. Keep dispatch, reservations, host checks and settlement real."""
    def __init__(self, store):
        super().__init__(store)
        self.responses = FakeAgent()
        self.before_transport = []
        self.wrong_operator = False

    def _invoke(self, role, prompt, workspace, project, run, config, cancel=None, protected=()):
        choice = config["models"][role]
        self.before_transport.append(self.store.one(
            "SELECT o.id,o.predicted_probability,o.passed,o.settled FROM routing_difficulty_observations o "
            "JOIN routing_decisions d ON o.decision_id=d.id WHERE o.run=? AND d.role=? ORDER BY o.created DESC",
            (run, role)))
        call = self.store.reserve_call(project, run, role, choice, config)
        response = self.responses.invoke(role, prompt, workspace, project, run, config, cancel, protected)
        if role == "implementation" and self.wrong_operator:
            (workspace / "calculator.py").write_text("def add(a, b):\n    return a * b\n")
        self.store.record_usage(call, run, {"tokens": 200, "usage_known": True}, .75)
        return response


class DifficultyTest(LiveProject):
    def setUp(self):
        super().setUp()
        self.transport = LocalTransport(self.store)
        self.runtime.agent = self.transport
        provider = {"id": "fixture_api", "name": "Loopback", "base_url": "https://example.invalid/v1",
                    "protocol": "chat_completions", "env_key": "", "credential": "none"}
        self.models = {role: {"provider": provider["id"], "model": "shared", "effort": effort,
                              "fallback": {"provider": provider["id"], "model": "other", "effort": "medium"}}
                       for role, effort in (("planning", "high"), ("implementation", "max"), ("review", "low"))}
        self.runtime.configure({"providers": [provider], "models": self.models}, self.project)

    def samples(self, run):
        rows = self.store.query("SELECT * FROM routing_difficulty_observations WHERE run=? ORDER BY id", (run,))
        self.assertTrue(rows)
        return rows

    def test_observe_only_before_dispatch_verification_then_human_rejection(self):
        run = self.ordinary()
        calls = self.store.query("SELECT role,provider,model,effort FROM calls WHERE run=?", (run["id"],))
        self.assertTrue({"planning", "review", "implementation"} <= {c["role"] for c in calls})
        for c in calls:
            configured = self.models["planning" if c["role"] == "acceptance" else c["role"]]
            self.assertEqual({k: c[k] for k in ("provider", "model", "effort")},
                             {k: configured[k] for k in ("provider", "model", "effort")})
        before = self.transport.before_transport
        self.assertTrue(all(r and r["predicted_probability"] == .5 and r["passed"] is None
                            and r["settled"] is None for r in before))
        samples = self.samples(run["id"])
        self.assertEqual(len(samples), len(calls))
        self.assertEqual({r["id"] for r in before}, {s["id"] for s in samples})
        self.assertEqual({tuple(json.loads(s["model_key"])) for s in samples},
                         {(c["role"], c["provider"], c["model"], c["effort"]) for c in calls})
        for sample in samples:
            self.assertEqual((sample["passed"], sample["verification_passed"], sample["terminal_outcome"]),
                             (1, 1, "verified"))
            self.assertEqual((sample["assignment_prob"], sample["is_eval_pool"]), (1, 0))
            self.assertEqual(sample["latency_seconds"], .75)
            self.assertIsNone(sample["marginal_cost"])
            features = json.loads(sample["features_json"])
            self.assertEqual(set(features), set(routing.PRECALL_FEATURES))
            self.assertGreater(features["log_files"], 0)
            self.assertEqual(features["test_availability"], 1)
        self.assertFalse(self.store.query("SELECT 1 FROM settings WHERE key LIKE 'routing-review:%'"))
        self.restart()
        self.runtime.cancel_task(run["task"])
        after = self.samples(run["id"])
        self.assertEqual([r["id"] for r in samples], [r["id"] for r in after])
        for row in after:
            self.assertEqual((row["passed"], row["verification_passed"], row["outcome_source"],
                              row["terminal_outcome"]), (0, 1, "human_action", "rejected"))
        projected = observatory.summary(self.runtime, self.runtime.project(self.project))["difficulty_observations"]
        self.assertEqual(len(projected), len(samples))
        self.assertTrue(all(r["mode"] == "observe_only" and r["terminal_outcome"] == "rejected" for r in projected))
        self.assertNotIn("calculator.py", encode(projected))
        self.assertEqual(observatory._difficulty_observations(self.store, "other"), [])

    def test_adoption_reversal_and_duplicate_polling(self):
        run = self.ordinary()["id"]
        self.runtime.deliver(run)
        self.assertEqual({s["terminal_outcome"] for s in self.samples(run)}, {"adopted"})
        routing.observe_terminal(self.store, self.project, run, "reverted")
        after = self.samples(run)
        routing.observe_terminal(self.store, self.project, run, "reverted")
        self.assertEqual(after, self.samples(run))
        self.assertTrue(all(r["passed"] == 0 and r["terminal_outcome"] == "reverted" for r in after))

    def test_fixed_check_failure_is_not_a_human_vote(self):
        self.transport.wrong_operator = True
        run = self.ordinary("failed")
        samples = self.samples(run["id"])
        self.assertTrue(all(r["terminal_outcome"] == "verification_failed" and r["passed"] == 0
                            and r["outcome_source"] == "automatic" for r in samples))

    def test_observation_failure_cannot_redirect_an_assignment_or_block_approval(self):
        self.store.execute("CREATE TRIGGER no_forecast BEFORE INSERT ON routing_difficulty_observations "
                           "BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertLogs("adaptive_rsi.adaptive_routing", level="WARNING"):
            run = self.ordinary()
        self.assertFalse(self.store.query("SELECT 1 FROM calls WHERE run=? AND model<>'shared'", (run["id"],)))
        self.assertFalse(self.store.query("SELECT 1 FROM routing_difficulty_observations"))

    def test_warm_randomized_evidence_cannot_switch_even_a_poor_primary(self):
        features = routing.extract_precall_features({"n_files": 3, "test_availability": 1})
        for model, effort, passed in (("shared", "high", False), ("other", "medium", True)):
            key = encode(["planning", "fixture_api", model, effort])
            for i in range(25):
                routing.record_difficulty_observation(self.store, self.project, "eval", str(i), key, features,
                                                      assignment_prob=.5, passed=passed, marginal_cost=.01,
                                                      latency_seconds=1, is_eval_pool=True)
        run = self.ordinary()
        sample = self.store.one("SELECT o.*,d.selected_model FROM routing_difficulty_observations o "
                                "JOIN routing_decisions d ON d.id=o.decision_id WHERE o.run=? AND d.role='planning'",
                                (run["id"],))
        self.assertEqual((sample["selected_model"], sample["cold_start"], sample["passed"]), ("shared", 0, 1))
        self.assertLess(sample["predicted_probability"], .5)
        self.assertEqual(self.store.one("SELECT model,effort FROM calls WHERE run=? AND role='planning'",
                                        (run["id"],)), {"model": "shared", "effort": "high"})
        self.assertEqual(self.store.one("SELECT count(*) AS n FROM routing_difficulty_observations "
                                        "WHERE is_eval_pool=1 AND settled IS NULL")["n"], 50)
