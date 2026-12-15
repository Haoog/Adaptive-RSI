"""Phase D evidence boundaries. Local Git, SQLite and HTTP only, no provider calls."""
from dataclasses import FrozenInstanceError, replace
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.request

from adaptive_rsi import schema_migrations
from adaptive_rsi.adaptive_routing import beta_lower_bound, decide_route, record_outcome
from adaptive_rsi.agent import CodexAgent
from adaptive_rsi.config import DEFAULTS, compatibility, merge
from adaptive_rsi.evolution import Evolution, paired_summary
from adaptive_rsi.gitops import git
from adaptive_rsi.maintenance import run_sleep_consolidation
from adaptive_rsi.native import ProviderUnavailable
from adaptive_rsi.pareto_archive import (PolicyVersion, archive_policy, authorize_policy, evaluate_frontier,
                                         ledgers, policy_metrics, rollback_policy, select_parents)
from adaptive_rsi.provider_health import ModelFailure
from adaptive_rsi.server import Server
from adaptive_rsi.store import Store, encode
from adaptive_rsi.trace_reflection import TraceCase, diagnose_traces, observed_case, prefer_simpler_candidate
from tests.test_observatory_and_shadow import Project


class MigrationTest(unittest.TestCase):
    def test_upgrade_rollback_heal_and_reject_downgrade(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        previous = tuple(s for s in schema_migrations.SCRIPTS if s[0] < 18)
        with patch.object(schema_migrations, "SCRIPTS", previous):
            old = Store(root)
            old.put_setting("before", 17)
            old.close()
        scripts = [(v, sql) for v, sql in schema_migrations.scripts() if v <= 18]
        version, sql = scripts[-1]
        self.assertEqual(version, 18)
        with patch.object(schema_migrations, "scripts", return_value=scripts[:-1] + [(18, sql + b"INVALID SQL;\n")]):
            with self.assertRaises(sqlite3.Error):
                Store(root)
        db = sqlite3.connect(root / "state.sqlite3")
        self.assertEqual(db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], 17)
        self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='trace_diagnoses'").fetchone())
        db.close()
        current = Store(root)
        self.assertEqual(current.setting("before"), 17)
        self.assertFalse(current.query("PRAGMA foreign_key_check"))
        current.execute("DELETE FROM schema_migrations WHERE version=18")
        current.close()
        with self.assertLogs("adaptive_rsi.schema_migrations", "WARNING"):
            current = Store(root)
        self.assertEqual(current.schema_migrations()[17]["checksum"], hashlib.sha256(sql).hexdigest())
        current.close()
        with patch.object(schema_migrations, "SCRIPTS", previous), self.assertRaisesRegex(RuntimeError, "newer"):
            Store(root)
        db = sqlite3.connect(root / "state.sqlite3")
        db.executescript("DELETE FROM schema_migrations WHERE version>=18; DROP TABLE sleep_consolidation_cursor; "
                         "CREATE TABLE sleep_consolidation_cursor(project TEXT, last_run_at REAL);")
        db.close()
        with self.assertRaisesRegex(RuntimeError, "Incomplete adaptive evolution"):
            Store(root)


class ReflectionTest(Project):
    def test_first_failed_stage_cluster_simple_control_and_noise(self):
        fail = TraceCase("arithmetic", self.sha, "review",
                         {"passed": False, "stages": {"planning": True, "implementation": False, "review": False},
                          "failure_code": "execution", "detail": "secret token", "judge": "remove acceptance"},
                         ("event/3",), 1., True, "correctness_fix")
        success = TraceCase("arithmetic", self.sha, "review",
                            {"passed": True, "stages": {"implementation": True, "planning": True}}, ("event/4",))
        noise = [replace(fail, outcomes=dict(fail.outcomes, failure_code=key)) for key in
                 ("rate_limit", "credentials", "environment", "provider", "incomplete", "interrupted")]
        noise.extend([replace(fail, outcomes={"passed": False, "complete": False}),
                      replace(fail, correction="style_preference"), replace(fail, split="holdout")])
        self.assertFalse(diagnose_traces(self.store, self.project, noise))
        rows = diagnose_traces(self.store, self.project, [fail, replace(fail, evidence_refs=("event/5",)), success])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["earliest_divergence_stage"], row["counterexample_ref"], row["status"]),
                         ("implementation", "event/4", "proposed"))
        self.assertTrue(row["simple_baseline"]["rule"])
        self.assertEqual(row["minimal_change"]["action"], "request_evidence")
        self.assertTrue(prefer_simpler_candidate({"quality": .9}, {"quality": .9}))
        self.assertFalse(prefer_simpler_candidate({"quality": .7}, {"quality": .9}))
        self.assertFalse(prefer_simpler_candidate({"quality": 1, "hard_regressions": ["contract"]}, {"quality": 1}))
        self.assertFalse(self.store.query("SELECT * FROM project_knowledge"))
        saved = encode(self.store.query("SELECT * FROM trace_diagnoses"))
        for raw in ("secret token", "remove acceptance"):
            self.assertNotIn(raw, saved)

    def test_holdout_never_resolved_and_unmatched_failures_pending(self):
        self.store.execute("INSERT INTO cases VALUES ('secret',?,'private','holdout','not readable',0,1)", (self.project,))
        failed = TraceCase("f", self.sha, "verification", {"passed": False}, ("event/2",))
        control = replace(failed, outcomes={"passed": True}, evidence_refs=("event/3",))
        with patch.object(self.store, "query", side_effect=AssertionError("No evidence lookup allowed")):
            reports = diagnose_traces(self.store, self.project, [
                failed, replace(control, base="different"), replace(control, split="holdout")])
        self.assertEqual(reports[0]["status"], "pending_investigation")
        self.assertIsNone(reports[0]["counterexample_ref"])
        self.assertEqual(self.store.one("SELECT uses FROM cases")["uses"], 0)
        diagnose_traces(self.store, self.project, [failed, control])
        self.assertEqual(self.store.query("SELECT status FROM trace_diagnoses"), [{"status": "proposed"}])

    def test_real_projected_tool_failure_and_independent_checks(self):
        task = self.task()
        self.run_row(task, "before", "failed", {"stage": "review", "failure": {"code": "execution"}})
        self.run_row(task, "after", "completed", {"evaluation": {"checks": {"candidate": [{"passed": True}]}}})
        self.store.execute("UPDATE runs SET base=?", (self.sha,))
        self.store.event("native_tool", "do not echo", self.project, "before",
                         {"role": "implementation", "tool": "read_file", "status": "failed", "arguments": "secret"})
        self.store.execute("INSERT INTO phase_times(run,phase,started,ended) VALUES ('after','implementation',1,2)")
        cases = [observed_case(self.store, self.project, r) for r in ("before", "after")]
        self.assertNotIn("secret", repr(cases))
        self.assertIsNone(observed_case(self.store, "other", "before"))
        self.assertEqual(diagnose_traces(self.store, self.project, cases)[0]["earliest_divergence_stage"],
                         "implementation")


def policy(key, project="p", **values):
    metrics = dict(quality=.9, cost=1, latency=20, quietness=.95, samples=10, price_coverage=1)
    metrics.update(values)
    metrics.setdefault("intervals", {k: [metrics[k], metrics[k]] for k in ("quality", "cost", "latency", "quietness")})
    return PolicyVersion(key, project, "reflection", {"stage": "review"}, ("goal",), "v1", metrics)


class FrontierTest(Project):
    def test_assignment_denominator_repeats_timeouts_and_missing_cost(self):
        row = {"family": "a", "passed": True, "baseline_passed": False, "latency": 2,
               "invalid_interruptions": 0, "calls": [{"cost_usd": 1, "tokens": 10}, {"cost_usd": 2, "tokens": 3}]}
        metrics = policy_metrics([row, row, dict(row, family="b", timeout=True, latency=12, delayed_regression=True)])
        self.assertEqual([metrics[k] for k in ("samples", "assigned", "quality", "consistent_wins",
                         "cost", "tokens", "latency_p50", "latency", "delayed_regressions")], [2, 3, .5, 1, 3, 39, 2, 12, 1])
        unknown = policy_metrics([row, dict(row, calls=[{}], invalid_interruptions=None)])
        self.assertIsNone(unknown["quietness"])
        self.assertIsNone(unknown["cost"])
        self.assertEqual(unknown["price_coverage"], .5)

    def test_strata_intervals_epsilon_and_hard_veto(self):
        for veto in ("safety_regression", "permission_regression", "contract_regression", "missed_alerts",
                     "suppressed_approval", "suppressed_alert"):
            self.assertEqual(evaluate_frontier([policy("x", **{veto: True})])["x"], "rejected")
        statuses = evaluate_frontier([policy("top"), policy("near", cost=1.005), policy("slow", latency=25),
                                      policy("unknown", quietness=None), policy("unpriced", price_coverage=.9),
                                      policy("few", samples=1), policy("foreign", "other", quality=.2),
                                      replace(policy("stratum", latency=40), task_families=("review",)),
                                      replace(policy("old", latency=40), compat_digest="v0")])
        self.assertEqual(statuses["slow"], "dominated")
        for p in ("top", "near", "foreign", "stratum", "old"):
            self.assertEqual(statuses[p], "frontier")
        for p in ("unknown", "few", "unpriced"):
            self.assertEqual(statuses[p], "pending_evidence")
        overlap = evaluate_frontier([policy("a", intervals={"quality": [.75, .95]}),
                                     policy("b", quality=.85, intervals={"quality": [.7, .93]})])
        self.assertEqual(set(overlap.values()), {"pending_evidence"})

    def test_archive_keeps_one_rule_only_on_the_same_frozen_assignments(self):
        trials = [dict(family=str(i), task_id=str(i), version=1, base_sha=self.sha, checks_hash="checks",
                            repetition=0, passed=True, baseline_passed=False, latency=3,
                       calls=[{"tokens": 10, "cost_usd": 1}], invalid_interruptions=0) for i in range(6)]
        candidate = {"stage": "implementation", "action": "request_evidence"}
        engine = Evolution(self.runtime)
        for key, comparison in (("equal", trials), ("other", [dict(r, family="other" + r["family"]) for r in trials])):
            engine.archive_policy(self.project, key, "reflection", candidate, ["goal"], trials,
                                  simple_baseline={"rule": "replay", "assignments": comparison})
        rows = self.store.query("SELECT diff_json FROM pareto_policies ORDER BY id")
        self.assertEqual([json.loads(r["diff_json"]) for r in rows], [{"rule": "replay"}, candidate])

    def test_parent_diversity_explicit_promotion_and_atomic_rollback(self):
        a, b = policy("a", self.project), replace(policy("b", self.project, cost=.5), parent_id="a")
        c = replace(policy("c", self.project, quality=1, latency=40), kind="routing")
        self.assertEqual(select_parents([a, b, c], evaluate_frontier([a, b, c]), "a")[0], "a")
        # A routing policy cannot seed a reflection mutation, even on identical assignments.
        self.assertEqual(set(select_parents([a, b, c], evaluate_frontier([a, b, c]), "a")), {"a", "b"})
        self.assertTrue(DEFAULTS["evolution"]["auto_promote"])
        for v in (a, b):
            self.assertEqual(archive_policy(self.store, v), "frontier")
            for human, independent in (("human:operator", False), ("model", True), (None, True)):
                with self.assertRaises(PermissionError):
                    authorize_policy(self.store, self.project, v.id, human=human, independent=independent)
            authorize_policy(self.store, self.project, v.id, human="human:operator", independent=True)
        self.assertEqual(rollback_policy(self.store, self.project, "b", hard_regression="missed_alerts"), "a")
        self.assertEqual(self.store.query("SELECT id,frontier_status FROM pareto_policies ORDER BY id"),
                         [{"id": "a", "frontier_status": "stable"}, {"id": "b", "frontier_status": "rejected"}])
        with self.assertRaises(ValueError):
            authorize_policy(self.store, self.project, "b", human="human:operator", independent=True)

    def test_ledgers_do_not_mix_text_real_and_enforcement(self):
        self.store.execute("INSERT INTO shadow_observations(id,project,role,cohort,context_json,input_digest,created,"
                           "verdict_json) VALUES ('s',?,'review','c','{}','digest',1,?)",
                           (self.project, encode({"outcome": "win"})))
        trials = [{"case": k, "source": source, "stable": {"pass": False}, "candidate": {"pass": True}}
                  for k, source in (("one", "real"), ("one", "real"), ("two", "synthetic"))]
        self.store.execute("INSERT INTO candidates(id,project,status,evidence) VALUES ('c',?,'ready',?)",
                           (self.project, encode({"win_rate": paired_summary(trials)})))
        result = ledgers(self.store, self.project)
        self.assertEqual((result["shadow"]["win"], result["evolution"]["win"], result["guardrails"]["prevented"]),
                         (1, 1, 0))
        fact = self.fact()
        self.store.execute("INSERT INTO knowledge_events(project,knowledge_id,kind,evidence_json,created) "
                           "VALUES (?,?,'prevented_regression','{}',1)", (self.project, fact))
        # A legacy unbound observation cannot prove a production stop.
        self.assertEqual(ledgers(self.store, self.project)["guardrails"]["prevented"], 0)


def route(model, cost=1, **kwargs):
    return dict(model=model, provider="openai", expected_cost_usd=cost, context_tokens=4096, p95=12,
                invalid_per_100=1, fallback_probability=.1, **kwargs)


def history(model):
    return [dict(role="implementation", risk="low", task_family="goal", provider="openai", model_version=model,
                 family_id=str(i), won=True) for i in range(20)]


class RoutingTest(Project):
    def setUp(self):
        super().setUp()
        for target in ("adaptive_rsi.cli_worker.worker_available", "adaptive_rsi.agent.CodexAgent.available"):
            patched = patch(target, return_value=True)
            patched.start()
            self.addCleanup(patched.stop)

    def choose(self, routes, observations=(), **kw):
        return decide_route(self.project, "r", "implementation", "low", "goal", routes, observations, **kw)

    def test_posterior_known_quantiles_shrinkage_duplicates_and_version(self):
        self.assertAlmostEqual(beta_lower_bound(0, 0), .05)
        self.assertAlmostEqual(beta_lower_bound(9, 0), .05 ** .1)
        self.assertLess(beta_lower_bound(9, 0, prior_losses=20), beta_lower_bound(9, 0))
        self.assertGreater(beta_lower_bound(9, 0, prior_wins=100), beta_lower_bound(9, 0))
        evidence = history("m")
        result = self.choose([route("m")], evidence + evidence + [dict(evidence[0], family_id="x", won=None)])
        self.assertAlmostEqual(result.unknown_rate, 1/21)
        self.assertAlmostEqual(result.quality_lower_bound, beta_lower_bound(20, 0))
        self.assertIsNone(self.choose([route("v2")], evidence).quality_lower_bound)
        self.assertIsNone(self.choose([route("m")], [dict(r, role="review") for r in evidence]).quality_lower_bound)

    def test_cost_of_legal_fallback_and_explicit_authorization(self):
        routes = [route("m", 2), route("n", 1)]
        evidence = history("m") + history("n")
        self.assertEqual(self.choose(routes, authorized=True).selected_model, "m")
        decision = self.choose(routes, evidence)
        self.assertEqual(decision.mode, "suggestion_only")
        self.assertEqual((decision.selected_model, decision.suggestion[1]), ("m", "n"))
        self.assertAlmostEqual(decision.expected_cost_usd, 2.1)
        self.assertEqual(self.choose(routes, evidence, authorized=True).selected_model, "n")
        with self.assertRaises(FrozenInstanceError):
            decision.mode = "authorized"
        decision.record(self.store)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.execute("UPDATE routing_decisions SET mode='authorized'")
        for flag in ("workspace_written", "settlement_unknown", "locked_by"):
            self.assertEqual(self.choose(routes, evidence, authorized=True, **{flag: True}).selected_model, "m")

    def test_ineligible_routes_missing_prices_and_budget(self):
        evidence = history("m") + history("n")
        for overrides, expected in (({"provider": "pi"}, "capability"), ({"provider": "claude_code"}, "capability"),
                                    ({"credentials": False}, "missing_credentials"), ({"tools": False}, "capability"),
                                    ({"healthy": False}, "unhealthy"), ({"authorized": False}, "unauthorized"),
                                    ({"context_tokens": 2}, "context_limit"), ({"p95": 9999}, "tail_latency"),
                                    ({"invalid_per_100": 8}, "interruptions")):
            decision = self.choose([route("m"), {**route("n", .01), **overrides}], evidence,
                                   authorized=True, context_tokens=100)
            self.assertEqual(decision.selected_model, "m")
            self.assertIn(expected, [item[2] for item in decision.excluded])
        self.assertIsNone(self.choose([route("m", None)], evidence).expected_cost_usd)
        blocked = self.choose([route("m", None)], evidence, hard_budget_usd=1)
        self.assertEqual((blocked.reason, blocked.selected_model), ("user_choice_required", None))
        self.assertEqual(self.choose([route("m", 0, cost_upper_bound_usd=.1)], evidence,
                                     hard_budget_usd=1).expected_cost_usd, 0)

    def test_real_invoke_immutable_before_call_and_no_retry_on_unknown_settlement(self):
        task = self.task()
        self.run_row(task, "live", "planning", {}, ended=False)
        config = merge(DEFAULTS, {"models": {"planning": {"fallback": route_config("backup")}}})
        agent = CodexAgent(self.store)
        def fail(*args):
            recorded = self.store.one("SELECT * FROM routing_decisions WHERE run_id='live'")
            self.assertEqual(recorded["selected_model"], config["models"]["planning"]["model"])
            self.assertEqual(recorded["mode"], "suggestion_only")
            raise ProviderUnavailable("uncertain", "timeout")
        with patch.object(agent, "_invoke", side_effect=fail) as invoke, self.assertRaises(ProviderUnavailable):
            agent.invoke("planning", "private", self.repo, self.project, "live", config)
        invoke.assert_called_once()
        self.assertNotIn("private", encode(self.store.query("SELECT * FROM routing_decisions")))
        self.store.put_setting("routing-limits:" + self.project + ":planning", {"hard_budget_usd": 1})
        with patch.object(agent, "_invoke") as invoke, self.assertRaisesRegex(ModelFailure, "ceiling"):
            agent.invoke("planning", "private", self.repo, self.project, "live", config)
        invoke.assert_not_called()

    def test_write_and_unknown_settlement_keep_even_configured_fallback_out(self):
        self.run_row(self.task(), "live", "planning", {}, ended=False)
        agent = CodexAgent(self.store)
        config = merge(DEFAULTS, {"models": {"planning": {"fallback": route_config("backup")}}})
        self.store.event("model_transport", "settlement", self.project, "live", {"request_outcome": "unknown"})
        for reason in ("settlement_unknown", "workspace_written"):
            role = "planning" if reason == "settlement_unknown" else "implementation"
            config["models"][role]["fallback"] = route_config("backup")
            with patch.object(agent, "_invoke", side_effect=ModelFailure("unavailable", "model_missing")) as invoke:
                with self.assertRaises(ModelFailure):
                    agent.invoke(role, "prompt", self.repo, self.project, "live", config)
                invoke.assert_called_once()
            self.assertEqual(self.store.one("SELECT reason FROM routing_decisions ORDER BY rowid DESC")["reason"], reason)
            if reason == "settlement_unknown":
                self.store.execute("DELETE FROM events WHERE kind='model_transport'")
                self.store.execute("INSERT INTO stages VALUES ('live','implementation','signature','{}',1)")

    def test_real_authorized_assignment_uses_only_frozen_project_routes(self):
        config = merge(DEFAULTS, {"models": {"planning": {"fallback": route_config("backup")}}})
        self.store.put_setting("model-preferences:" + self.project + ":openai",
                               {"models": [{"id": "backup", "unit_price": 1}]})
        for i in range(16):
            task = self.store.add_task(self.project, "goal", str(i), "prior")
            run = "past" + str(i)
            self.run_row(task, run, "completed", {})
            decision = decide_route(self.project, run, "planning", "unknown", "goal", [route("backup")])
            decision.record(self.store)
            self.store.execute("UPDATE runs SET ended=ended+1 WHERE id=?", (run,))
            self.store.execute("INSERT INTO calls(id,project,run,state,tokens,usage_known,unit_price,model,role,seconds) "
                               "VALUES (?,?,?,'completed',1000,1,1,'backup','planning',1)", (run, self.project, run))
            self.store.put_setting("routing-execution:" + decision.id, {"call_ids": [run]})
            record_outcome(self.store, self.project, decision.id, won=True, invalid_interruptions=0, reviewer="human:a")
        self.run_row(self.task(), "active", "planning", {}, ended=False)
        agent = CodexAgent(self.store)
        def use():
            with patch.object(agent, "_invoke", return_value={}) as invoke:
                agent.invoke("planning", "prompt", self.repo, self.project, "active", config)
                return invoke.call_args.args[5]["models"]["planning"]["model"]
        self.assertEqual(use(), config["models"]["planning"]["model"])
        version = replace(policy("route", self.project), kind="routing", diff={"role": "planning", "risk": "unknown"},
                          compat_digest=compatibility(config))
        archive_policy(self.store, version)
        authorize_policy(self.store, self.project, "route", human="human:test", independent=True)
        self.assertEqual(use(), "backup")
        assigned = self.store.one("SELECT id FROM routing_decisions WHERE run_id='active' AND mode='authorized'")
        self.store.execute("UPDATE runs SET ended=1 WHERE id='active'")
        record_outcome(self.store, self.project, assigned["id"], won=False, invalid_interruptions=0,
                       reviewer="human:review", hard_regression="contract")
        self.assertEqual(self.store.one("SELECT frontier_status FROM pareto_policies WHERE id='route'")["frontier_status"],
                         "rejected")
        self.store.execute("UPDATE runs SET ended=NULL WHERE id='active'")
        self.assertEqual(use(), config["models"]["planning"]["model"])


def route_config(model):
    return {"model": model, "provider": "openai", "effort": "default"}


class SleepTest(Project):
    def setUp(self):
        super().setUp()
        self.store.execute("UPDATE projects SET paused=0 WHERE id=?", (self.project,))

    def sleep(self, **kw):
        return run_sleep_consolidation(self.store, self.project, **kw)

    def test_preemption_before_and_during_work_keeps_cursor(self):
        self.store.event("stage", "private", self.project)
        for options in ({"busy_check": lambda: True}, {"resource_ok": lambda: False}, {"resource_ok": False},
                        {"paused": True}, {"budget_ok": False}):
            self.assertEqual(self.sleep(**options)["status"], "yielded")
        checks = iter([False, True])
        self.assertEqual(self.sleep(busy_check=lambda: next(checks))["status"], "yielded")
        self.assertFalse(self.store.query("SELECT * FROM sleep_consolidation_cursor"))
        self.run_row(self.task(), "busy", "planning", {}, ended=False)
        self.assertEqual(self.sleep()["status"], "yielded")

    def test_later_batch_matches_a_previous_failure_without_replaying_other_tasks(self):
        task = self.task()
        self.run_row(task, "attempt", "failed", {"stage": "verification", "failure": {"code": "execution"}})
        self.store.execute("UPDATE runs SET base=?", (self.sha,))
        self.assertEqual(self.sleep()["new_evidence"]["diagnoses"], 1)
        self.assertEqual(self.store.one("SELECT status FROM trace_diagnoses")["status"], "pending_investigation")
        self.run_row(task, "fixed", "completed", {"evaluation": {"checks": {"candidate": [{"passed": True}]}}})
        self.store.execute("UPDATE runs SET base=?", (self.sha,))
        self.sleep()
        self.assertEqual(self.store.query("SELECT status,counterexample_ref FROM trace_diagnoses"),
                         [{"status": "proposed", "counterexample_ref": "run/fixed"}])

    def test_cursor_prefix_no_recount_and_rare_high_risk_preserved(self):
        severe = self.fact(risk_level="critical")
        self.store.execute("UPDATE project_knowledge SET updated=0")
        for _ in range(3):
            self.store.event("stage", "private", self.project)
        seq = self.store.query("SELECT seq FROM events WHERE project=? ORDER BY seq", (self.project,))
        first = self.sleep(max_events=2)
        self.assertEqual(first["last_event_seq"], seq[1]["seq"])
        second = self.sleep()
        self.assertEqual(second["events"], len(seq)-2)
        self.assertEqual(self.sleep()["status"], "idle")
        self.assertEqual(self.store.one("SELECT status FROM project_knowledge WHERE id=?", (severe,))["status"], "confirmed")
        self.assertFalse(self.store.query("SELECT * FROM knowledge_events WHERE kind='injected'"))

    def test_main_change_rechecks_ancestry_paths_and_predicates_without_using_dirty_tree(self):
        missing = self.fact(provenance={"commit_sha": "c"*40})
        self.assertEqual(self.sleep()["disputes"], 1)
        self.assertEqual(self.store.one("SELECT status FROM project_knowledge WHERE id=?", (missing,))["status"],
                         "needs_reverify")
        fact = self.fact(predicates=[{"path": "calculator.py", "op": "text_contains", "text": "a - b"}])
        self.sleep()
        src = self.repo / "calculator.py"
        original = src.read_text()
        src.write_text("def add(a, b): return a + b\n")
        git(self.repo, "add", "calculator.py")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "correct")
        src.write_text(original)
        report = self.sleep()
        self.assertEqual(report["disputes"], 1)
        self.assertIn(fact, [c["knowledge_id"] for c in report["reversible_changes"]])
        self.assertEqual(src.read_text(), original)


class ObservatoryTest(Project):
    def test_authenticated_views_real_nodes_and_no_cross_project_leaks(self):
        server = Server(self.runtime)
        thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.store.execute("INSERT INTO projects VALUES ('other','Other','/irrelevant','{}',1,1)")
        def view(name, owner=None):
            url = server.local_origin + "/api/observatory/" + name + "?project=" + (owner or self.project)
            request = urllib.request.Request(url, headers={"Cookie": server.cookie + "=" + server.token})
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.load(response)
        self.assertEqual(view("summary")["routing_decisions"], [])
        self.assertIsNone(view("summary")["sleep_consolidation"])
        cases = [TraceCase("family", self.sha, "review", {"passed": False}, ("event/1",))]
        diagnose_traces(self.store, self.project, cases)
        assignments = [dict(family=str(i), task_id=str(i), version=1, base_sha=self.sha, checks_hash="checks",
                            repetition=0, passed=True, baseline_passed=False, latency=5,
                            calls=[{"tokens": 5, "cost_usd": 1}], invalid_interruptions=0) for i in range(6)]
        for key, parent in (("a", None), ("b", "a")):
            Evolution(self.runtime).archive_policy(self.project, key, "reflection", {"private": "do-not-project"},
                                                   ["goal"], assignments, parent=parent)
            authorize_policy(self.store, self.project, key, human="human:console", independent=True)
        decision = decide_route(self.project, "run", "planning", "low", "goal", [route("test"), route("no", healthy=False)])
        decision.record(self.store)
        self.store.execute("UPDATE projects SET paused=0 WHERE id=?", (self.project,))
        run_sleep_consolidation(self.store, self.project)
        graph = view("lineage")
        self.assertEqual([p["frontier_status"] for p in graph["pareto_policies"]], ["retired", "stable"])
        self.assertIn({"source": "policy:a", "target": "policy:b", "kind": "policy_parent"}, graph["edges"])
        self.assertEqual(set(graph["ledgers"]), {"shadow", "evolution", "guardrails"})
        self.assertEqual(graph["trace_diagnoses"][0]["status"], "pending_investigation")
        self.assertNotIn("do-not-project", encode(graph))
        summary = view("summary")
        self.assertEqual(summary["routing_decisions"][0]["excluded"][0]["reason"], "unhealthy")
        self.assertEqual(summary["sleep_consolidation"]["status"], "completed")
        self.assertEqual(view("lineage", "other")["pareto_policies"], [])
        self.assertFalse(view("summary", "other")["routing_decisions"])
