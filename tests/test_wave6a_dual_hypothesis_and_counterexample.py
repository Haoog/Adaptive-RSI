"""Real Git, Seatbelt/Docker, SQLite reservations and frozen judges. Only model transport is scripted."""
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from adaptive_rsi.config import fingerprint
from adaptive_rsi.evolution import Evolution
from adaptive_rsi.gitops import git, snapshot
from adaptive_rsi.hypothesis_search import verify_counterexample
from adaptive_rsi.pareto_archive import authorize_policy
from adaptive_rsi.process import Cancelled, Sandbox
from adaptive_rsi.solver_policy import SolverPolicy, policy_fingerprint
from adaptive_rsi.store import CallLimitExceeded, bounded_calls, encode
from tests import test_wave5_algorithm_lifecycle as wave5
from tests.test_runtime import CHECKS, FakeAgent


DUAL = SolverPolicy(hypothesis_limit=2)
CROSS = SolverPolicy(review_mode="cross_model_counterexample")
ASSERTION = "from calculator import add\nassert add(2, 0) == 2"


class CounterexampleTest(unittest.TestCase):
    def test_public_boundary_requires_all_supplied_controls(self):
        ok, fail = lambda _: True, lambda _: False
        self.assertEqual(verify_counterexample(ASSERTION, fail), {"reason": "missing_control", "veto": False})
        self.assertTrue(verify_counterexample(ASSERTION, fail, run_on_reference=ok)["veto"])
        self.assertTrue(verify_counterexample(ASSERTION, fail, run_on_baseline=ok)["veto"])
        for candidate, reference, baseline in ((fail, fail, None), (ok, ok, ok), (fail, ok, fail), (fail, fail, ok)):
            self.assertFalse(verify_counterexample(ASSERTION, candidate, run_on_reference=reference,
                                                   run_on_baseline=baseline)["veto"])

    def test_interruptions_and_executor_errors_on_both_sides(self):
        for problem, reason in ((Cancelled("stop"), "cancelled"), (TimeoutError(), "timeout"),
                                (RuntimeError("executor"), "environment_error"),
                                ({"passed": False, "error_kind": "timeout"}, "timeout"),
                                ({"passed": True, "cancelled": True}, "cancelled"),
                                ({"passed": False, "environment_error": True}, "environment_error")):
            def faulty(_):
                if isinstance(problem, Exception):
                    raise problem
                return problem
            for candidate, control in ((faulty, lambda _: True), (lambda _: False, faulty)):
                with self.subTest(reason=reason, problem=problem):
                    self.assertEqual(verify_counterexample(ASSERTION, candidate, run_on_baseline=control),
                                     {"reason": reason, "veto": False})


class Responses(FakeAgent):
    def __init__(self):
        super().__init__()
        self.edits, self.implementations, self.diagnoses = [], [], []
        self.counterexample = ASSERTION
        self.alternative = {}
        self.reject = False

    def invoke(self, role, prompt, workspace, *args, **kwargs):
        if role == "delegation":
            if list(Path(workspace).iterdir()):
                raise AssertionError("Diagnosis must receive a fresh empty directory")
            packet = json.loads(prompt.split("\n", 1)[1])
            if "reviewer" in prompt.split("\n", 1)[0]:
                return {"conclusion": self.counterexample, "evidence_refs": [], "uncertainties": []}
            self.diagnoses.append(packet)
            ref = packet["requirements"]["allowed_evidence"][0]
            proposal = {"hypothesis_id": "H2", "root_symbols": ["add"],
                        "causal_claim": "The arithmetic operator in add is wrong",
                        "proposed_scope": ["calculator.py"], "supporting_evidence": [ref], **self.alternative}
            return {"conclusion": json.dumps(proposal), "evidence_refs": [ref], "uncertainties": []}
        if role == "implementation":
            self.implementations.append((workspace, (workspace / "calculator.py").read_text(), prompt))
        result = super().invoke(role, prompt, workspace, *args, **kwargs)
        if role == "implementation" and self.edits:
            edit = self.edits.pop(0)
            (workspace / "calculator.py").write_text("def add(a, b):\n    return " + edit + "\n")
        if role == "review" and self.reject:
            result.update(decision="fail", reason="Independent review rejected the patch")
        return result


class LiveSearchTest(wave5.LiveProject):
    def setUp(self):
        super().setUp()
        self.responses = Responses()
        self.runtime.agent = wave5.LocalTransport(self.store)
        self.runtime.agent.responses = self.responses
        provider = {"id": "fixture_api", "name": "Loopback", "base_url": "https://example.invalid/v1",
                    "protocol": "chat_completions", "env_key": "", "credential": "none"}
        models = {role: {"provider": provider["id"], "model": "fixture-" + role, "effort": "high"}
                  for role in ("planning", "implementation", "review", "analysis")}
        self.runtime.configure({"providers": [provider], "models": models}, self.project)
        self.runtime.pause(self.project, False)

    def claim(self):
        task = self.runtime.goal(self.project, "Fix addition in calculator.py")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(run["task"], task)
        return run

    def execute(self, edits, *, policy=DUAL, calls=None):
        self.responses.edits = list(edits)
        wave5.SolverLifecycleTest.archive(self, "policy", policy)
        authorize_policy(self.store, self.project, "policy", human="human:operator", independent=True)
        run = self.claim()
        if calls is not None:
            config = json.loads(run["config"])
            config["limits"]["run_calls"] = calls
            run["config"] = encode(config)
        self.runtime.process(run)
        row = self.store.one("SELECT state,result,path,calls FROM runs WHERE id=?", (run["id"],))
        self.directory = Path(row["path"])
        self.run_id = run["id"]
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertIn("a - b", (self.repo / "calculator.py").read_text())
        return row["state"], json.loads(row["result"])

    def selected(self):
        return [row["branch_label"] for row in self.store.query(
            "SELECT branch_label FROM hypothesis_runs WHERE run=? AND selected=1", (self.run_id,))]

    def test_first_pass_has_no_paid_branch(self):
        state, result = self.execute(["a + b"])
        self.assertEqual(state, "awaiting_approval", result)
        self.assertEqual(result["hypothesis_search"]["gate"]["reason"], "passed")
        self.assertEqual(self.selected(), ["A"])
        self.assertEqual(len(self.responses.implementations), 1)
        self.assertFalse(self.responses.diagnoses)
        self.assertFalse((self.directory / "workspace-B").exists())

    def test_fix_once_rechecks_on_pristine_baseline_and_reviews(self):
        state, result = self.execute(["a +", "a + b"])
        self.assertEqual(state, "awaiting_approval", result)
        search = result["hypothesis_search"]
        self.assertEqual(search["gate"]["decision"], "fix_first")
        self.assertEqual(search["repair"]["decision"], "pass")
        self.assertEqual(self.selected(), ["A"])
        self.assertFalse(self.responses.diagnoses)
        first, repair = self.responses.implementations
        self.assertNotEqual(first[0], repair[0])
        self.assertIn("return a +\n", repair[1])
        self.assertIn("SyntaxError", repair[2])
        self.assertIn("fix_first", repair[2])
        self.assertIn("return a +\n", (self.directory / "hypothesis-A/candidate/calculator.py").read_text())
        self.assertIn("return a + b", (self.directory / "candidate/calculator.py").read_text())
        self.assertTrue(result["evaluation"]["checks"]["candidate"][0]["passed"])
        self.assertEqual(result["review"]["decision"], "pass")

    def test_falsified_a_derives_one_orthogonal_h2_and_approves_only_b(self):
        state, result = self.execute(["a * b", "a + b"])
        self.assertEqual(state, "awaiting_approval", result)
        search = result["hypothesis_search"]
        gate = search["gate"]
        self.assertEqual((search["branch"], gate["decision"], gate["source"]), ("B", "branch_second", "host"))
        self.assertGreaterEqual(gate["economics"]["remaining_budget"], gate["cost"])
        self.assertEqual(gate["remaining_calls"], 30)
        self.assertEqual(self.selected(), ["B"])
        diagnosis, = self.responses.diagnoses
        self.assertIn(diagnosis["logs"][0]["fingerprint"], diagnosis["requirements"]["allowed_evidence"])
        a, b = self.responses.implementations
        self.assertNotEqual(a[0], b[0])
        self.assertIn("return a - b", b[1])
        self.assertIn("arithmetic operator", b[2])
        self.assertIn("a * b", (self.directory / "hypothesis-A/candidate/calculator.py").read_text())
        self.assertIn("a + b", (self.directory / "candidate/calculator.py").read_text())
        self.assertEqual(fingerprint((self.directory / "candidate.patch").read_text().removesuffix("\n")),
                         result["patch_hash"])
        self.assertEqual(self.store.query("SELECT branch,node FROM graph_interrupts WHERE run=?", (self.run_id,)),
                         [{"branch": "main", "node": "delivery_auth"}])
        self.assertEqual(self.store.one("SELECT count(*) AS n FROM calls WHERE run=? AND role='delegation'",
                                        (self.run_id,))["n"], 1)

    def test_insufficient_budget_never_delegates(self):
        state, result = self.execute(["a * b"], calls=4)
        self.assertNotEqual(state, "awaiting_approval")
        gate = result["hypothesis_search"]["gate"]
        self.assertEqual((gate["decision"], gate["remaining_calls"]), ("stop_budget", 2))
        self.assertFalse(self.responses.diagnoses)
        self.assertFalse(self.selected())

    def test_nonorthogonal_h2_never_forks(self):
        self.responses.alternative = {"causal_claim": " VERIFIED arithmetic defect!!"}
        state, result = self.execute(["a * b"])
        self.assertNotEqual(state, "awaiting_approval")
        self.assertEqual(result["hypothesis_search"]["gate"]["reason"], "invalid_h2")
        self.assertEqual(len(self.responses.diagnoses), 1)
        self.assertEqual(len(self.responses.implementations), 1)
        self.assertFalse(self.selected())
        self.assertFalse((self.directory / "workspace-B").exists())

    def test_failed_b_never_overwrites_delivery_inputs(self):
        state, result = self.execute(["a * b", "a / b"])
        self.assertNotEqual(state, "awaiting_approval")
        self.assertEqual(result["hypothesis_search"]["branch"], "B")
        self.assertFalse(self.selected())
        self.assertIn("a * b", (self.directory / "candidate/calculator.py").read_text())
        self.assertNotIn("a / b", (self.directory / "candidate.patch").read_text())

    def test_real_counterexample_is_a_veto(self):
        state, result = self.execute(["a + b if b else -1"], policy=CROSS)
        self.assertNotEqual(state, "awaiting_approval")
        self.assertTrue(result["counterexample"]["veto"], result)
        self.assertEqual(result["review"]["decision"], "fail")
        self.assertEqual(result["evaluation"]["decision"], "pass")

    def test_real_executor_error_does_not_clear_review(self):
        self.responses.counterexample = "import nonexistent_counterexample_package"
        state, result = self.execute(["a + b"], policy=CROSS)
        self.assertNotEqual(state, "awaiting_approval")
        self.assertEqual(result["counterexample"], {"veto": False, "reason": "environment_error"})
        self.assertEqual(result["decision"], "insufficient_evidence")

    def test_failed_repair_reevaluates_before_fresh_b(self):
        state, result = self.execute(["a +", "a * b", "a + b"])
        self.assertEqual(state, "awaiting_approval", result)
        search = result["hypothesis_search"]
        self.assertEqual(search["repair"]["gate"]["decision"], "fix_first")
        self.assertEqual(search["repair"]["decision"], "fail")
        self.assertEqual(search["gate"]["decision"], "branch_second")
        self.assertEqual(search["gate"]["remaining_calls"], 29)
        self.assertEqual(len(self.responses.implementations), 3)
        self.assertIn("return a - b", self.responses.implementations[-1][1])
        self.assertEqual(self.selected(), ["B"])

    def test_cancelled_b_leaves_a_untouched(self):
        invoke = self.responses.invoke
        def stop_after_edit(role, *args, **kwargs):
            reply = invoke(role, *args, **kwargs)
            if role == "implementation" and len(self.responses.implementations) == 2:
                raise Cancelled("interrupted after B edit")
            return reply
        with patch.object(self.responses, "invoke", side_effect=stop_after_edit):
            state, result = self.execute(["a * b", "a + b"])
        self.assertEqual(state, "interrupted", result)
        self.assertFalse(self.selected())
        self.assertIn("a * b", (self.directory / "candidate/calculator.py").read_text())
        self.assertNotIn("a + b", (self.directory / "candidate.patch").read_text())

    def test_review_rejection_cannot_select_green_b(self):
        self.responses.reject = True
        state, result = self.execute(["a * b", "a + b"])
        self.assertNotEqual(state, "awaiting_approval")
        self.assertEqual(result["evaluation"]["decision"], "pass")
        self.assertNotEqual(result["review"]["decision"], "pass")
        self.assertFalse(self.selected())
        self.assertIn("a * b", (self.directory / "candidate/calculator.py").read_text())

    def test_real_timeout_never_vetoes(self):
        config = self.runtime.config(self.project)
        config["limits"]["command_seconds"] = .15
        sandbox = Sandbox(self.store.root, config)
        target = snapshot(self.repo, self.root / "timeout", self.sha)
        def execute(code):
            row = sandbox.check({"name": "timed", "argv": ["python3", "-B", "-c", code]}, target)
            return {**row, "passed": row["exit_code"] == 0}
        verdict = verify_counterexample("import time; time.sleep(3)", execute, run_on_baseline=lambda _: True)
        self.assertEqual(verdict, {"veto": False, "reason": "timeout"})

    def test_reservation_bound_counts_every_turn_and_does_not_leak(self):
        run = self.claim()
        config = self.runtime.config(self.project)
        route = config["models"]["implementation"]
        with bounded_calls(run["id"], 1):
            self.store.reserve_call(self.project, run["id"], "implementation", route, config)
            with self.assertRaises(CallLimitExceeded):
                self.store.reserve_call(self.project, run["id"], "implementation", route, config)
        self.assertEqual(self.store.one("SELECT calls FROM runs WHERE id=?", (run["id"],))["calls"], 1)
        self.store.reserve_call(self.project, run["id"], "review", route, config)

    def pair(self, policy, edits):
        self.responses.edits = edits
        run = self.claim()
        spec = {"task": "Fix calculator.py addition", "base": self.sha, "source": "real",
                "repository": str(self.repo), "checks": CHECKS}
        case = {"id": "arith", "family": "math", "split": "validation"}
        self.store.execute("INSERT INTO cases VALUES (?,?,?,?,?,0,1)",
                           (case["id"], self.project, case["family"], case["split"], encode(spec)))
        trial = Evolution(self.runtime).run_solver_pair(
            run, self.runtime.project(self.project), case, spec, 0, [], self.root / "trials", "exp",
            self.runtime.config(self.project), solver_policy=policy)
        stable, candidate = trial["stable"], trial["candidate"]
        self.assertEqual(stable["frozen_case"], candidate["frozen_case"])
        self.assertEqual(stable["judge"]["judge_hash"], candidate["judge"]["judge_hash"])
        self.assertEqual(stable["call_budget"], candidate["call_budget"])
        self.assertNotEqual(stable["assignment"], candidate["assignment"])
        self.assertEqual(candidate["policy_fingerprint"], policy_fingerprint(policy))
        self.assertEqual(stable["policy_fingerprint"], policy_fingerprint(SolverPolicy()))
        self.assertEqual(self.store.one("SELECT uses FROM cases WHERE id='arith'")["uses"], 1)
        self.assertEqual(self.store.query("SELECT * FROM hypothesis_runs"), [])
        self.assertEqual(self.store.query("SELECT * FROM graph_interrupts"), [])
        self.assertFalse(self.store.query("SELECT * FROM graph_checkpoints WHERE branch='main'"))
        self.assertEqual(self.store.query("SELECT * FROM stages"), [])
        self.assertEqual(len(stable["calls"]) + len(candidate["calls"]),
                         self.store.one("SELECT calls FROM runs WHERE id=?", (run["id"],))["calls"])
        return stable, candidate

    def test_frozen_dual_arm_runs_isolated_b_with_shared_judge(self):
        stable, candidate = self.pair(DUAL, ["a * b", "a * b", "a + b"])
        self.assertFalse(stable["pass"])
        self.assertTrue(candidate["pass"], candidate)
        self.assertEqual(candidate["hypothesis_search"]["branch"], "B")
        self.assertEqual(len(candidate["calls"]), 5)
        self.assertEqual(candidate["hypothesis_search"]["gate"]["remaining_calls"], 30)
        self.assertIn("a - b", self.responses.implementations[-1][1])

    def test_frozen_cross_arm_veto_survives_passing_shared_judge(self):
        stable, candidate = self.pair(CROSS, ["a + b if b else -1"] * 2)
        self.assertTrue(stable["pass"])
        self.assertIs(candidate["pass"], False)
        self.assertTrue(candidate["counterexample"]["veto"])
        self.assertEqual(candidate["judge"]["decision"], "pass")
        self.assertEqual(len(candidate["calls"]), len(stable["calls"]) + 1)

    def test_unsealed_or_implicitly_injected_policy_rejected_before_models(self):
        run = self.claim()
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (run["task"],))
        for policy, injected in ((CROSS, {}), (DUAL, {}), (None, {"h2": {"hypothesis_id": "H2"}}),
                                 (None, {"counterexample": True})):
            trial = self.runtime.new_trial_context({**run, "_hypothesis_search": injected})
            with self.assertRaisesRegex(ValueError, "frozen search assignment"):
                self.runtime.execute_candidate(trial, self.runtime.project(self.project), task, self.repo, self.sha,
                                               self.root, self.repo, [], experiment=True, solver_policy=policy)
        self.assertEqual(self.store.query("SELECT * FROM calls"), [])

    def test_historical_latency_can_stop_before_diagnosis(self):
        prior = self.task()
        self.run_row(prior, "past", "completed", {})
        config = self.runtime.config(self.project)
        call = self.store.reserve_call(self.project, "past", "implementation",
                                       config["models"]["implementation"], config)
        self.store.execute("UPDATE calls SET state='completed',seconds=2000,unit_price=2,"
                           "tokens=1000000,usage_known=1 WHERE id=?", (call,))
        state, result = self.execute(["a * b"])
        self.assertNotEqual(state, "awaiting_approval")
        gate = result["hypothesis_search"]["gate"]
        self.assertEqual(gate["history"], {"mean_seconds": 2000, "mean_usd": 2, "timed": 1, "priced": 1})
        self.assertEqual(gate["decision"], "stop_budget")
        self.assertLess(gate["remaining_seconds"], config["deadlines"]["evaluation_seconds"])
        self.assertLess(gate["economics"]["remaining_budget"], gate["cost"])
        self.assertFalse(self.responses.diagnoses)

    def test_model_cannot_set_a_budget_or_invent_evidence(self):
        from adaptive_rsi.delegation import DelegationRunner
        from adaptive_rsi.hypothesis_search import Hypothesis, derive_h2
        first = Hypothesis("H1", ["parse"], "Wrong parser", ["old"])
        failures = [{"fingerprint": "real", "independent": True}]
        for fields in ({"economics": {"remaining_budget": 999}}, {"supporting_evidence": ["invented"]},
                       {"supporting_evidence": []}, {"root_symbols": ["PARSE()"]}, {"causal_claim": "wrong parser!"}):
            proposal = {"hypothesis_id": "H2", "root_symbols": ["add"], "causal_claim": "Wrong operator",
                        "proposed_scope": ["calculator.py"], "supporting_evidence": ["real"], **fields}
            def transport(*args):
                return {"conclusion": encode(proposal), "usage": 1, "evidence_refs": ["real"], "uncertainties": []}
            runner = DelegationRunner("run", 1, transport)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                derive_h2(runner, first, failures, ["calculator.py"], time.monotonic() + 5)
            self.assertEqual(runner.remaining, 0)
        with self.assertRaises(ValueError):
            derive_h2(DelegationRunner("run", 1, self.fail), first,
                      [{"fingerprint": "self-authored", "independent": False}], ["calculator.py"], time.monotonic() + 5)

    def test_h2_cannot_widen_the_plan_scope(self):
        self.responses.alternative = {"proposed_scope": ["tests/../secrets.py"]}
        state, result = self.execute(["a * b"])
        self.assertNotEqual(state, "awaiting_approval")
        self.assertEqual(result["hypothesis_search"]["gate"]["reason"], "invalid_h2")
        self.assertEqual(len(self.responses.implementations), 1)
        self.assertFalse(self.selected())

    def test_enforced_guardrail_cannot_be_bypassed_by_b(self):
        from adaptive_rsi.learning import Guardrails
        self.fact()

        def deny(project, branch, run, task, base, patch_hash, evaluation, *args):
            self.assertEqual(evaluation["decision"], "pass")
            return {**evaluation, "decision": "fail", "reason": "Enforced rule",
                    "failure": {"code": "guardrail", "action": "inspect_evidence"}}
        with patch.object(Guardrails, "verify_candidate", side_effect=deny) as guard:
            state, result = self.execute(["a * b", "a + b"])
        guard.assert_called_once()
        self.assertNotEqual(state, "awaiting_approval")
        self.assertEqual(result["evaluation"]["failure"]["code"], "guardrail")
        self.assertFalse(self.selected())
        self.assertIn("a * b", (self.directory / "candidate/calculator.py").read_text())

    def test_frozen_arm_cannot_be_reassigned_or_mix_in_parent_inputs(self):
        execute = self.runtime.execute_candidate
        def tamper(trial, *args, **kwargs):
            with self.assertRaisesRegex(ValueError, "frozen search assignment"):
                execute(trial, *args, **{**kwargs, "solver_policy": CROSS})
            with self.assertRaisesRegex(ValueError, "frozen search assignment"):
                execute({**trial, "_hypothesis_search": {"root_falsified": True}}, *args, **kwargs)
            return execute(trial, *args, **kwargs)
        with patch.object(self.runtime, "execute_candidate", side_effect=tamper):
            stable, candidate = self.pair(DUAL, ["a + b", "a + b"])
        self.assertTrue(stable["pass"])
        self.assertTrue(candidate["pass"])

    def test_cancellation_during_selection_rolls_back_files_and_journal(self):
        from adaptive_rsi.hypothesis_search import DualHypothesisController
        record = DualHypothesisController.record_selection

        def interrupt(graph, task_id, branches, selected, *, db):
            self.assertEqual(selected, "B")
            record(graph, task_id, branches, selected, db=db)
            raise Cancelled("Stopped before selection committed")

        with patch.object(DualHypothesisController, "record_selection", side_effect=interrupt) as attempted:
            state, result = self.execute(["a * b", "a + b"])
        attempted.assert_called_once()
        self.assertEqual(state, "interrupted", result)
        self.assertFalse(self.selected())
        self.assertIn("a * b", (self.directory / "candidate/calculator.py").read_text())
        self.assertNotIn("a + b", (self.directory / "candidate.patch").read_text())
        self.assertFalse(self.store.one("SELECT 1 FROM stages WHERE run=? AND stage='validated_candidate'",
                                        (self.run_id,)))
