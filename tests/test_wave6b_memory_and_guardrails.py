"""Real HTTP, SQLite, Git and candidate validation. Only the model uses the repository fixture."""
import hashlib
import hmac
import json
import random
import secrets
import threading
import time
import urllib.error
import urllib.request

from adaptive_rsi import delivery, knowledge, observatory
from adaptive_rsi.adaptive_routing import observe_terminal
from adaptive_rsi.config import compatibility
from adaptive_rsi.evolution import Evolution
from adaptive_rsi.gitops import git, snapshot
from adaptive_rsi.pareto_archive import authorize_policy
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.server import Server
from adaptive_rsi.solver_policy import SolverPolicy, active_solver_policy
from adaptive_rsi.store import encode
from tests.test_wave5_algorithm_lifecycle import LiveProject


class GuardrailHTTPTest(LiveProject):
    def setUp(self):
        super().setUp()
        # Only a separately held test signing key can attest this exact replay.
        self.key = secrets.token_bytes(32)
        self.runtime.close()
        self.runtime = Runtime.open(self.root / "state", agent=self.runtime.agent, verify_guardrail_human=self.verify)
        self.addCleanup(self.runtime.close)
        self.store = self.runtime.store
        self.server = Server(self.runtime)
        thread = threading.Thread(target=self.server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.source = self.fact(provenance={"commit_sha": self.sha})

    def sign(self, project, asset, digest):
        return hmac.new(self.key, encode([project, asset, digest]).encode(), hashlib.sha256).hexdigest()

    def verify(self, project, asset, digest, receipt):
        if hmac.compare_digest(self.sign(project, asset, digest), receipt):
            return {"type": "human", "id": "human:independent-reviewer"}

    def post(self, action, identifier, *, status=200, auth=True, origin=True, csrf=True, **fields):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Cookie"] = self.server.cookie + "=" + self.server.token
        if csrf:
            headers["X-RSI-CSRF"] = self.server.csrf
        if origin:
            headers["Origin"] = self.server.origin
        data = {"project": self.project, "source": "human:console", "id": identifier, **fields}
        url = self.server.local_origin + "/api/observatory/guardrails/" + action
        try:
            response = urllib.request.urlopen(urllib.request.Request(url, encode(data).encode(), headers), timeout=8)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            result = json.load(response)
            self.assertEqual(response.status, status, result)
            return result

    def second_lesson(self):
        (self.repo / "notes").write_text("independent observation")
        git(self.repo, "add", "notes")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "second lesson")
        self.head = git(self.repo, "rev-parse", "HEAD")
        return self.fact(provenance={"commit_sha": self.head})

    def test_transport_owner_and_independent_origins(self):
        for route in ("compile", "replay", "promote", "retire"):
            for header, status in (("auth", 401), ("csrf", 403), ("origin", 403)):
                self.post(route, self.source, status=status, **{header: False})
        fields = dict(kind="activation_parity", name="Parity")
        self.fact(provenance={"commit_sha": self.sha})
        self.post("compile", self.source, status=400, **fields)
        peer = self.second_lesson()
        for change in ({"source": "model"}, {"proposed_by": "robot"}, {"project": "other"}, {"kind": "shell"}):
            self.post("compile", self.source, status=400, **{**fields, **change})
        asset = self.post("compile", self.source, **fields)["id"]
        self.post("retire", asset, project="other", reason="wrong owner", status=400)
        self.post("retire", asset, reason="   ", status=400)
        self.runtime.knowledge.revoke(self.project, peer, "incorrect evidence")
        self.post("promote", asset, tier="advise", status=400)
        self.assertFalse(self.store.query("SELECT 1 FROM events WHERE kind='guardrail_retired'"))

    def production(self, label):
        # A skill activated after the run's strategy snapshot creates a real parity violation.
        task_id = self.runtime.goal(self.project, "Fix addition in calculator.py " + label)
        self.runtime.pause(self.project, False)
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(task_id, run["task"])
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        root = self.store.root / "runs" / run["id"]
        workspace = snapshot(self.repo, root / "workspace", self.head)
        result = self.runtime.execute_candidate(run, self.runtime.project(self.project), task, self.repo,
                                                self.head, root, workspace, [])
        self.store.transition(run["id"], "failed" if result["decision"] == "fail" else "awaiting_approval",
                              result, True)
        return run["id"], result

    def test_compile_replay_enforce_stop_retire_and_repeat_real_production_checks(self):
        self.second_lesson()
        draft = self.post("compile", self.source, name="Parity", kind="activation_parity", tier="enforce")
        self.assertEqual((draft["tier"], draft["requested_tier"]), ("observe", "enforce"))
        asset = draft["id"]
        bad = {"commit_sha": self.sha, "experiment": [], "production": ["skill"]}
        good = {"commit_sha": self.head, "experiment": ["skill"], "production": ["skill"]}
        edge = dict(good, experiment=[], production=[])
        cases = dict(mistakes=[bad], correct=[good], exceptions=[edge])
        self.post("replay", asset, status=400, **dict(cases, mistakes=[dict(bad, commit_sha="f"*40)]))
        self.post("replay", asset, status=400, **dict(cases, exceptions=[]))
        self.post("replay", asset, status=400, **cases, false_positives=0)
        self.post("promote", asset, tier="enforce", replay_digest="a"*64, status=400)
        dirty = self.post("replay", asset, **dict(cases, exceptions=[bad]))["replay"]
        self.assertEqual(dirty["false_positives"], 1)
        self.post("promote", asset, tier="advise")

        def enforce(digest, status, **extra):
            return self.post("promote", asset, status=status, tier="enforce", replay_digest=digest, **extra)

        enforce(dirty["digest"], 400, approval_receipt=self.sign(self.project, asset, dirty["digest"]))
        report = self.post("replay", asset, **cases)["replay"]
        digest = report["digest"]
        self.assertEqual((report["detected"], report["false_positives"]), (1, 0))
        self.assertNotIn("cases", report)
        self.assertEqual(observatory.learning(self.store, self.project)["guardrail_assets"][0]["replay"], report)
        enforce(digest, 400)
        enforce(digest, 400, confirmed_by="human:other")
        enforce(digest, 400, approval_receipt=self.sign(self.project, "other", digest))
        signed = self.sign(self.project, asset, digest)
        enforce(dirty["digest"], 400, approval_receipt=signed)
        self.assertEqual(enforce(digest, 200, approval_receipt=signed)["tier"], "enforce")
        self.post("replay", asset, status=400, **cases)
        now = time.time()
        skill = {"kind": "strategy", "triggers": ["addition"], "guidance": "Check arithmetic"}
        self.store.execute("INSERT INTO candidates VALUES (?,?,?,?,?,?,?,?,?)",
                           ("skill", self.project, "strategy", None, "stable", encode(skill), "{}", now, now))
        self.store.execute("INSERT INTO skills VALUES (?,?,?,?,?,?,?,?,?)",
                           Evolution.skill_values(self.project, "skill", skill, self.runtime.config(self.project), now))
        run, result = self.production("before retirement")
        self.assertEqual(result["decision"], "fail", result)
        self.assertEqual(result["failure"]["code"], "guardrail")
        stop = self.store.one("SELECT evidence_json FROM knowledge_events WHERE kind='prevented_regression' "
                              "AND run_id=?", (run,))
        proof = json.loads(stop["evidence_json"])
        self.assertEqual((proof["asset"], proof["source"], proof["replay_digest"]), (asset, "production", digest))
        self.assertEqual(proof["sample"]["production"], ["skill"])
        self.assertEqual(proof["sample"]["experiment"], [])
        self.assertEqual(self.post("retire", asset, reason="replace check")["status"], "retired")
        self.post("retire", asset, reason="again", status=400)
        self.post("replay", asset, status=400, **cases)
        self.post("promote", asset, status=400, tier="advise")
        entry = self.store.one("SELECT data FROM events WHERE kind='guardrail_retired'")
        self.assertEqual(json.loads(entry["data"])["reason"], "replace check")
        evidence = self.store.one("SELECT evidence_json FROM guardrail_assets WHERE id=?", (asset,))["evidence_json"]
        self.assertEqual(json.loads(evidence)["replay"]["cases"], [[bad], [good], [edge]])
        self.assertNotIn(signed, evidence)
        _, result = self.production("after retirement")
        self.assertEqual(result["decision"], "pass", result)
        self.assertNotIn("guardrails", result["evaluation"])
        self.assertEqual(len(self.store.query("SELECT 1 FROM knowledge_events WHERE kind='prevented_regression'")), 1)
        self.assertEqual(self.store.one("SELECT status FROM project_knowledge WHERE id=?", (self.source,))["status"],
                         "confirmed")


class MemoryTest(LiveProject):
    def activate_dropout(self):
        policy = SolverPolicy(memory_drop_prob=.15)
        trials = [dict(family=str(i), task_id=str(i), version=1, base_sha=self.sha, checks_hash="checks",
                       repetition=0, passed=True, baseline_passed=False, latency=2, invalid_interruptions=0,
                       calls=[{"cost_usd": 1, "tokens": 50}]) for i in range(6)]
        self.assertEqual(Evolution(self.runtime).archive_policy(self.project, "randomized", "solver", policy,
                                                               ["goal"], trials), "frontier")
        authorize_policy(self.store, self.project, "randomized", human="human:operator", independent=True)
        return policy

    def optional(self, title, risk="medium"):
        return self.runtime.knowledge.record(self.project, "repository_fact", title, "Check both signs",
                                             branch="main", snapshot=self.repo, paths=["calculator.py"], risk_level=risk)

    def rows(self, run):
        return {r["item_id"]: r for r in self.store.query("SELECT * FROM memory_exposures WHERE run=?", (run,))}

    def test_protection_policy_authority_and_multi_stage_feedback(self):
        rule, important, normal = self.fact(), self.optional("critical", "critical"), self.optional("normal")
        rows = [dict(id=rule, kind="maintenance_rule"), dict(id=important, risk_level="critical"),
                dict(id="high", risk_level="high"), dict(id=normal)]
        kept, log = knowledge.select_memories_with_attribution(rows, drop_prob=1)
        self.assertEqual(kept, rows[:3])
        self.assertEqual([e["assignment_prob"] for e in log], [1, 1, 1, 0])
        with self.assertRaises(ValueError):
            knowledge.record_memory_exposure(self.store, self.project, "r", "t", important,
                                             exposed=False, selected=False, assignment_prob=.85)
        task = self.runtime.goal(self.project, "Fix addition in calculator.py before authorization")
        self.runtime.pause(self.project, False)
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(run["task"], task)
        run["_hypothesis_search"] = {"memory_drop_prob": 1}
        self.runtime.process(run)
        self.assertEqual(self.rows(run["id"])[normal]["assignment_prob"], 1)
        self.assertIsNone(self.rows(run["id"])[normal]["policy_id"])
        self.activate_dropout()
        adopted, rejected, revised, automatic = [self.ordinary() for _ in range(4)]
        for run in (adopted, rejected, revised, automatic):
            receipts = self.rows(run["id"])
            self.assertEqual(set(receipts), {normal, rule, important})
            for key in (rule, important):
                item = receipts[key]
                self.assertEqual((item["mandatory"], item["selected"], item["assignment_prob"]), (1, 1, 1))
            item = receipts[normal]
            self.assertEqual((item["assignment_prob"], item["pipeline_passed"], item["policy_id"]),
                             (.85, 1, "randomized"))
            self.assertTrue(all(item[k] is None for k in ("adopted_at", "rejected_at", "rework_at", "reverted_at")))
        stats = knowledge.estimate_memory_utility(self.store, self.project, normal)
        self.assertEqual((stats["pending"], stats["sample_count"], stats["utility"]), (4, 0, None))
        self.runtime.deliver(adopted["id"])
        self.runtime.cancel_task(rejected["task"])
        self.runtime.revise_task(revised["task"], "Include zero in the acceptance checks")
        self.runtime.deliver(automatic["id"], automatic=True)
        for run, action in ((adopted, "adopted"), (rejected, "rejected"), (revised, "rework"), (automatic, None)):
            item = self.rows(run["id"])[normal]
            self.assertEqual(item["pipeline_passed"], 1)
            for column in ("adopted", "rejected", "rework"):
                self.assertEqual(item[column + "_at"] is not None, column == action)
        stats = knowledge.estimate_memory_utility(self.store, self.project, normal)
        self.assertEqual((stats["pending"], stats["sample_count"]), (1, 3))
        observe_terminal(self.store, self.project, adopted["id"], "reverted")
        receipt = self.rows(adopted["id"])[normal]
        self.assertTrue(receipt["adopted_at"] and receipt["reverted_at"] and receipt["pipeline_passed"])
        observe_terminal(self.store, self.project, adopted["id"], "reverted")
        self.assertEqual(self.rows(adopted["id"])[normal], receipt)
        self.assertEqual(knowledge.estimate_memory_utility(self.store, self.project, important)["sample_count"], 0)
        summary = observatory.summary(self.runtime, self.runtime.project(self.project))["memory_utility"]
        self.assertEqual(summary["status"], "insufficient_samples")
        self.assertIsNone(summary["items"][0]["utility"])
        self.assertEqual(summary["exposure_stages"]["reverted"], 3)

    def test_postmerge_regression_is_attributed_to_the_merge_only(self):
        fact = self.optional("sign")
        self.activate_dropout()
        original, subsequent = self.ordinary(), self.ordinary()
        config = self.runtime.config(self.project)

        def feedback(run, merged, head):
            self.runtime.deliver(run["id"])
            self.store.put_setting("run-baseline:" + run["id"],
                                   {"repository": "example/project", "branch": "main", "sha": self.sha})
            now = time.time()
            outcome = dict(merged_sha=merged, merged_at=now - 100)
            self.store.execute("UPDATE runs SET state='merged',result=? WHERE id=?", (encode(outcome), run["id"]))
            run["result"] = encode(outcome)
            delivery.feedback(self.runtime, self.runtime.project(self.project), run, outcome, config, now,
                              shared={(self.project, "main"): (str(self.repo), head, "main")})
            self.assertEqual(outcome["feedback"]["state"], "regressed", outcome)
            return outcome["feedback"]["merge"]["state"], self.rows(run["id"])[fact]

        # The initial local fixture commit actually subtracts. Verify its checks in isolation.
        state, entry = feedback(original, self.sha, self.sha)
        self.assertEqual(state, "regressed")
        self.assertTrue(entry["regressed_at"] and entry["adopted_at"] and entry["pipeline_passed"])
        self.assertIsNone(entry["reverted_at"])

        def change(operator):
            (self.repo / "calculator.py").write_text(f"def add(a, b):\n    return a {operator} b\n")
            git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qam", "change")
            return git(self.repo, "rev-parse", "HEAD")

        state, entry = feedback(subsequent, change("+"), change("-"))
        self.assertEqual(state, "verified")
        self.assertTrue(entry["adopted_at"])
        self.assertIsNone(entry["regressed_at"])

    def test_randomized_threshold_stable_retrieval_frozen_history_and_late_correction(self):
        rule, high, low = self.fact(), self.optional("useful"), self.optional("costly")
        policy = self.activate_dropout()
        config = self.runtime.config(self.project)
        rng = random.Random(626)
        facts = self.store.query("SELECT * FROM project_knowledge ORDER BY created DESC,id")
        def retrieve(frozen=None):
            items = self.runtime.knowledge.retrieve(self.project, "main", self.repo, ["calculator.py"], "addition",
                                                    frozen_rows=frozen)
            return [item["id"] for item in items]

        self.assertEqual(retrieve(), [rule, low, high])
        # Known treatment effects test the estimator and production selector, not model quality.
        adopted = []
        for i in range(80):
            run = "assignment-" + str(i)
            task = self.store.add_task(self.project, "goal", run, "Fix addition " + run)
            self.run_row(task, run, "awaiting_approval", {"evaluation": {"decision": "pass"},
                                                         "review": {"decision": "pass"}})
            self.assertEqual(active_solver_policy(self.store, self.project, compatibility(config), run_id=run), policy)
            _, log = knowledge.select_memories_with_attribution([{"id": high}, {"id": low}], rng=rng,
                                                               drop_prob=policy.memory_drop_prob)
            for entry in log:
                knowledge.record_memory_exposure(self.store, self.project, run, task, **entry)
            knowledge.record_memory_outcome(self.store, run, 1)
            if log[0]["selected"] and not log[1]["selected"]:
                self.runtime.deliver(run)
                adopted.append(run)
            else:
                self.runtime.cancel_task(task)
            if i == 9:
                self.assertEqual(retrieve(), [rule, low, high])
                self.assertIsNone(knowledge.estimate_memory_utility(self.store, self.project, low)["utility"])
        stats = knowledge.estimate_memory_utility(self.store, self.project, high)
        self.assertEqual(stats["sample_count"], 80)
        self.assertTrue(stats["eligible"])
        self.assertGreater(stats["utility"], 0)
        self.assertLess(knowledge.estimate_memory_utility(self.store, self.project, low)["utility"], 0)
        self.assertEqual(retrieve(), [rule, high, low])
        self.assertEqual(retrieve(facts), [rule, low, high])
        self.restart()
        self.assertEqual(retrieve(), [rule, high, low])
        for run in adopted:
            observe_terminal(self.store, self.project, run, "reverted")
        self.assertEqual(knowledge.estimate_memory_utility(self.store, self.project, high)["utility"], 0)
        self.assertEqual(retrieve(), [rule, low, high])

    def test_inadequate_control_and_unreviewed_slots_never_move(self):
        rows = [{"selected": i < 96, "assignment_prob": .85, "outcome": int(i < 96)} for i in range(100)]
        weak = knowledge._memory_effect("weak", rows)
        self.assertGreater(weak["n"], knowledge.MEMORY_MIN_EFFECTIVE)
        self.assertLess(weak["dropped_n"], knowledge.MEMORY_MIN_PER_ARM)
        self.assertFalse(weak["eligible"])
        self.assertIsNone(weak["utility"])
        qualified = dict(n=40, kept_n=24, dropped_n=16, eligible=True, relevance=1)
        items = [dict(qualified, id="bad", utility=-1), dict(weak, id="fixed", relevance=1, token_cost=5000),
                 dict(qualified, id="good", utility=1), dict(qualified, id="critical", risk_level="high", utility=-1)]
        self.assertEqual([r["id"] for r in knowledge.rank_memories_by_utility(items)],
                         ["critical", "good", "fixed", "bad"])

    def test_retries_nonproduction_and_unattested_assignments_do_not_inflate_evidence(self):
        item = self.optional("fact")
        self.activate_dropout()
        config = self.runtime.config(self.project)
        for source in ("evaluation", "goal"):
            task = self.store.add_task(self.project, source, source, "check")
            for i in range(4):
                run = source + str(i)
                self.run_row(task, run, "failed", {})
                if i:
                    active_solver_policy(self.store, self.project, compatibility(config), run_id=run)
                knowledge.record_memory_exposure(self.store, self.project, run, task, item, exposed=i % 2 == 0,
                                                 selected=i % 2 == 0, assignment_prob=.85)
                knowledge.record_memory_outcome(self.store, run, 0)
        effect = knowledge.estimate_memory_utility(self.store, self.project, item)
        self.assertEqual((effect["sample_count"], effect["dropped"], effect["utility"]), (1, 1, None))

    def test_sealed_solver_trial_applies_memory_dropout_without_production_exposures(self):
        from unittest.mock import patch
        from tests.test_runtime import CHECKS
        mandatory_id = self.fact()
        optional_id = self.optional("optional-drop-note")
        cutoff = int(git(self.repo, "show", "-s", "--format=%ct", self.sha)) - 5
        self.store.execute("UPDATE project_knowledge SET created=?,updated=? WHERE project=?",
                           (cutoff, cutoff, self.project))
        self.runtime.configure({"checks": CHECKS, "limits": {"retries": 0}, "evolution": {"enabled": False}}, self.project)
        self.runtime.pause(self.project, False)
        config = self.runtime.config(self.project)
        task_id = self.store.add_task(self.project, "goal", "solver-drop", "Fix addition in calculator.py")
        self.run_row(task_id, "solver-drop-run", "planning", {}, ended=False)
        run = self.store.one("SELECT * FROM runs WHERE id='solver-drop-run'")
        run["config"] = encode(config)
        # Unsealed experiment must reject non-zero memory_drop_prob.
        unsealed_dir = self.root / "unsealed-drop"
        unsealed_ws = snapshot(self.repo, unsealed_dir / "workspace", self.sha)
        with self.assertRaisesRegex(ValueError, "separately frozen search assignment"):
            self.runtime.execute_candidate(
                self.runtime.new_trial_context(run), self.runtime.project(self.project),
                self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,)),
                self.repo, self.sha, unsealed_dir, unsealed_ws, [], experiment=True,
                solver_policy=SolverPolicy(memory_drop_prob=.15))
        # Sealed run_solver_pair exercises dropout on optional knowledge in candidate arm,
        # keeps mandatory rules, and never records production memory_exposures.
        prompts_by_arm = {}
        real_invoke = self.runtime.invoke
        def capture(role, prompt, workspace, active_run, **kwargs):
            if role == "planning":
                arm_name = workspace.parent.name
                prompts_by_arm[arm_name] = prompt
            return real_invoke(role, prompt, workspace, active_run, **kwargs)
        spec = {"task": "Fix addition in calculator.py", "base": self.sha, "source": "real",
                "checks": CHECKS, "repository": str(self.repo), "overlay": None}
        case = {"id": "case-drop", "family": "drop-family", "split": "validation"}
        self.store.execute("INSERT INTO cases VALUES (?,?,?,?,?,0,1)",
                           (case["id"], self.project, case["family"], case["split"], encode(spec)))
        # Force rng.random() >= 0.85 so drop_prob=0.15 drops the optional item deterministically.
        with patch.object(self.runtime, "invoke", side_effect=capture), \
             patch("adaptive_rsi.knowledge.random.SystemRandom.random", return_value=0.95):
            Evolution(self.runtime).run_solver_pair(
                run, self.runtime.project(self.project), case, spec, 0, [], self.root / "solver-drop-trials",
                "cand-drop", config, solver_policy=SolverPolicy(memory_drop_prob=.15))
        self.assertIn(optional_id, prompts_by_arm["stable"])
        self.assertIn(mandatory_id, prompts_by_arm["stable"])
        self.assertNotIn(optional_id, prompts_by_arm["candidate"])
        self.assertIn(mandatory_id, prompts_by_arm["candidate"])
        self.assertEqual(self.store.query("SELECT * FROM memory_exposures"), [])
