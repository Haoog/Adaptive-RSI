"""Regression contracts at the production/experiment and external-delivery boundaries."""
import itertools
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from adaptive_rsi import delivery
from adaptive_rsi.evolution import Evolution, paired_summary
from adaptive_rsi.gitops import git, snapshot
from adaptive_rsi.learning import violation
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.store import Store, encode
from tests.test_runtime import CHECKS, FakeAgent, fixture


class DeterministicGuardrailsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = fixture(self.root / "repo")
        self.store = Store(self.root / "state")
        self.runtime = Runtime(self.store, FakeAgent())
        self.addCleanup(self.runtime.close)
        self.project = self.runtime.add_project(self.repo)
        self.runtime.configure({"checks": CHECKS, "evolution": {"enabled": False}}, self.project)
        self.runtime.pause(self.project, False)

    def claim(self):
        task = self.runtime.goal(self.project, "Fix addition in calculator.py")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        return self.store.one("SELECT * FROM tasks WHERE id=?", (task,)), run

    def test_paired_and_ablation_keep_all_inconclusive_arms(self):
        evolution = Evolution(self.runtime)
        _, run = self.claim()
        self.store.execute("INSERT INTO cases VALUES (?,?,?,?,?,?,?)",
                           ("x", self.project, "family", "validation", encode({"task": "addition"}), 0, 1))
        proposal = {"kind": "strategy", "triggers": ["addition"], "guidance": "check arithmetic"}
        trial = {"case": "x", "split": "validation", "repetition": 0,
                 "stable": {"decision": "fail"}, "candidate": {"decision": "pass"}}
        # Two 4x4 grids cover both an evaluator error and a missing decision, including
        # historical rows whose boolean pass field would otherwise flatten either into fail.
        for fourth in ("error", None):
            for decisions in itertools.product(("pass", "fail", "insufficient_evidence", fourth), repeat=2):
                with self.subTest(decisions=decisions):
                    arms = [{"decision": value, "pass": value == "pass"} for value in decisions]
                    pair = [{**trial, "stable": arms[0], "candidate": arms[1]}]
                    summary = paired_summary(pair, repeats=1)
                    paired = evolution.split_decision(pair, {})
                    with patch.object(evolution, "run_configuration", side_effect=arms) as execute:
                        ablation = evolution.ablate({"id": self.project}, self.root, run,
                                                    {"evolution": {"ablation_cases": 1}}, [], proposal, "c", [trial])
                    self.assertEqual(execute.call_count, 2)
                    self.assertEqual([r["decision"] for r in ablation["rows"][1:3]], list(decisions))
                    if all(d in ("pass", "fail") for d in decisions):
                        self.assertEqual(ablation["state"], "complete")
                        self.assertEqual(ablation["attribution"]["interaction_only"],
                                         ["x"] if decisions == ("fail", "fail") else [])
                        self.assertEqual(summary["inconclusive"], 0)
                    else:
                        self.assertEqual(summary["inconclusive"], 1)
                        self.assertEqual(summary["wins"] + summary["losses"] + summary["ties"], 0)
                        self.assertEqual(paired["decision"], "insufficient_evidence")
                        self.assertEqual(ablation["state"], "insufficient_evidence")
                        self.assertNotIn("interaction_only", ablation["attribution"])
                        for row in ablation["rows"][1:3]:
                            if row["decision"] not in ("pass", "fail"):
                                self.assertIsNone(row["pass"])
                    for report in ({**summary, "state": paired["decision"]}, ablation["attribution"]):
                        self.assertFalse(violation("conclusive_arms", {**report, "decisions": list(decisions)}))

    def test_activation_parity_in_real_pipeline_before_and_after_promotion(self):
        project, knowledge = self.project, self.runtime.knowledge
        old = {"kind": "strategy", "triggers": ["addition"], "guidance": "outdated skill"}
        new = {**old, "guidance": "active skill"}
        now = time.time()
        config = self.runtime.config(project)
        for candidate, proposal, status in (("old", old, "stable"), ("new", new, "ready")):
            self.store.execute("INSERT INTO candidates VALUES (?,?,?,?,?,?,?,?,?)",
                               (candidate, project, "strategy", None, status, encode(proposal), "{}", now, None))
        self.store.execute("INSERT INTO skills VALUES (?,?,?,?,?,?,?,?,?)",
                           Evolution.skill_values(project, "old", old, config, now))
        anchor = dict(branch="main", snapshot=self.repo, paths=["calculator.py"], triggers=["ADDITION"],
                      predicates=[{"op": "symbol_exists", "symbol": "add", "path": "calculator.py"}])
        original = knowledge.record(project, "repository_fact", "API", "old fact", **anchor)
        current = knowledge.record(project, "repository_fact", "API", "active fact", supersedes=original, **anchor)
        knowledge.record(project, "repository_fact", "Absent trigger", "irrelevant",
                         **{**anchor, "triggers": ["payment"]})
        knowledge.record(project, "repository_fact", "Precondition", "only before fix",
                         **{**anchor, "predicates": [{"op": "text_contains", "text": "a - b", "path": "calculator.py"}]})
        task, run = self.claim()
        base = git(self.repo, "rev-parse", "HEAD")
        # The parity fixture represents facts already confirmed before this historical baseline.
        cutoff = int(git(self.repo, "show", "-s", "--format=%ct", base))
        self.store.execute("UPDATE project_knowledge SET created=?,updated=?", (cutoff-1, cutoff-1))
        injected = Evolution.candidate_skill("new", new, now + 1)

        def execute(experiment):
            directory = self.root / ("trial" if experiment else "production")
            workspace = snapshot(self.repo, directory / "workspace", base)
            observations = {}
            invoke = self.runtime.invoke

            def capture(role, prompt, *args, **kwargs):
                if role in ("planning", "implementation", "review"):
                    body = json.loads("{" + prompt.rpartition("\n{")[2])
                    observations[role] = ([item["content"] for item in body.get("skills", [])],
                                          sorted(item["content"] for item in body.get("project_knowledge", [])))
                return invoke(role, prompt, *args, **kwargs)

            # Only route the prompt. The evaluator result is a fixture, not evidence about the patch.
            with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True}), \
                 patch.object(self.runtime, "invoke", side_effect=capture), \
                 patch.object(self.runtime.evaluator, "evaluate", return_value={
                     "decision": "pass", "reason": "routing fixture", "checks": {}, "execution_environment": {}}):
                context = self.runtime.new_trial_context(run) if experiment else run
                self.runtime.execute_candidate(context, self.runtime.project(project), task, self.repo, base,
                                               directory, workspace, [{"kind": "strategy", "content": new}],
                                               experiment=experiment, experiment_skills=[injected] if experiment else None,
                                               baseline_ids=set() if experiment else None)
            return observations

        trial = execute(True)
        self.assertFalse(self.store.query("SELECT 1 FROM knowledge_events WHERE kind IN ('hit','injected')"))
        with self.store.connect() as db:
            Evolution.activate(db, "new", now + 1)
            db.execute("INSERT INTO skills VALUES (?,?,?,?,?,?,?,?,?)",
                       Evolution.skill_values(project, "new", new, config, now + 1))
        production = execute(False)
        self.assertFalse(violation("activation_parity", {"experiment": trial, "production": production}))
        self.assertEqual(production, {"planning": (["active skill"], ["active fact", "only before fix"]),
                                      "implementation": (["active skill"], ["active fact", "only before fix"]),
                                      "review": ([], ["active fact"])})
        events = self.store.query("SELECT * FROM knowledge_events WHERE knowledge_id=? AND kind='injected'", (current,))
        self.assertEqual([json.loads(e["evidence_json"])["stage"] for e in events],
                         ["planning", "implementation", "review"])
        self.assertTrue(all((e["run_id"], e["task_id"], e["commit_sha"]) == (run["id"], task["id"], base)
                            for e in events))
        self.assertEqual(self.store.one("SELECT count(*) n FROM knowledge_events WHERE kind='hit'")["n"], 5)
        self.assertFalse(self.store.query("SELECT 1 FROM knowledge_events WHERE kind='invalidated'"))
        self.assertEqual(self.runtime.memories(project, "payment"), [])
        self.assertEqual(self.runtime.memories(project, "payment", extra=[injected], active_ids=set()), [])

    def test_takeover_blocks_all_writes_and_final_attribution_is_poll_order_independent(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        self.runtime.configure({"github": {"repository": "example/project"},
                                "delivery": {"mode": "pr", "auto_merge": True}}, self.project)
        task, run = self.claim()
        url = "https://github.com/example/project/pull/1"
        self.store.transition(run["id"], "pr_open", {"pr": url}, True)
        base, agent, h1, h2, merged = (c * 40 for c in "12345")
        self.store.put_setting("delivery:" + run["id"], {"head": agent, "base": base, "branch": "main"})
        self.store.put_setting("run-baseline:" + run["id"],
                               {"repository": "example/project", "branch": "main", "sha": base})
        green = {"url": url, "state": "OPEN", "headRefOid": h1, "baseRefName": "main", "baseRefOid": base,
                 "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
                 "statusCheckRollup": [{"name": "verify", "conclusion": "SUCCESS"}]}
        final = {**green, "headRefOid": h2, "state": "MERGED", "mergeCommit": {"oid": merged}}
        receipts = []
        with patch("adaptive_rsi.delivery.checked") as write, patch("adaptive_rsi.delivery.baseline") as fetch, \
                patch("adaptive_rsi.delivery.feedback") as feedback, patch("adaptive_rsi.release.advance") as release:
            for index, prior in enumerate(([], [green], [green, dict(green, headRefOid=agent)],
                                           [green, dict(green, headRefOid=h2, reviewDecision="CHANGES_REQUESTED")])):
                self.store.execute("UPDATE runs SET state='pr_open',result=? WHERE id=?", (encode({"pr": url}), run["id"]))
                self.store.execute("UPDATE tasks SET state='pr_open' WHERE id=?", (task["id"],))
                self.store.put_setting("merge-intent:" + run["id"], {"head": agent})
                for offset, pr in enumerate(prior + [final]):
                    with patch("adaptive_rsi.delivery.pr_view", return_value=pr):
                        delivery.tick(self.runtime, 1000 + 600 * index + 100 * offset)
                    saved = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
                    result = json.loads(saved["result"])
                    self.assertTrue(result["human_takeover"])
                    self.assertFalse(result["close_pending"])
                    self.assertIsNone(self.store.setting("merge-intent:" + run["id"]))
                    self.assertFalse(violation("human_takeover", {**result, "action": "observe"}))
                    if pr["state"] == "OPEN":
                        self.assertEqual(result["delivery_status"], "human_takeover")
                        with self.assertRaises(ValueError):
                            self.runtime.deliver(run["id"], automatic=True)
                self.assertEqual(saved["state"], "unverified_merge")
                receipts.append(tuple(result[k] for k in ("merged_sha", "remote_merged", "merged_verified_candidate",
                                                          "merged_initial_candidate", "includes_external_changes",
                                                          "merged_by_local")))
        self.assertEqual(receipts, [(merged, True, False, False, True, False)] * 4)
        for operation in (write, fetch, feedback, release):
            operation.assert_not_called()
        # Even a historical state repair cannot revive the old automatic approval.
        result.update(evaluation={"decision": "pass"}, review={"decision": "pass"})
        self.store.execute("UPDATE runs SET state='awaiting_approval',result=? WHERE id=?", (encode(result), run["id"]))
        self.store.execute("UPDATE tasks SET state='awaiting_approval' WHERE id=?", (task["id"],))
        with self.assertRaisesRegex(ValueError, "External changes"):
            self.runtime.deliver(run["id"], automatic=True)
        self.assertFalse(self.store.query("SELECT 1 FROM tasks WHERE source='system_publish'"))
        with self.assertRaisesRegex(RuntimeError, "External changes"):
            delivery.publish(self.runtime, self.runtime.project(self.project), task,
                             self.store.one("SELECT * FROM runs WHERE id=?", (run["id"],)),
                             self.repo, self.runtime.config(self.project))
