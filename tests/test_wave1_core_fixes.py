"""Wave 1 contracts. Real SQLite, Git, host pipeline and assignment receipts, no paid calls."""
from dataclasses import FrozenInstanceError, replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from adaptive_rsi import __version__, adaptive_routing as routing, observatory, readiness
from adaptive_rsi.agent import CodexAgent
from adaptive_rsi.config import DEFAULTS, compatibility, merge
from adaptive_rsi.evolution import Evolution, FrozenCase, paired_bootstrap
from adaptive_rsi.gitops import git, snapshot
from adaptive_rsi.learning import Guardrails
from adaptive_rsi.pareto_archive import PolicyVersion, evaluate_frontier, policy_metrics, select_parents
from adaptive_rsi.pipeline import replay_snapshot
from adaptive_rsi.provider_health import ModelFailure
from adaptive_rsi.store import encode
from tests.test_observatory_and_shadow import Project
from tests.test_runtime import CHECKS


ROOT = Path(__file__).resolve().parents[1]


class DesktopTest(unittest.TestCase):
    def test_product_identity(self):
        ui = ROOT / "desktop/ui"
        self.assertIn("<title>Adaptive RSI</title>", (ui / "index.html").read_text())
        for path in [ui / "index.html", *ui.glob("src/**/*.svelte"), *ui.glob("src/**/*.ts")]:
            self.assertNotRegex(path.read_text(), "刻度|Vernier", path)
        self.assertEqual((ui / "src/lib/i18n.ts").read_text().count("brand: 'Adaptive RSI'"), 2)
        app = (ui / "src/App.svelte").read_text()
        self.assertIn("<b>{t.brand}</b>", app)
        self.assertNotIn("<span>Adaptive RSI</span>", app)
        self.assertEqual(__version__, "0.6.0")
        self.assertIn('\nversion = "0.6.0"\n', (ROOT / "pyproject.toml").read_text())
        for name in ("update.json", "plugin.json"):
            self.assertEqual(json.loads((ROOT / name).read_text())["version"], __version__)
        for name in ("CHANGELOG.md", "CHANGELOG.en.md"):
            self.assertIn("\n## 0.6.0\n", (ROOT / name).read_text())

    @unittest.skipUnless(shutil.which("node"), "Node is required for desktop configuration")
    def test_bundle_and_classic(self):
        command = """
import {buildConfig} from './desktop/scripts/build-config.mjs';
const source = '__version__ = "0.6.0"';
console.log(JSON.stringify([{}, {RSI_DESKTOP_UI: 'classic'}].map(
    env => buildConfig(source, env, 'darwin').config.build.frontendDist)));
"""
        output = subprocess.check_output(["node", "--input-type=module", "-e", command], cwd=ROOT)
        self.assertEqual(json.loads(output), ["../ui/dist", "../../adaptive_rsi/web"])
        for workflow in ("desktop", "release", "release-verify"):
            text = (ROOT / (".github/workflows/" + workflow + ".yml")).read_text()
            self.assertLess(text.index("npm ci --ignore-scripts --prefix desktop/ui"),
                            text.index("npm run --prefix desktop build"))


def policy(key, scores, diff=None):
    values = dict(zip(("quality", "cost", "latency", "quietness"), scores))
    intervals = {k: [v, v] for k, v in values.items()}
    return PolicyVersion(key, "p", "strategy", diff or {"name": key}, ("family",), "env",
                         {**values, "intervals": intervals, "samples": 12, "price_coverage": 1})


class MathematicsTest(unittest.TestCase):
    def test_old_three_cycle_and_transitive_chain(self):
        # In maximization coordinates the edge deltas are permutations of (.016,-.008,-.008).
        a = policy("a", (.5, .5, .5, .8))
        b = policy("b", (.516, .508, .508, .8))
        c = policy("c", (.508, .492, .516, .8))
        for order in ([a, b, c], [b, c, a], [c, a, b]):
            self.assertEqual(set(evaluate_frontier(order).values()), {"frontier"})
        better = policy("d", (.6, .4, .4, .8))
        best = policy("e", (.7, .3, .3, .8))
        self.assertEqual(evaluate_frontier([a, better, best]), {"a": "dominated", "d": "dominated", "e": "frontier"})
        missing = {**a.metrics["intervals"], "cost": [None, .5]}
        for bounds in (missing, {}, {"quality": [.4, .6]}):
            self.assertEqual(evaluate_frontier([replace(a, metrics={**a.metrics, "intervals": bounds})])["a"],
                             "pending_evidence")
        overlapping = {**better.metrics["intervals"], "quality": [.48, .7]}
        rival = replace(better, metrics={**better.metrics, "intervals": overlapping})
        self.assertEqual(evaluate_frontier([a, rival])["a"], "frontier")
        simple = replace(better, id="simple", diff={"x": 1})
        peers = [a, simple, replace(better, diff={"long": ["a", "b", "c"]})]
        self.assertEqual(select_parents(peers, evaluate_frontier(peers), "a"), ["a", "simple"])

    def test_assignment_identity_and_family_bootstrap(self):
        row = dict(family="a", task_id="task", version=2, requirement_hash="r", base_sha="b",
                   checks_hash="c", repetition=0)
        digest = policy_metrics([row])["assignment_digest"]
        for key in row:
            self.assertNotEqual(policy_metrics([{**row, key: "changed"}])["assignment_digest"], digest, key)
        other = dict(row, repetition=1)
        self.assertEqual(policy_metrics([row, other])["assignment_digest"],
                         policy_metrics([other, row])["assignment_digest"])
        win = dict(family="a", stable={"pass": False}, candidate={"pass": True})
        tie = dict(win, candidate={"pass": False})
        loss = dict(win, family="b", stable={"pass": True}, candidate={"pass": False})
        report = paired_bootstrap([win, tie, loss], {"a": 3, "b": 1})
        self.assertEqual((report["estimate"], report["families"], report["interval"]), (.125, 2, [-1, .5]))
        self.assertEqual(report, paired_bootstrap([win, tie] * 20 + [loss], {"a": 3, "b": 1}))
        self.assertIsNone(paired_bootstrap([win, dict(loss, candidate={})])["estimate"])
        with self.assertRaises(ValueError):
            paired_bootstrap([win], {"a": 0})


def route(model, provider="openai"):
    return {"provider": provider, "model": model, "effort": "default"}


class RoutingTest(Project):
    def setUp(self):
        super().setUp()
        self.run_row(self.task(), "live", "planning", {}, ended=False)
        self.agent = CodexAgent(self.store)
        # Only the transport is a fixture. No CLI installation is required.
        for target in ("adaptive_rsi.cli_worker.worker_available", "adaptive_rsi.agent.CodexAgent.available"):
            patched = patch(target, return_value=True)
            patched.start()
            self.addCleanup(patched.stop)

    def test_credential_fallback_admission_agrees_and_lock_requires_operator(self):
        config = merge(DEFAULTS, {"providers": [{"id": "cloud", "name": "Cloud", "protocol": "responses",
                       "base_url": "https://example.invalid/v1", "env_key": "RSI_UNSET_TEST_KEY"}],
                       "models": {"planning": {**route("first", "cloud"), "fallback": route("second", "ollama")}}})
        def inspect():
            items = readiness.inspect(self.runtime, self.runtime.project(self.project), config, run="live")["items"]
            return next(item for item in items if item.get("role") == "planning")
        with patch.dict(os.environ, {"RSI_UNSET_TEST_KEY": ""}), patch.object(self.agent, "_invoke", return_value={}) as invoke:
            preflight = inspect()
            self.assertTrue(preflight["ready"] and preflight["using_fallback"] and preflight["fallback_allowed"])
            self.agent.invoke("planning", "prompt", self.repo, self.project, "live", config)
            actual = invoke.call_args.args[5]["models"]["planning"]
            self.assertEqual((actual["model"], preflight["model"]), ("second", "second"))
            decision = observatory._routing_decisions(self.store, self.project)[0]
            self.assertEqual((decision["reason"], decision["fallback_reason"]), ("configured_fallback", "missing_credentials"))
            self.store.put_setting("routing-limits:" + self.project + ":planning", {"locked_by": "owner"})
            self.assertFalse(inspect()["ready"])
            with self.assertRaises(ModelFailure):
                self.agent.invoke("planning", "prompt", self.repo, self.project, "live", config)
            invoke.assert_called_once()

    def test_user_rejection_and_requirement_rework_reach_original_assignment(self):
        for run, label in (("live", "rejected"), ("second", "rework")):
            if run == "second":
                self.run_row(self.store.add_task(self.project, "goal", run, "Fix subtraction"),
                             run, "planning", {}, ended=False)
            with patch.object(self.agent, "_invoke", return_value={}):
                self.agent.invoke("planning", "prompt", self.repo, self.project, run, DEFAULTS)
            self.store.transition(run, "awaiting_approval", {}, True)
            task = self.store.one("SELECT task FROM runs WHERE id=?", (run,))["task"]
            if label == "rejected":
                self.runtime.cancel_task(task)
            else:
                self.runtime.revise_task(task, "Cover the negative input too")
            row = self.store.one("SELECT id FROM routing_decisions WHERE run_id=?", (run,))
            feedback = self.store.setting("routing-review:" + row["id"])
            self.assertEqual((feedback["terminal_outcome"], feedback["won"], feedback["source"]),
                             (label, False, "human_action"))

    def test_retry_costs_are_disjoint_and_adoption_and_revert_are_observed(self):
        config = merge(DEFAULTS, {"models": {"implementation": {**route("A"), "fallback": route("B")},
                                           "review": route("C")}})
        ids = {}
        def transport(role, prompt, workspace, project, run, effective, *rest):
            choice = effective["models"][role]
            name = choice["model"]
            call = self.store.reserve_call(project, run, role, choice, effective)
            ids[name] = call
            self.store.execute("UPDATE calls SET tokens=1000000,unit_price=?,usage_known=1,state=? WHERE id=?",
                               ({"A": 1, "B": 3, "C": 2}[name], "failed" if name == "A" else "completed", call))
            if name == "A":
                raise ModelFailure("down", "model_missing")
            return {}
        with patch.object(self.agent, "_invoke", side_effect=transport):
            for role in ("implementation", "review"):
                self.agent.invoke(role, "prompt", self.repo, self.project, "live", config)
        self.store.transition("live", "awaiting_approval", {"evaluation": {"decision": "pass"},
                              "review": {"decision": "pass"}}, True)
        self.assertFalse(self.store.query("SELECT 1 FROM settings WHERE key LIKE 'routing-review:%'"))
        with patch.object(routing, "record_outcome", wraps=routing.record_outcome) as feedback:
            self.runtime.deliver("live")
            self.assertEqual(feedback.call_count, 3)
        decisions = {d["selected_model"]: d for d in observatory._routing_decisions(self.store, self.project)}
        for name, price in (("A", 1), ("B", 3), ("C", 2)):
            row = decisions[name]
            self.assertEqual(row["call_ids"], [ids[name]])
            self.assertEqual(row["actual_route"], row["assigned_route"])
            self.assertEqual((row["model_version"], row["reasoning_effort"], row["assignment_probability"]),
                             (name, "default", 1))
            history = routing._history(self.store, self.project, row["role"], "unknown")
            self.assertEqual(routing._observations(self.store, self.project, "goal", history, "openai", name)
                             ["expected_cost_usd"], price)
        self.assertEqual(decisions["A"]["terminal_outcome"], "attempt_failed")
        self.assertEqual(decisions["B"]["fallback_reason"], "model_missing")
        self.assertEqual(decisions["B"]["outcome_source"], "human_action")
        for _ in range(2):
            routing.observe_terminal(self.store, self.project, "live", "reverted")
        feedback = self.store.setting("routing-review:" + decisions["B"]["id"])
        self.assertFalse(feedback["won"])
        self.assertEqual([o["terminal_outcome"] for o in feedback["observations"]], ["adopted", "reverted"])

    def test_post_write_review_can_retry_and_terminal_failure_is_not_a_human_vote(self):
        self.store.execute("INSERT INTO stages VALUES ('live','implementation','signature','{}',1)")
        config = merge(DEFAULTS, {"models": {role: {**route("A"), "fallback": route("B")}
                                            for role in ("review", "risk_review", "implementation")}})
        for role in ("review", "risk_review", "implementation"):
            with patch.object(self.agent, "_invoke", side_effect=[ModelFailure("down", "model_missing"), {}]) as invoke:
                if role == "implementation":
                    with self.assertRaises(ModelFailure):
                        self.agent.invoke(role, "prompt", self.repo, self.project, "live", config)
                    invoke.assert_called_once()
                else:
                    self.agent.invoke(role, "prompt", self.repo, self.project, "live", config)
                    self.assertEqual(invoke.call_count, 2)
        self.store.transition("live", "failed", {"decision": "fail"}, True)
        latest = observatory._routing_decisions(self.store, self.project)[0]
        self.assertEqual((latest["terminal_outcome"], latest["outcome_source"]), ("verification_failed", "automatic"))
        self.assertIn("large", routing.task_bucket({"source": "goal", "body": "x" * 2500}))
        peer = dict(role="review", risk="low", task_family="goal", provider="openai",
                    model_version="m-2026-01-01", won=True)
        count, bound, _ = routing._bucket([dict(peer, family_id=str(i)) for i in range(100)],
                                          "review", "low", "goal", "openai", "m-2026-02-01")
        self.assertEqual(count, 4)
        self.assertAlmostEqual(bound, routing.beta_lower_bound(0, 0, prior_wins=4))


class PipelineTest(Project):
    def claim(self):
        self.runtime.configure({"checks": CHECKS, "limits": {"retries": 0}, "evolution": {"enabled": False}},
                               self.project)
        self.runtime.pause(self.project, False)
        task = self.runtime.goal(self.project, "Fix addition in calculator.py")
        return self.store.one("SELECT * FROM tasks WHERE id=?", (task,)), self.store.claim(
            self.project, self.runtime.config(self.project))

    def test_host_check_observes_advises_and_prevents_only_on_enforcement(self):
        knowledge, observe = self.guard()
        base = git(self.repo, "rev-parse", "HEAD")
        guards = Guardrails(self.store, verify_human=lambda *args: {"type": "human", "id": "independent"})
        advise, enforce = [guards.compile(self.project, knowledge, tier, "conclusive_arms", proposed_by="robot")
                           for tier in ("advise", "enforce")]
        for asset in (advise, enforce):
            guards.promote(self.project, asset, "advise")
        bad = {"commit_sha": base, "state": "pass", "decisions": ["error", "pass"]}
        guards.replay(self.project, enforce, [bad], [dict(bad, decisions=["fail", "pass"])],
                      [dict(bad, state="insufficient_evidence")])
        guards.promote(self.project, enforce, "enforce", receipt="independent")
        task, run = self.claim()
        directory = self.root / "guarded"
        workspace = snapshot(self.repo, directory / "workspace", base)
        # Inject an internally inconsistent evaluation, while keeping real host checks and persistence.
        broken = {"decision": "pass", "reason": "fixture", "checks": {"candidate": [{"passed": True}]}}
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value=broken):
            result = self.runtime.execute_candidate(run, self.runtime.project(self.project), task, self.repo, base,
                                                    directory, workspace, [])
        self.assertEqual((result["decision"], result["failure"]["code"]), ("fail", "guardrail"))
        self.assertEqual({g["asset"]: g["blocked"] for g in result["guardrails"]},
                         {observe: False, advise: False, enforce: True})
        self.assertNotIn("review", [role for role, _ in self.runtime.agent.roles])
        events = self.store.query("SELECT kind,evidence_json FROM knowledge_events WHERE run_id=? AND task_id=? "
                                  "AND kind IN ('guardrail_hit','prevented_regression')", (run["id"], task["id"]))
        self.assertEqual(len(events), 4)
        stop, = [json.loads(r["evidence_json"]) for r in events if r["kind"] == "prevented_regression"]
        self.assertEqual((stop["source"], stop["asset"], stop["sample"]["commit_sha"]), ("production", enforce, base))
        self.assertTrue(stop["sample"]["patch_hash"] and stop["replay_digest"])
        summary = observatory.summary(self.runtime, self.runtime.project(self.project))
        self.assertEqual(summary["maintenance"]["prevented_regressions"], 1)
        lineage = observatory.lineage(self.store, self.project)
        self.assertEqual(lineage["ledgers"]["guardrails"]["prevented"], 1)
        self.assertTrue(any(n["kind"] == "prevented_regression" and n["state"] == "proven" for n in lineage["nodes"]))
        guards.adjudicate(self.project, stop["hit_seq"], confirmed=True, receipt="operator")
        self.assertEqual(self.store.one("SELECT count(*) n FROM knowledge_events WHERE kind='prevented_regression'")["n"], 1)
        self.store.execute("UPDATE guardrail_assets SET status='retired' WHERE id=?", (enforce,))
        check = guards.verify_candidate(self.project, "main", run["id"], task["id"], base, "patch", broken, [], [])
        self.assertEqual(check["decision"], "pass")

    def test_historical_context_is_frozen_before_ranking_and_in_the_real_prompt(self):
        cutoff = int(git(self.repo, "show", "-s", "--format=%ct", self.sha))
        for suffix, at in (("old", cutoff-5), ("future", cutoff+10)):
            task_id = self.store.add_task(self.project, "goal", suffix, "Fix addition calculator.py " + suffix)
            self.run_row(task_id, suffix, "merged", {"summary": suffix + "-fix", "merged_at": at})
            self.store.execute("UPDATE tasks SET created=?,updated=? WHERE id=?", (at, at, task_id))
            self.store.execute("UPDATE runs SET started=?,ended=? WHERE id=?", (at, at, suffix))
        self.store.put_setting("prs:" + self.project, [
            {"title": "before-pr", "updated": cutoff-1}, {"title": "future-pr", "updated": cutoff+1},
            {"title": "future-edit", "created": cutoff-2, "updated": cutoff+1}, {"title": "unversioned-pr"}])
        fact = self.fact()
        self.store.execute("UPDATE project_knowledge SET content='future-knowledge',updated=? WHERE id=?",
                           (cutoff+2, fact))
        task, run = self.claim()
        context, knowledge = replay_snapshot(self.store, self.project, task, self.repo, self.sha)
        self.assertIn("old-fix", encode(context["related_work"]))
        self.assertIn("old-fix", encode(context["postmerge_outcomes"]))
        self.assertEqual(context["open_prs"], [{"title": "before-pr"}])
        self.assertNotIn("future", encode([context, knowledge]))
        prompts = []
        invoke = self.runtime.invoke
        def capture(role, text, *args, **kwargs):
            prompts.append(text)
            return invoke(role, text, *args, **kwargs)
        directory = self.root / "replay"
        workspace = snapshot(self.repo, directory / "workspace", self.sha)
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True}), \
             patch.object(self.runtime, "invoke", side_effect=capture), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={"decision": "pass", "reason": "fixture", "checks": {}}):
            self.runtime.execute_candidate(self.runtime.new_trial_context(run), self.runtime.project(self.project),
                                           task, self.repo, self.sha, directory, workspace, [], experiment=True)
        self.assertIn("before-pr", prompts[0])
        self.assertNotRegex(encode(prompts), "future-fix|future-pr|future-knowledge|future-edit|unversioned-pr")

    def test_deep_freeze_shared_judge_and_changed_overlay(self):
        overlay = self.root / "hidden"
        overlay.mkdir()
        hidden = overlay / "test.py"
        hidden.write_text("original")
        spec = {"base": self.sha, "task": "Fix addition", "checks": CHECKS, "repository": self.repo,
                "overlay": str(overlay)}
        frozen = FrozenCase.capture(self.store, self.project, {"id": "family"}, spec, DEFAULTS,
                                    Evolution.overlay_digest(overlay))
        with self.assertRaises(FrozenInstanceError):
            frozen.base_sha = "new"
        with self.assertRaises(TypeError):
            frozen.context_snapshot["cutoff"] = 100
        def inspect(baseline, tree, checks, output, config, cancel, **kw):
            self.assertEqual((checks, kw["overlay"]), (CHECKS, str(overlay)))
            self.assertFalse(config["detected_checks"])
            self.assertFalse((tree / "tests/test_my_vote.py").exists())
            self.assertEqual((tree / "tests/test_calculator.py").read_bytes(),
                             (self.repo / "tests/test_calculator.py").read_bytes())
            return {"decision": "fail"}
        with patch.object(self.runtime.evaluator, "evaluate", side_effect=inspect):
            for arm in ("stable", "candidate"):
                directory = self.root / arm
                snapshot(self.repo, directory / "baseline", self.sha)
                tree = snapshot(self.repo, directory / "candidate", self.sha)
                (tree / "tests/test_my_vote.py").write_text("pass")
                (tree / "tests/test_calculator.py").write_text("pass")
                result = frozen.judge(self.runtime.evaluator, spec, directory, DEFAULTS, lambda: False)
                self.assertEqual((result["decision"], result["judge_hash"]), ("fail", frozen.hidden_judge_hash))
            hidden.write_text("changed")
            with self.assertRaisesRegex(ValueError, "inputs changed"):
                frozen.judge(self.runtime.evaluator, spec, directory, DEFAULTS, lambda: False)

    def test_live_evolution_archives_real_assignments_without_authorizing_the_policy(self):
        engine = Evolution(self.runtime)
        for split in ("validation", "holdout"):
            for i in range(3):
                case = split + str(i)
                spec = {"task": "Fix " + case, "base": self.sha, "source": "real", "checks": CHECKS,
                        "repository": str(self.repo), "overlay": None}
                self.store.execute("INSERT INTO cases VALUES (?,?,?,?,?,0,1)",
                                   (case, self.project, case, split, encode(spec)))
        task, run = self.claim()
        config = self.runtime.config(self.project)
        config["evolution"]["auto_promote"] = False
        run["config"] = encode(config)
        frozen = {}
        def execute(trial, project, task, source, base, directory, workspace, guide, **kwargs):
            case = trial["_frozen_case"]
            self.assertIs(frozen.setdefault(case.family_id, case), case)
            (directory / "candidate").mkdir()
            snapshot(self.repo, directory / "baseline", self.sha)
            call = self.store.reserve_call(self.project, run["id"], "implementation", route("model"), config)
            self.store.execute("UPDATE calls SET tokens=1000000,usage_known=1,unit_price=2,state='completed' WHERE id=?", (call,))
            return {"decision": "pass"}
        def judge(baseline, tree, *args, **kwargs):
            return {"decision": "pass" if tree.parent.parent.name == "candidate" else "fail"}
        with patch.object(self.runtime, "invoke", return_value={"kind": "strategy", "guidance": "narrow", "triggers": []}), \
             patch.object(self.runtime, "execute_candidate", side_effect=execute), \
             patch.object(self.runtime.evaluator, "evaluate", side_effect=judge):
            result = engine.propose_and_evaluate(self.runtime.project(self.project), self.repo, self.root / "trials", run)
        row = self.store.one("SELECT * FROM pareto_policies WHERE id=?", (result["candidate"],))
        self.assertEqual(row["frontier_status"], "frontier")
        self.assertIsNone(row["promotion_auth_json"])
        metrics = json.loads(row["metrics_json"])
        self.assertEqual((metrics["samples"], metrics["assigned"], metrics["cost"], metrics["consistent_wins"]),
                         (6, 12, 2, 6))
        self.assertTrue(metrics["assignment_complete"])
        self.assertEqual(engine.policy_parents(self.project, compatibility(config))[0]["id"], result["candidate"])
        evidence = json.loads(self.store.one("SELECT evidence FROM candidates WHERE id=?", (result["candidate"],))["evidence"])
        self.assertEqual(evidence["paired_bootstrap"]["estimate"], 1)
        self.assertEqual(len(evidence["preregistered_plan"]["data"]["frozen_cases"]), 6)

    def test_shared_judge_cannot_waive_failed_production_pipeline_gate(self):
        engine = Evolution(self.runtime)
        spec = {"task": "Fix addition", "base": self.sha, "source": "real", "checks": CHECKS,
                "repository": str(self.repo), "overlay": None}
        case = {"id": "case-review-fail", "family": "review-fail", "split": "holdout"}
        task, run = self.claim()
        config = self.runtime.config(self.project)
        run["config"] = encode(config)
        def execute(trial, project, task, source, base, directory, workspace, guide, **kwargs):
            (directory / "candidate").mkdir()
            snapshot(self.repo, directory / "baseline", self.sha)
            return {"decision": "fail", "reason": "Review rejected candidate",
                    "review": {"decision": "fail", "reason": "Missing boundary check"}}
        with patch.object(self.runtime, "execute_candidate", side_effect=execute), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={"decision": "pass", "reason": "Checks passed"}):
            arm = engine.run_configuration(run, self.runtime.project(self.project), case, spec, "candidate",
                                           0, [], self.root / "judge-no-waiver", "cand-1", config)
        self.assertIs(arm["pass"], False)
        self.assertEqual(arm["decision"], "fail")
        self.assertEqual(arm["pipeline_decision"], "fail")
        self.assertEqual(arm["review"]["decision"], "fail")
        self.assertEqual(arm["reason"], "Review rejected candidate")
        self.assertEqual(arm["judge"]["decision"], "pass")
