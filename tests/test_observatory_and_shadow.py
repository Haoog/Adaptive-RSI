"""Real local repositories, SQLite and HTTP. Text fixtures never invoke a provider."""
import contextlib
from dataclasses import FrozenInstanceError
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from adaptive_rsi import knowledge, learning, schema_migrations, shadow
from adaptive_rsi.config import compatibility
from adaptive_rsi.evolution import Evolution
from adaptive_rsi.gitops import git
from adaptive_rsi.maintenance_evidence import record_observation
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.server import Server
from adaptive_rsi.store import Store, encode
from adaptive_rsi.task_value_report import ATTRIBUTIONS, delivery_attribution, report
from scripts import evaluate_learning
from tests.test_runtime import FakeAgent, fixture


class Project(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = fixture(self.root / "repo")
        self.store = Store(self.root / "state")
        self.runtime = Runtime(self.store, FakeAgent())
        self.addCleanup(self.runtime.close)
        self.project = self.runtime.add_project(self.repo)
        self.sha = git(self.repo, "rev-parse", "HEAD")

    def fact(self, **options):
        return self.runtime.knowledge.record(self.project, "maintenance_rule", "Addition", "Preserve signs",
                                             branch="main", snapshot=self.repo, paths=["calculator.py"], **options)

    def guard(self, author="robot"):
        source = self.fact(provenance={"commit_sha": self.sha})
        (self.repo / "notes").write_text("second lesson")
        git(self.repo, "add", "notes")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "lesson")
        self.fact(provenance={"commit_sha": git(self.repo, "rev-parse", "HEAD")})
        asset = learning.Guardrails(self.store).compile(self.project, source, "Review",
                                                       "conclusive_arms", proposed_by=author)
        return source, asset

    def task(self):
        return self.store.add_task(self.project, "goal", "addition", "Fix calculator.py", "Check addition")

    def run_row(self, task, name, state, result, ended=True):
        now = time.time()
        self.store.execute("INSERT INTO runs(id,task,project,state,result,started,ended) VALUES (?,?,?,?,?,?,?)",
                           (name, task, self.project, state, encode(result), now, now if ended else None))
        self.store.execute("UPDATE tasks SET state=?,updated=? WHERE id=?", (state, now, task))


class ShadowTest(Project):
    def test_frozen_context_is_deep_and_rejects_posthoc_assignment(self):
        route = {"models": [{"model": "old"}]}
        ctx = shadow.ExperimentContext("B", "A", self.sha, [], route, "family")
        route["models"][0]["model"] = "new"
        self.assertEqual(ctx.as_dict()["model_configuration"]["models"][0]["model"], "old")
        with self.assertRaises(TypeError):
            ctx.model_configuration["models"][0]["model"] = "forged"
        with self.assertRaises(FrozenInstanceError):
            ctx.task_family = "later"
        for kwargs in ({"assigned_before_execution": False}, {"assignment_probability": 0},
                       {"outcome_window_days": True}):
            with self.assertRaises(ValueError):
                shadow.ExperimentContext("B", "A", self.sha, [], route, "family", **kwargs)

    def test_actual_parallel_arms_are_text_only_and_do_not_touch_production(self):
        self.fact()
        task = self.task()
        barrier = threading.Barrier(2, timeout=5)
        prompts = []
        def transport(role, prompt):
            self.assertTrue(self.store.one("SELECT 1 FROM shadow_observations WHERE finished IS NULL"))
            prompts.append(json.loads(prompt.split("\n", 1)[1]))
            barrier.wait()
            return '{"action":"deliver","decision":"pass"}'
        def snapshot():
            return [self.store.query("SELECT * FROM " + name) for name in
                    ("knowledge_events", "project_knowledge", "tasks", "runs", "calls", "skills", "candidates", "events")]
        before = snapshot()
        with patch.object(self.runtime, "invoke", side_effect=AssertionError), patch.object(
                self.runtime, "deliver", side_effect=AssertionError):
            result = Evolution(self.runtime).shadow_compare(self.project, task, "planning", transport, family="test")
        self.assertEqual(before, snapshot())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(sorted(len(p.pop("project_knowledge")) for p in prompts), [0, 1])
        self.assertEqual(*prompts)
        self.assertTrue(all(a["status"] == "complete" for a in result["results"].values()))
        self.assertEqual(shadow.cohort_summary(self.store, self.project, result["cohort"])["pending"], 1)
        shadow.adjudicate(self.store, self.project, result["id"], "win", reviewer="human:test")
        with self.assertRaises(ValueError):
            shadow.adjudicate(self.store, self.project, result["id"], "loss", reviewer="human:test")
        with self.assertRaises(ValueError):
            Evolution(self.runtime).shadow_compare(self.project, task, "implementation", transport, family="test")

    def test_failed_arm_and_repeated_families_cannot_inflate_votes(self):
        task = self.task()
        def observe(fn):
            return Evolution(self.runtime).shadow_compare(self.project, task, "discovery", fn, family="one")
        for _ in range(2):
            row = observe(lambda *a: "result")
            shadow.adjudicate(self.store, self.project, row["id"], "win", reviewer="human:host")
        bad = observe(lambda *a: 1 / 0)
        with self.assertRaises(ValueError):
            shadow.adjudicate(self.store, self.project, bad["id"], "loss", reviewer="human:host")
        self.assertEqual(shadow.cohort_summary(self.store, self.project, bad["cohort"])["e_process"]["samples"], 1)

    def test_assignment_order_and_clean_tree_are_required(self):
        task = self.task()
        def observe(family):
            return Evolution(self.runtime).shadow_compare(self.project, task, "planning", lambda *a: "ok", family=family)
        first, second = observe("first"), observe("second")
        shadow.adjudicate(self.store, self.project, second["id"], "win", reviewer="human:test")
        result = shadow.cohort_summary(self.store, self.project, first["cohort"])
        self.assertEqual((result["held"], result["e_process"]["samples"]), (1, 0))
        shadow.adjudicate(self.store, self.project, first["id"], "loss", reviewer="human:test",
                          hard_regressions=["permissions"])
        result = shadow.cohort_summary(self.store, self.project, first["cohort"])
        self.assertEqual((result["decision"], result["e_process"]["samples"]), ("veto", 2))
        (self.repo / "calculator.py").write_text("changed")
        with self.assertRaises(ValueError):
            observe("third")
        self.assertEqual((self.repo / "calculator.py").read_text(), "changed")

    def test_anytime_evidence_and_veto_are_separate(self):
        for n, expected, crossed in ((0, 1, False), (5, 7.59375, False), (8, 25.62890625, True)):
            test = shadow.e_process(n, 0)
            self.assertAlmostEqual(test["e_value"], expected)
            self.assertEqual((test["threshold"], test["anytime_valid"]), (20, crossed))
        for counts in ((-1, 1), (True, 1), (1, 0, 0.4), (3, 0, .75, 0)):
            with self.assertRaises(ValueError):
                shadow.e_process(*counts)
        self.assertTrue(shadow.e_process(2000, 0)["overflow"])
        self.assertEqual(shadow.assess_regressions(10, 1)["decision"], "positive_evidence")
        for kind in shadow.HARD_CONSTRAINTS:
            self.assertEqual(shadow.assess_regressions(10, 1, hard_regressions=[kind])["decision"], "veto")
        self.assertFalse(shadow.assess_regressions(1, 2)["observed_non_inferior"])

    def test_v15_upgrade_is_additive(self):
        state = self.root / "v15"
        with patch.object(schema_migrations, "SCRIPTS", tuple(s for s in schema_migrations.SCRIPTS if s[0] <= 15)):
            old = Store(state)
            old.execute("INSERT INTO projects VALUES ('p','test','fixture','{}',1,1)")
            old.close()
        current = Store(state)
        self.addCleanup(current.close)
        self.assertEqual(current.schema_migrations()[-1]["version"], schema_migrations.SCRIPTS[-1][0])
        self.assertTrue(current.one("SELECT 1 FROM projects WHERE id='p'"))
        self.assertEqual(current.query("SELECT * FROM shadow_observations"), [])


class AttributionTest(Project):
    def test_six_attributions_rework_and_funnel(self):
        sha, head = "c" * 40, "b" * 40
        direct = dict(merged_sha=sha, delivery_status="merged", merged_verified_candidate=True,
                      remote_merged=True, merge_target_verified=True, merged_initial_candidate=True,
                      includes_external_changes=False, pr_versions={"initial_candidate_sha": head, "merge_sha": sha})
        changed = dict(direct, includes_external_changes=True, merged_verified_candidate=False,
                       merged_initial_candidate=False, delivery_status="unverified_merge",
                       pr_versions={**direct["pr_versions"], "external_head_sha": "e" * 40})
        self.assertEqual(delivery_attribution("merged", dict(direct, human_takeover=True)), "direct_merge")
        self.assertEqual(delivery_attribution("merged", dict(direct, merged_initial_candidate=False)), "unknown")
        self.assertEqual(delivery_attribution("merged", dict(direct, merged_sha="f" * 40)), "unknown")
        self.assertEqual(delivery_attribution("unverified_merge", dict(changed, merge_target_verified=False)), "unknown")
        for index, (state, evidence) in enumerate((
            ("merged", direct), ("unverified_merge", changed),
            ("pr_open", {"human_takeover": True}), ("pr_closed", {"delivery_status": "closed"}),
            ("reverted", dict(direct, pr_versions={**direct["pr_versions"], "post_merge_outcome": "reverted"})),
            ("deferred", {}),
        )):
            task = self.store.add_task(self.project, "inspection", str(index), "Finding", observation={"run": index})
            if index == 0:
                with self.store.connect() as db:
                    record_observation(db, task, {"run": "duplicate"}, "retained")
                evidence.update(evaluation={"decision": "pass", "checks": {"candidate": [{"passed": True}]}},
                                review={"decision": "pass"})
            run = "run-" + str(index)
            self.run_row(task, run, state, {**evidence, "merged_at": time.time() + 0.1})
            if index in (3, 5):
                self.store.event("value_feedback", "rating", self.project, run,
                                 {"task": task, "rating": "false_positive" if index == 3 else "unnecessary"})
        window = report(self.store, [0, time.time() + 2], self.project)["windows"][0]["maintenance"]
        self.assertEqual(window["attribution"], dict.fromkeys(ATTRIBUTIONS, 1))
        self.assertEqual((window["first_pass"], window["rework"]), (1, 1))
        self.assertEqual(window["funnel"], {"discovered": 7, "deduplicated": 1, "rediscovered": 0, "unique_tasks": 6,
                         "deferred": 1, "filtered": 1, "executed": 4, "confirmed_adoptions": 2,
                         "false_positive": 1, "unnecessary": 1})
        for field in ("usd_per_confirmed_adoption", "saved_hours", "intelligence_improvement_percent"):
            self.assertIsNone(window[field])
        self.assertEqual(window["cost_reason"], "incomplete_call_costs")

    def test_priced_cost_and_incomplete_usage_cannot_be_confused(self):
        self.run_row(self.task(), "done", "merged", {"merged_verified_candidate": True, "merged_sha": self.sha,
                     "delivery_status": "merged", "merged_at": time.time() + .1})
        self.store.execute("INSERT INTO calls(id,project,run,state,created,tokens,usage_known,unit_price) "
                           "VALUES ('call',?,'done','completed',?,1000,1,2)", (self.project, time.time()))
        def cost():
            return report(self.store, [0, time.time() + 1], self.project)["windows"][0]["maintenance"]
        self.assertEqual(cost()["usd_per_confirmed_adoption"], .002)
        self.store.execute("UPDATE calls SET unit_price=NULL")
        self.assertIsNone(cost()["usd_per_confirmed_adoption"])
        self.store.execute("UPDATE calls SET unit_price=0")
        self.assertEqual(cost()["usd_per_confirmed_adoption"], 0)

    def test_real_model_config_switch_and_missing_assets(self):
        source, asset = self.guard()
        old = self.runtime.config(self.project)
        self.store.execute("INSERT INTO candidates VALUES ('policy',?,'strategy',NULL,'stable','{}',?,1,1)",
                           (self.project, encode({"compatibility": compatibility(old)})))
        before = knowledge.asset_snapshot(self.store, self.project)
        self.runtime.configure({"models": {"implementation": {"model": "gpt-5.4"}}}, self.project)
        new = self.runtime.config(self.project)
        def observed():
            return knowledge.verify_cross_model_retention(self.store, self.project, old, new, before=before)
        result = observed()
        for kind in ("knowledge", "guardrails"):
            self.assertEqual(result[kind]["retention_rate"], 1)
        self.assertEqual(result["affected_strategies"][0]["id"], "policy")
        self.runtime.knowledge.revoke(self.project, source, "stale")
        self.assertEqual(observed()["guardrails"]["missing_or_changed"], [asset])
        self.assertEqual(observed()["knowledge"]["retention_rate"], .5)


class ObservatoryTest(Project):
    def setUp(self):
        super().setUp()
        self.server = Server(self.runtime)
        thread = threading.Thread(target=self.server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.store.execute("INSERT INTO projects VALUES ('other','Other',?,'{}',1,1)", (str(self.root / "missing"),))

    def request(self, path, body=None, *, status=200, auth=True, csrf=True):
        headers = {"Content-Type": "application/json", "Origin": self.server.origin}
        if auth:
            headers["Cookie"] = self.server.cookie + "=" + self.server.token
        if csrf:
            headers["X-RSI-CSRF"] = self.server.csrf
        if body is None and "?" not in path:
            path += "?project=" + self.project
        data = None if body is None else encode(body).encode()
        request = urllib.request.Request(self.server.local_origin + "/api/observatory/" + path, data, headers)
        try:
            response = urllib.request.urlopen(request, timeout=6)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            result = json.load(response)
            self.assertEqual(response.status, status, result)
            return result

    def draft(self, rule="One"):
        with self.store.connect() as db:
            return learning._draft(db, self.project, "main", self.sha, ["calculator.py"], "correctness_fix",
                                   rule, "reason", "gap", {})

    def payload(self, identifier, **kwargs):
        return {"project": self.project, "id": identifier, "source": "human:console", **kwargs}

    def test_empty_views_are_read_only_authenticated_and_project_scoped(self):
        for path in ("summary", "lineage", "repo-map", "learning"):
            self.request(path, status=401, auth=False)
            self.request(path + "?project=other&project=other", status=400)
            self.request(path + "?project=other&extra=", status=400)
            self.request(path + "?project=absent", status=400)
            self.assertEqual(self.request(path + "?project=other")["project"], "other")
        self.assertIsNone(self.request("summary")["track"]["run"])
        self.assertEqual(self.request("lineage")["nodes"], [])
        self.assertEqual(self.request("learning")["shadow"], [])
        self.assertTrue(all(not v["available"] and v["reason"] for v in
                            self.request("repo-map?project=other")["layers"].values()))
        self.assertFalse(self.store.query("SELECT 1 FROM knowledge_events"))
        self.assertFalse(self.store.query("SELECT 1 FROM calls"))

    def test_mutations_require_csrf_source_owner_and_field_allowlist(self):
        for route in ("learning/decide", "knowledge/revoke", "guardrails/promote"):
            self.request(route, {}, csrf=False, status=403)
            self.request(route, {}, auth=False, status=401)
        body = self.payload(self.draft(), decision="confirm")
        for change in ({"project": "other"}, {"source": "model:agent"}, {"source": "human:spoof"},
                       {"edits": {"branch": "bad"}}, {"decision": "ignored"}, {"id": []}, {"tier": "enforce"}):
            self.request("learning/decide", {**body, **change}, status=400)
        self.assertFalse(self.store.query("SELECT 1 FROM project_knowledge"))
        self.request("learning/decide", {**body, "decision": "dismiss"})
        self.request("learning/decide", body, status=400)
        self.assertEqual(self.request("learning")["learning_candidates"][0]["status"], "ignored")

    def test_confirm_use_and_revoke_preserve_history(self):
        draft = self.draft()
        self.assertEqual(self.request("summary")["priorities"][0]["kind"], "pending_learning")
        result = self.request("learning/decide", self.payload(draft, decision="confirm", edits={"rule": "Edited"}))
        identifier = result["knowledge_id"]
        graph = self.request("lineage")
        self.assertEqual(graph["summary"]["confirmed"], 1)
        self.assertTrue(any(n.get("title") == "Edited" and n.get("commit_sha") == self.sha for n in graph["nodes"]))
        self.assertTrue(any(n.get("evidence", {}).get("confirmed_by") == "human:console" for n in graph["nodes"]))
        task = self.task()
        self.run_row(task, "run", "failed", {"files": ["calculator.py"], "evaluation": {"checks": {
            "baseline": [{"passed": False}], "candidate": [{"passed": True}]}}})
        self.runtime.knowledge.injected(self.project, [{"id": identifier}], "planning", {"id": "run", "task": task}, self.sha)
        self.assertEqual(self.request("lineage")["summary"]["used"], 1)
        self.assertEqual(self.request("lineage")["summary"]["proven"], 0)
        track = self.request("summary")["track"]
        self.assertEqual((track["baseline_failed"], track["candidate_passed"], len(track["verification"])), (1, 1, 3))
        mapped = self.request("repo-map")
        self.assertEqual(mapped, self.request("repo-map"))
        for layer in ("knowledge", "confirmed_defects", "git_activity"):
            self.assertTrue(mapped["layers"][layer]["available"])
        self.request("knowledge/revoke", self.payload(identifier, reason=" "), status=400)
        self.request("knowledge/revoke", self.payload(identifier, reason="expired"))
        self.assertEqual(self.request("learning")["project_knowledge"][0]["status"], "revoked")
        self.assertTrue(any(n.get("evidence", {}).get("reason") == "expired" for n in self.request("lineage")["nodes"]))

    def test_replay_receipt_required_and_manual_review_alone_is_not_a_production_stop(self):
        source, asset = self.guard()
        route = "guardrails/promote"
        enforce = self.payload(asset, tier="enforce", replay_digest="e" * 64)
        self.request(route, enforce, status=400)
        self.request(route, self.payload(asset, tier="advise"))
        self.request(route, enforce, status=400)
        self.request(route, {**enforce, "replay": {"detected": 10}}, status=400)
        engine = learning.Guardrails(self.store, lambda *a: {"type": "human", "id": "host"})
        mistake = {"decisions": ["error", "fail"], "state": "complete", "commit_sha": self.sha}
        replay = engine.replay(self.project, asset, [mistake], [dict(mistake, state="insufficient_evidence")],
                               [dict(mistake, decisions=["pass", "fail"])])
        self.request(route, enforce, status=400)
        self.request(route, {**enforce, "replay_digest": replay["digest"]})
        self.assertTrue(self.request("repo-map")["layers"]["guardrails"]["available"])
        self.assertTrue(engine.check(self.project, asset, "main", mistake)["blocked"])
        self.assertEqual(self.request("summary")["maintenance"]["prevented_regressions"], 0)
        hit = self.store.one("SELECT seq FROM knowledge_events WHERE kind='guardrail_hit'")["seq"]
        engine.adjudicate(self.project, hit, confirmed=True, receipt="checked")
        self.assertEqual(self.request("summary")["maintenance"]["prevented_regressions"], 0)
        graph = self.request("lineage")
        self.assertTrue(any(n["kind"] == "guardrail_reviewed" for n in graph["nodes"]))
        self.assertFalse(any(n["kind"] == "prevented_regression" for n in graph["nodes"]))
        self.request("knowledge/revoke", self.payload(source, reason="retire"))
        self.assertEqual(self.request("learning")["guardrail_assets"][0]["status"], "retired")

    def test_shadow_reaches_inspector_but_never_counts_as_a_hit(self):
        self.fact()
        row = Evolution(self.runtime).shadow_compare(self.project, self.task(), "review", lambda *a: "text",
                                                     family="family", patch="+change")
        self.assertEqual(self.request("learning")["shadow"][0]["id"], row["id"])
        summary = self.request("summary")
        self.assertEqual(summary["learning"]["used"], 0)
        self.assertEqual(summary["inspector"]["shadow"]["assessment"]["e_process"]["samples"], 0)

    def test_console_cannot_approve_its_own_guard_or_another_project(self):
        source, asset = self.guard("human:console")
        self.request("knowledge/revoke", self.payload(source, project="other", reason="wrong project"), status=400)
        self.request("guardrails/promote", self.payload(asset, project="other", tier="advise"), status=400)
        self.request("guardrails/promote", self.payload(asset, tier="advise"))
        mistake = {"decisions": ["error", "pass"], "state": "complete", "commit_sha": self.sha}
        replay = learning.Guardrails(self.store).replay(self.project, asset, [mistake],
                [dict(mistake, state="insufficient_evidence")], [dict(mistake, decisions=["pass", "pass"])])
        denial = self.request("guardrails/promote", self.payload(asset, tier="enforce",
                                                                replay_digest=replay["digest"]), status=400)
        self.assertEqual(denial, {"error": "Independent human confirmation required", "error_code": "validation_error"})
        self.assertEqual(self.request("learning")["guardrail_assets"][0]["tier"], "advise")

    def test_edited_counts_cannot_hide_a_false_positive(self):
        _, asset = self.guard()
        self.request("guardrails/promote", self.payload(asset, tier="advise"))
        mistake = {"decisions": ["error", "pass"], "state": "complete", "commit_sha": self.sha}
        replay = learning.Guardrails(self.store).replay(self.project, asset, [mistake],
                [dict(mistake, state="insufficient_evidence")], [mistake])
        self.store.execute("UPDATE guardrail_assets SET evidence_json=json_set(evidence_json,"
                           "'$.replay.false_positives',0,'$.replay.false_positive_rate',0) WHERE id=?", (asset,))
        denial = self.request("guardrails/promote", self.payload(asset, tier="enforce",
                                                                replay_digest=replay["digest"]), status=400)
        self.assertEqual(denial, {"error": "Clean, complete historical replay required", "error_code": "validation_error"})
        self.assertEqual(self.request("learning")["guardrail_assets"][0]["tier"], "advise")

    def test_inspector_uses_actual_fresh_cases_compatible_policies_and_open_prs(self):
        case = {"task": "test", "repository": str(self.repo), "base": self.sha}
        for i, (used, active) in enumerate(((0, True), (1, True), (0, False))):
            self.store.execute("INSERT INTO cases VALUES (?,?,?,'holdout',?,?,1)",
                               (str(i), self.project, str(i), encode(dict(case, active=active)), used))
        self.store.execute("INSERT INTO candidates VALUES ('old',?,'strategy',NULL,'stable','{}',?,1,1)",
                           (self.project, encode({"compatibility": "outdated"})))
        self.run_row(self.task(), "takeover", "pr_open", {"human_takeover": True, "remote_merged": False})
        result = self.request("summary")
        self.assertEqual(result["inspector"]["fresh_holdout"], 1)
        self.assertFalse(result["inspector"]["policies"][0]["compatible"])
        self.assertEqual(result["priorities"][0]["kind"], "human_takeover")
        self.assertEqual(result["maintenance"]["attribution"]["human_takeover"], 1)
        # The menu shows the total, even when the inbox list is capped.
        for i in range(25):
            self.run_row(self.task(), "more-" + str(i), "pr_open", {"human_takeover": True})
        result = self.request("summary")
        self.assertEqual(len(result["priorities"]), 25)
        self.assertEqual(result["priority_counts"]["human_takeover"], 26)


class ScriptTest(unittest.TestCase):
    def run_script(self, experiment, limit):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            output = subprocess.check_output([sys.executable, "-B", str(Path(evaluate_learning.__file__)),
                                              "--experiment", experiment, "--mode", "simulated", "--max-calls",
                                              str(limit), "--output", directory], cwd=directory, timeout=15)
            result = json.loads(output)
            self.assertEqual(result, json.loads((path / "report.json").read_text()))
            self.assertIn("simulated", (path / "report.md").read_text())
            self.assertEqual(result["real_calls"], 0)
            key = path / "unblind.json"
            return result, json.loads(key.read_text()) if key.exists() else None

    def test_simulated_blind_pairs_truncate_without_singletons(self):
        result, key = self.run_script("b-vs-a", 5)
        self.assertEqual((result["calls"], len(result["pairs"]), result["budget_truncated"]), (4, 2, True))
        self.assertEqual([row["order"] for row in key], ["BA", "AB"])
        self.assertTrue(all("order" not in row and row["winner"] is None for row in result["pairs"]))
        self.assertEqual(self.run_script("b-vs-a", 1)[0]["calls"], 0)

    def test_simulated_zero_call_replay_and_contamination_check(self):
        result, key = self.run_script("d0-vs-b", 0)
        self.assertEqual(result["calls"], 0)
        self.assertIsNone(key)
        self.assertEqual(set(result["splits"]), {"regression", "variants"})
        for row in result["splits"].values():
            self.assertEqual((row["detection_rate"], row["false_positive_rate"]), (1, 0))
            self.assertGreaterEqual(row["elapsed_seconds"], 0)
        data = evaluate_learning.fixtures("d0-vs-b")
        data["variants"] = data["regression"]
        with self.assertRaises(ValueError):
            evaluate_learning.offline(data)

    def test_live_requires_explicit_configuration_and_bills_failed_attempts(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(evaluate_learning, "post_json",
                side_effect=TimeoutError) as post, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            manifest = Path(directory) / "input.json"
            manifest.write_text(encode(evaluate_learning.fixtures("b-vs-a")))
            args = ["--experiment", "b-vs-a", "--mode", "live", "--input", str(manifest),
                    "--output", directory, "--max-calls", "3"]
            with self.assertRaises(SystemExit):
                evaluate_learning.main(args)
            post.assert_not_called()
            with patch.dict("os.environ", RSI_EVALUATION_API_KEY="fixture"):
                evaluate_learning.main(args + ["--base-url", "https://fixture.invalid/v1", "--model", "fixture"])
            self.assertEqual(post.call_count, 2)
            self.assertNotIn("tools", post.call_args.args[1])
            result = json.loads((Path(directory) / "report.json").read_text())
            self.assertEqual(result["pairs"][0]["status"], "inconclusive")
