import json
import platform
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from adaptive_rsi.config import BUILTIN_PROVIDERS, DEFAULTS, compatibility, fingerprint, merge
from adaptive_rsi.agent import CodexAgent
from adaptive_rsi.context import _code_index, _code_map_cached, code_map, related, terms
from adaptive_rsi.dashboard import records
from adaptive_rsi.discovery import related_task, value_priority
from adaptive_rsi.evolution import Evolution
from adaptive_rsi.evaluator import CACHE_STDERR_LIMIT, Evaluator, _isolated_test_check, freeze_harness
from adaptive_rsi.gitops import git, snapshot
from adaptive_rsi.readiness import budget, inspect as readiness
from adaptive_rsi.recovery import failure
from adaptive_rsi.review import risk_review_required
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.pipeline import (_evaluation_source, _review_evidence, _reusable_evaluation,
                                   _stage_config, _uses_test_first)
from adaptive_rsi.store import Store, encode
from adaptive_rsi.workflow import change_kind, improvement, supports_test_first
from tests.test_runtime import CHECKS, FakeAgent, fixture


class ReliabilityTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.repo = fixture(self.root / "project")
        self.store = Store(self.root / "state")
        self.runtime = Runtime(self.store, FakeAgent())
        self.project = self.runtime.add_project(self.repo)
        self.runtime.configure({"checks": CHECKS, "limits": {"retries": 0}, "evolution": {"enabled": False}}, self.project)
        self.runtime.pause(self.project, False)

    def tearDown(self):
        self.runtime.close()
        self.temp.cleanup()

    def claim(self, text="Fix addition"):
        task = self.runtime.goal(self.project, text)
        return task, self.store.claim(self.project, self.runtime.config(self.project))

    def test_legacy_budget_settings_no_longer_block_readiness(self):
        self.runtime.configure({"limits": {"daily_calls": 3}}, self.project)
        self.assertTrue(budget(self.store, self.project, self.runtime.config(self.project), 400)["ready"])
        self.assertEqual(self.runtime.config(self.project)["limits"]["daily_calls"], 0)

    def test_missing_dependencies_block_before_planning(self):
        self.runtime.configure({"environment": {"seed_paths": ["missing-dependencies"]}}, self.project)
        task, run = self.claim()
        self.runtime.process(run)
        self.assertEqual(self.runtime.agent.roles, [])
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertFalse(next(i for i in result["readiness"]["items"] if i["code"] == "dependencies")["ready"])

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_configuration_change_uses_test_first_without_independent_acceptance(self):
        class ConfigurationPlan(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                result = super().invoke(role, *args, **kwargs)
                if role == "planning":
                    result["change_kind"] = "configuration"
                return result
        self.runtime.agent = ConfigurationPlan()
        task, run = self.claim("Configure the addition behavior")
        self.runtime.process(run)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        result = json.loads(row["result"])
        self.assertEqual(row["state"], "awaiting_approval", result)
        self.assertEqual(result["evaluation"]["improvement"]["kind"], "configuration")
        self.assertEqual(result["evaluation"]["improvement"]["decision"], "pass")
        self.assertNotIn("acceptance", [role for role, _ in self.runtime.agent.roles])
        scope = self.store.root / "runs" / run["id"] / "tool-scope.json"
        self.assertEqual(json.loads(scope.read_text()), {"paths": ["calculator.py", "tests"],
                                                       "directories": ["tests"]})

    def test_injected_transport_is_available_without_bypassing_real_codex_requirement(self):
        import shutil
        system_which = shutil.which
        with patch("adaptive_rsi.agent.shutil.which", side_effect=lambda name: None if name == "codex" else system_which(name)):
            simulated = readiness(self.runtime, self.runtime.project(self.project))
            self.assertTrue(all(i["ready"] for i in simulated["items"] if i["code"] == "model"))
            self.runtime.agent = CodexAgent(self.store)
            real = readiness(self.runtime, self.runtime.project(self.project))
            self.assertTrue(all(not i["ready"] for i in real["items"] if i["code"] == "model"))
            self.assertFalse(real["ready"])
        self.assertEqual(self.store.query("SELECT * FROM calls"), [])

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    # 测试 ID 被 CI 矩阵固定（.github/workflows/checks.yml macos_sandbox_flows），
    # 行为已改为复用已完成评估：补丁与检查配置不变时不再重跑评价阶段。
    def test_review_outage_reuses_plan_and_patch_but_reruns_checks(self):
        class Outage(FakeAgent):
            unavailable = True
            def invoke(self, role, *args, **kwargs):
                if role == "review" and self.unavailable:
                    self.unavailable = False
                    raise RuntimeError("Provider connection timeout")
                return super().invoke(role, *args, **kwargs)
        self.runtime.agent = Outage()
        task, run = self.claim()
        with patch.object(self.runtime.evaluator, "evaluate", wraps=self.runtime.evaluator.evaluate) as evaluate:
            self.runtime.process(run)
            self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "queued")
            self.runtime.retry(task)
            second = self.store.claim(self.project, self.runtime.config(self.project))
            self.runtime.process(second)
            # 恢复时补丁未变、检查配置一致，已完成的评价随候选一起复用。
            self.assertEqual(evaluate.call_count, 1)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")
        roles = [r[0] for r in self.runtime.agent.roles]
        self.assertEqual(roles.count("planning"), 1)
        self.assertEqual(roles.count("acceptance"), 0)
        self.assertEqual(roles.count("implementation"), 1)
        stages = {r["stage"] for r in self.store.query("SELECT stage FROM stages WHERE run=?", (second["id"],))}
        self.assertTrue({"planning", "implementation", "evaluation", "review"} <= stages)

    def _skill_retry_agent(self):
        """Fail one review, then document a change so the retry exercises stage reuse."""
        class Outage(FakeAgent):
            unavailable = True

            def __init__(self):
                super().__init__()
                self.planning_prompts = []
                self.implementations = 0

            def invoke(self, role, prompt, *args, **kwargs):
                if role == "planning":
                    self.planning_prompts.append(prompt)
                    result = super().invoke(role, prompt, *args, **kwargs)
                    # Documentation keeps this regression off the sandbox-only
                    # test-first path while still exercising plan and candidate reuse.
                    result.update(change_kind="documentation", scope=["docs"])
                    return result
                if role == "implementation":
                    self.implementations += 1
                    (args[0] / "docs").mkdir(exist_ok=True)
                    (args[0] / "docs/guide.md").write_text("guide\n")
                    return {"summary": "Documented the arithmetic contract"}
                if role == "review" and self.unavailable:
                    self.unavailable = False
                    raise RuntimeError("Provider connection timeout")
                return super().invoke(role, prompt, *args, **kwargs)
        return Outage()

    def _strategy_candidate(self, now):
        self.store.execute("INSERT INTO candidates(id,project,kind,parent,status,content,evidence,created,promoted) "
                           "VALUES(?,?,?,?,?,?,?,?,?)",
                           ("cand-skill", self.project, "strategy", None, "stable",
                            json.dumps({"guidance": "existing guidance"}), "{}", now, now))

    def _insert_skill(self, skill, triggers, content, expires, now):
        self.store.execute("INSERT INTO skills(id,project,task,status,triggers,content,evidence,expires,created) "
                           "VALUES(?,?,?,?,?,?,?,?,?)",
                           (skill, self.project, None, "verified", json.dumps(triggers), content,
                            json.dumps({"candidate": "cand-skill"}), expires, now))

    def test_promoted_skill_invalidates_reused_plan_and_candidate(self):
        """A skill promoted between attempts must reach the retried prompts.

        Planning and implementation prompts carry the retrieved skills, so a new
        matching skill has to invalidate the cached plan and candidate; otherwise
        the retry silently ships the pre-promotion result.
        """
        now = time.time()
        self._strategy_candidate(now)
        agent = self._skill_retry_agent()
        self.runtime.agent = agent
        task, run = self.claim("Document addition")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "pass", "reason": "Configured checks passed",
                 "checks": {"candidate": [{"name": CHECKS[0]["name"], "passed": True, "exit_code": 0}]},
                 "execution_environment": None}):
            self.runtime.process(run)
            self.assertEqual([role for role, _ in agent.roles].count("planning"), 1)
            self.assertEqual(agent.implementations, 1)
            # The review outage requeues the task for the retry that follows.
            self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "queued")

            self._insert_skill("skill-boundary", ["addition"],
                               "NEW SKILL: reproduce boundary cases before editing", now + 3600, now)
            body = self.store.one("SELECT body FROM tasks WHERE id=?", (task,))["body"]
            self.assertTrue(any("NEW SKILL" in item["content"]
                                for item in self.runtime.memories(self.project, body)))
            agent.roles.clear()
            agent.planning_prompts.clear()
            agent.implementations = 0
            self.runtime.retry(task)
            second = self.store.claim(self.project, self.runtime.config(self.project))
            self.runtime.process(second)

        roles = [role for role, _ in agent.roles]
        self.assertEqual(roles.count("planning"), 1)
        self.assertEqual(agent.implementations, 1)
        self.assertTrue(any("NEW SKILL" in prompt for prompt in agent.planning_prompts))
        first_plan = self.store.one("SELECT signature FROM stages WHERE run=? AND stage='planning'", (run["id"],))
        second_plan = self.store.one("SELECT signature FROM stages WHERE run=? AND stage='planning'", (second["id"],))
        self.assertNotEqual(first_plan["signature"], second_plan["signature"])
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (second["id"],))["state"],
                         "awaiting_approval")

    def test_unretrievable_skills_do_not_invalidate_reused_stages(self):
        """Expired or non-matching skills never reach the prompt, so they keep the cache warm."""
        now = time.time()
        self._strategy_candidate(now)
        agent = self._skill_retry_agent()
        self.runtime.agent = agent
        task, run = self.claim("Document addition")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "pass", "reason": "Configured checks passed",
                 "checks": {"candidate": [{"name": CHECKS[0]["name"], "passed": True, "exit_code": 0}]},
                 "execution_environment": None}):
            self.runtime.process(run)
            self.assertEqual(agent.implementations, 1)
            self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "queued")
            # One matching skill is already expired; the other never matches the task.
            self._insert_skill("skill-expired", ["addition"], "EXPIRED SKILL: stale guidance", now - 1, now)
            self._insert_skill("skill-unrelated", ["kubernetes"], "UNRELATED SKILL: deploy guidance",
                               now + 3600, now)
            agent.roles.clear()
            agent.implementations = 0
            self.runtime.retry(task)
            second = self.store.claim(self.project, self.runtime.config(self.project))
            self.runtime.process(second)

        roles = [role for role, _ in agent.roles]
        self.assertEqual(roles.count("planning"), 0)
        self.assertEqual(agent.implementations, 0)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (second["id"],))["state"],
                         "awaiting_approval")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_implementation_route_change_reuses_plan_without_acceptance(self):
        class Outage(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                if role == "implementation":
                    route = kwargs.get("config", args[4] if len(args) > 4 else {})["models"][role]
                    self.roles.append((role, route))
                    raise RuntimeError("Provider connection timeout")
                return super().invoke(role, *args, **kwargs)
        self.runtime.agent = Outage()
        task, run = self.claim()
        self.runtime.process(run)
        self.runtime.configure({"models": {"implementation": {"effort": "high"}}}, self.project)
        self.runtime.retry(task)
        second = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(second)
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("planning"), 1)
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("acceptance"), 0)
        implementations = [route for role, route in self.runtime.agent.roles if role == "implementation"]
        self.assertEqual([route["effort"] for route in implementations], ["max", "high"])

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_completed_review_is_reused_after_a_post_review_failure(self):
        task, run = self.claim()
        triggered = [False]
        def cancel_after_review(current):
            if not triggered[0] and self.store.one("SELECT 1 FROM stages WHERE run=? AND stage='review'", (current["id"],)):
                triggered[0] = True
                return True
            return False
        with patch.object(self.runtime, "is_cancelled", side_effect=cancel_after_review):
            self.runtime.process(run)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "interrupted")
        self.runtime.retry(task)
        self.runtime.process(self.store.claim(self.project, self.runtime.config(self.project)))
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("review"), 1)
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("implementation"), 1)

    def evaluation_sandbox(self):
        """Deterministic check launcher for hosts without a sandbox backend.

        Checks pass exactly when the tree carries the fixed implementation, so
        baseline rows fail and candidate rows pass without weakening any gate;
        the evaluator, its stages and the recovery cache stay real.
        """
        def fake_check(sandbox, check, workspace, *args, **kwargs):
            fixed = "return a + b" in (Path(workspace) / "calculator.py").read_text(encoding="utf-8")
            return {"name": check["name"], "argv": check["argv"], "exit_code": 0 if fixed else 1,
                    "stdout": "Ran 1 test\nOK" if fixed else "Ran 1 test\nFAILED (failures=1)\n",
                    "stderr": "", "seconds": 0.0, "error": None}
        return (patch("adaptive_rsi.evaluator.Sandbox.backend", return_value="stub"),
                patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=fake_check),
                patch("adaptive_rsi.evaluator.run_process", return_value={
                    "exit_code": 0, "error": None, "stdout": "sha256:" + "a" * 64, "stderr": ""}),
                patch("adaptive_rsi.readiness.inspect",
                      return_value={"ready": True, "items": [], "checks": CHECKS}))

    def evaluation_reuse_fixture(self, interrupted_role):
        """One provider outage at ``interrupted_role`` on the first attempt only."""
        class Outage(FakeAgent):
            failed = False
            def invoke(self, role, *args, **kwargs):
                if role == interrupted_role and not self.failed:
                    self.failed = True
                    self.roles.append((role, {}))
                    raise RuntimeError("Provider connection timeout")
                return super().invoke(role, *args, **kwargs)
        self.runtime.agent = Outage()
        return self.evaluation_sandbox()

    def interrupt(self, interrupted_role):
        """Run one attempt that stops at the injected provider outage."""
        self.runtime.configure({"sources": {"inspection": False, "issues": False}}, self.project)
        task, run = self.claim()
        with ExitStack() as stack:
            for scenario in self.evaluation_reuse_fixture(interrupted_role):
                stack.enter_context(scenario)
            self.runtime.process(run)
        return task, run

    def resume(self, task):
        """Retry the interrupted task and process the resumed run."""
        self.runtime.retry(task)
        with ExitStack() as stack:
            for scenario in self.evaluation_sandbox():
                stack.enter_context(scenario)
            run = self.store.claim(self.project, self.runtime.config(self.project))
            self.runtime.process(run)
        return run

    def run_recovery_pair(self, interrupted_role):
        """Run once to the outage, retry, and return both runs."""
        task, run = self.interrupt(interrupted_role)
        return task, run, self.resume(task)

    def test_resume_with_saved_evaluation_skips_evaluation_rerun(self):
        identity = {"build": "test-build", "backend": "docker", "image_id": "sha256:" + "a" * 64}
        with patch.object(self.runtime.evaluator, "_execution_environment",
                          return_value=(self.runtime.config(self.project), identity)):
            with patch.object(self.runtime.evaluator, "evaluate",
                              wraps=self.runtime.evaluator.evaluate) as evaluate:
                task, run, second = self.run_recovery_pair("review")
                self.assertEqual(evaluate.call_count, 1)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (second["id"],))["result"])
        self.assertEqual(result["evaluation"]["decision"], "pass")
        self.assertEqual(result["review"]["decision"], "pass")
        events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
        reused = [json.loads(row["data"])["stage"] for row in events if row["kind"] == "stage_reused"]
        self.assertIn("evaluation", reused)
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("implementation"), 1)
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("review"), 2)
        saved = json.loads(self.store.one("SELECT data FROM stages WHERE run=? AND stage='evaluation'",
                                          (second["id"],))["data"])
        self.assertEqual(saved["decision"], "pass")
        self.assertEqual(saved["source"], result["evaluation"]["source"])
        self.assertEqual(saved["source"]["patch_hash"], result["patch_hash"])
        self.assertEqual(saved.get("execution_environment"), identity)

    def test_resume_with_changed_execution_identity_reruns_evaluation(self):
        identity1 = {"build": "test-build", "backend": "docker", "image_id": "sha256:" + "a" * 64}
        identity2 = {"build": "test-build", "backend": "docker", "image_id": "sha256:" + "b" * 64}
        with patch.object(self.runtime.evaluator, "_execution_environment",
                          return_value=(self.runtime.config(self.project), identity1)):
            task, run = self.interrupt("review")
        saved = json.loads(self.store.one("SELECT data FROM stages WHERE run=? AND stage='evaluation'",
                                          (run["id"],))["data"])
        self.assertEqual(saved.get("execution_environment"), identity1)
        with patch.object(self.runtime.evaluator, "_execution_environment",
                          return_value=(self.runtime.config(self.project), identity2)):
            with patch.object(self.runtime.evaluator, "evaluate",
                              wraps=self.runtime.evaluator.evaluate) as evaluate:
                second = self.resume(task)
                self.assertEqual(evaluate.call_count, 1)
        events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
        reused = [json.loads(row["data"])["stage"] for row in events if row["kind"] == "stage_reused"]
        self.assertNotIn("evaluation", reused)

    def test_resume_without_execution_identity_reruns_evaluation(self):
        task, run = self.interrupt("review")
        saved = json.loads(self.store.one("SELECT data FROM stages WHERE run=? AND stage='evaluation'",
                                          (run["id"],))["data"])
        self.assertIsNone(saved.get("execution_environment"))
        identity = {"build": "test-build", "backend": "docker", "image_id": "sha256:" + "a" * 64}
        with patch.object(self.runtime.evaluator, "_execution_environment",
                          return_value=(self.runtime.config(self.project), identity)):
            with patch.object(self.runtime.evaluator, "evaluate",
                              wraps=self.runtime.evaluator.evaluate) as evaluate:
                second = self.resume(task)
                self.assertEqual(evaluate.call_count, 1)
        events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
        reused = [json.loads(row["data"])["stage"] for row in events if row["kind"] == "stage_reused"]
        self.assertNotIn("evaluation", reused)

    def test_resume_without_saved_evaluation_reruns_evaluation(self):
        with patch.object(self.runtime.evaluator, "evaluate",
                          wraps=self.runtime.evaluator.evaluate) as evaluate:
            task, run, second = self.run_recovery_pair("implementation")
            self.assertEqual(evaluate.call_count, 1)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (second["id"],))["result"])
        self.assertEqual(result["evaluation"]["decision"], "pass")
        events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
        reused = [json.loads(row["data"])["stage"] for row in events if row["kind"] == "stage_reused"]
        self.assertNotIn("evaluation", reused)
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("implementation"), 2)

    def test_resume_with_saved_evaluation_reruns_after_checks_reconfiguration(self):
        task, run = self.interrupt("review")
        self.runtime.configure({"checks": CHECKS + [{"name": "extra probe", "cwd": ".",
                                                     "argv": ["python3", "-c", "assert True"]}]}, self.project)
        with patch.object(self.runtime.evaluator, "evaluate",
                          wraps=self.runtime.evaluator.evaluate) as evaluate:
            second = self.resume(task)
            self.assertEqual(evaluate.call_count, 1)
        events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
        reused = [json.loads(row["data"])["stage"] for row in events if row["kind"] == "stage_reused"]
        self.assertNotIn("evaluation", reused)
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("implementation"), 2)

    def test_resume_with_incomplete_saved_evaluation_reruns_evaluation(self):
        task, run = self.interrupt("review")
        saved = json.loads(self.store.one("SELECT data FROM stages WHERE run=? AND stage='evaluation'",
                                          (run["id"],))["data"])
        saved["checks"] = {}
        self.store.execute("UPDATE stages SET data=? WHERE run=? AND stage='evaluation'",
                           (encode(saved), run["id"]))
        with patch.object(self.runtime.evaluator, "evaluate",
                          wraps=self.runtime.evaluator.evaluate) as evaluate:
            second = self.resume(task)
            self.assertEqual(evaluate.call_count, 1)
        events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
        stages = [(row["kind"], json.loads(row["data"])["stage"]) for row in events
                  if row["kind"] in {"stage_reused", "stage_invalidated"}]
        self.assertNotIn(("stage_reused", "evaluation"), stages)
        self.assertIn(("stage_invalidated", "evaluation"), stages)
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (second["id"],))["result"])
        self.assertEqual(result["evaluation"]["decision"], "pass")

    def interrupt_at_evaluation(self):
        """One attempt that dies inside the evaluation window before any verdict."""
        self.runtime.configure({"sources": {"inspection": False, "issues": False}}, self.project)
        task, run = self.claim()
        with ExitStack() as stack:
            for scenario in self.evaluation_sandbox():
                stack.enter_context(scenario)
            stack.enter_context(patch.object(self.runtime.evaluator, "evaluate",
                                             side_effect=RuntimeError("Sandbox backend disappeared")))
            self.runtime.process(run)
        return task, run

    def saved_implementation(self, run):
        row = self.store.one("SELECT data FROM stages WHERE run=? AND stage='implementation'", (run["id"],))
        return json.loads(row["data"]) if row else None

    def run_directory(self, run):
        return Path(self.store.root) / "runs" / run["id"]

    def test_resume_after_evaluation_failure_replays_saved_implementation(self):
        """评估窗口内失败后重试重放已封存补丁，不再重复支付实现调用。"""
        task, run = self.interrupt_at_evaluation()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "blocked")
        saved = self.saved_implementation(run)
        self.assertTrue(saved["patch"])
        self.assertEqual(saved["summary"], "Corrected addition")
        self.assertEqual(self.store.query("SELECT * FROM stages WHERE run=? AND stage='validated_candidate'",
                                          (run["id"],)), [])
        with patch.object(self.runtime.evaluator, "evaluate",
                          wraps=self.runtime.evaluator.evaluate) as evaluate:
            second = self.resume(task)
            # 重放只跳过付费实现；评估必须对重放的补丁真实重跑。
            self.assertEqual(evaluate.call_count, 1)
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("implementation"), 1)
        self.assertEqual((self.run_directory(second) / "resume.patch").read_text(encoding="utf-8"),
                         (self.run_directory(run) / "candidate.patch").read_text(encoding="utf-8"))
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (second["id"],))["result"])
        self.assertEqual(result["evaluation"]["decision"], "pass")
        self.assertEqual(result["review"]["decision"], "pass")

    def test_tampered_implementation_checkpoint_refuses_retry(self):
        """补丁与 hash 不一致时拒绝重放，不静默使用被改动的记录。"""
        task, run = self.interrupt_at_evaluation()
        tampered = self.saved_implementation(run)
        tampered["patch"] = tampered["patch"].replace("return a + b", "return a - b")
        self.store.execute("UPDATE stages SET data=? WHERE run=? AND stage='implementation'",
                           (encode(tampered), run["id"]))
        second = self.resume(task)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (second["id"],))
        self.assertEqual(row["state"], "blocked")
        self.assertIn("Saved implementation evidence changed", json.loads(row["result"])["reason"])
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("implementation"), 1)
        self.assertFalse((self.run_directory(second) / "resume.patch").exists())
        from adaptive_rsi.recovery import task_recovery
        events = task_recovery(self.store, {"id": task, "project": self.project})["events"]
        implementation = [event for event in events if event["stage"] == "implementation"]
        self.assertEqual(implementation, [{"stage": "implementation", "kind": "stage_invalidated",
                                           "reason": "patch_hash_changed", "from_run": run["id"]}])

    def test_legacy_implementation_checkpoint_without_patch_is_reimplemented(self):
        """只有 hash 的旧记录不可重放：作废这一项后重新实现，而不是让重试崩掉。"""
        task, run = self.interrupt_at_evaluation()
        legacy = {"files": self.saved_implementation(run)["files"], "patch_hash": "legacy-hash"}
        self.store.execute("UPDATE stages SET data=? WHERE run=? AND stage='implementation'",
                           (encode(legacy), run["id"]))
        second = self.resume(task)
        events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
        invalidated = [json.loads(row["data"]) for row in events if row["kind"] == "stage_invalidated"]
        self.assertEqual([row["stage"] for row in invalidated if row["reason"] == "reused_record_invalid"],
                         ["implementation"])
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("implementation"), 2)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")
        self.assertTrue(self.saved_implementation(second)["patch"])

    def test_evaluation_reuse_requires_matching_tree_checks_and_controls(self):
        config = self.runtime.config(self.project)
        source = _evaluation_source(config, "a" * 40, CHECKS, "candidate patch", "digest", None,
                                    True, "behavior")
        identity = {"build": "test-build", "backend": "docker", "image_id": "sha256:" + "a" * 64}
        record = {"decision": "pass", "reason": "Regression and full candidate checks passed",
                  "harness_hash": "harness", "checks": {"candidate": [{"name": "regression",
                                                                       "passed": True}]},
                  "execution_environment": identity, "source": source}
        self.assertEqual(_reusable_evaluation(source, lambda: identity)(record), record)
        # 非docker后端没有可跨主机比对的执行身份：键存在且当前身份同为None即可复用。
        non_docker = {**record, "execution_environment": None}
        self.assertEqual(_reusable_evaluation(source, lambda: None)(non_docker), non_docker)
        for changed in ({**record, "decision": "insufficient_evidence"},
                        {**record, "checks": {}},
                        {key: value for key, value in record.items() if key != "harness_hash"},
                        {key: value for key, value in record.items() if key != "execution_environment"},
                        {**record, "source": {**source, "base": "b" * 40}},
                        {**record, "source": {**source, "patch_hash": "other"}},
                        {**record, "source": {**source, "checks": []}},
                        {**record, "source": {**source, "environment": "other"}},
                        {**record, "source": {**source, "acceptance_hash": "other"}},
                        {**record, "source": {**source, "validation": {"controls": [{"id": "extra"}]}}}):
            with self.assertRaises(RuntimeError):
                _reusable_evaluation(source)(changed)
        # 执行身份绑定是双向的：当前身份缺失、镜像变化，或记录缺身份而当前身份存在，都拒绝复用。
        with self.assertRaises(RuntimeError):
            _reusable_evaluation(source, lambda: None)(record)
        with self.assertRaises(RuntimeError):
            _reusable_evaluation(source, lambda: {**identity, "image_id": "sha256:" + "b" * 64})(record)
        with self.assertRaises(RuntimeError):
            _reusable_evaluation(source, lambda: identity)(non_docker)

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_changed_baseline_invalidates_recovery_cache(self):
        class Outage(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                if role == "implementation":
                    self.roles.append((role, {}))
                    raise RuntimeError("Provider timeout")
                return super().invoke(role, *args, **kwargs)
        self.runtime.agent = Outage()
        task, run = self.claim()
        self.runtime.process(run)
        (self.repo / "context.txt").write_text("new baseline\n")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "new baseline")
        self.runtime.retry(task)
        self.runtime.process(self.store.claim(self.project, self.runtime.config(self.project)))
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("planning"), 2)

    def test_project_scoped_pagination_keeps_old_project_and_latest_run_visible(self):
        other = self.runtime.add_project(fixture(self.root / "other"))
        task = self.store.add_task(self.project, "goal", "old", "old project")
        self.store.execute("INSERT INTO runs(id,task,project,state,config,started,ended) VALUES ('old-run',?,?,'failed','{}',1,2)", (task, self.project))
        for i in range(310):
            self.store.add_task(other, "goal", str(i), "Other project " + str(i))
        rows = records(self.store, self.project, limit=1)
        self.assertEqual([t["id"] for t in rows["tasks"]], [task])
        self.assertEqual(rows["runs"][0]["id"], "old-run")
        page = records(self.store, other, limit=20, offset=20)
        self.assertEqual(page["pagination"]["total"], 310)
        self.assertEqual(len(page["tasks"]), 20)
        self.assertTrue(all(t["project"] == other for t in page["tasks"]))

    def test_durable_issue_pages_reopen_and_preserve_active_revision(self):
        config = merge(self.runtime.config(self.project), {"github": {"repository": "owner/repo", "max_issues": 1}})
        issue = {"number": 1, "title": "Addition", "body": None, "labels": [], "state": "open",
                 "updated_at": "2099-01-01T00:00:00Z", "html_url": "https://github.com/owner/repo/issues/1"}
        requests = []
        def gh(args, **kwargs):
            if args[1] != "api":
                return "[]"
            page = next(int(a.split("=", 1)[1]) for a in args if a.startswith("page="))
            requests.append(page)
            return encode([issue] if page == 1 else [])
        with patch("adaptive_rsi.runtime.checked", side_effect=gh):
            self.runtime.sync_issues(self.runtime.project(self.project), config)
            self.runtime.sync_issues(self.runtime.project(self.project), config)
            self.assertEqual(requests, [1, 1])
            row = self.store.one("SELECT * FROM tasks WHERE source='issue'")
            self.store.execute("UPDATE tasks SET state='obsolete' WHERE id=?", (row["id"],))
            issue["updated_at"] = "2099-01-02T00:00:00Z"
            self.runtime.sync_issues(self.runtime.project(self.project), config)
            self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (row["id"],))["state"], "queued")
            self.store.execute("UPDATE tasks SET state='executing' WHERE id=?", (row["id"],))
            self.runtime.sync_issues(self.runtime.project(self.project), config)
            issue["updated_at"] = "2099-01-03T00:00:00Z"
            self.runtime.sync_issues(self.runtime.project(self.project), config)
            after = self.store.one("SELECT * FROM tasks WHERE id=?", (row["id"],))
            self.assertEqual(json.loads(after["evidence"])[0]["updated"], "2099-01-02T00:00:00Z")
            self.assertTrue(self.store.query("SELECT * FROM events WHERE kind='issue_revision'"))

    def test_budget_wait_is_in_attention_filter_and_not_history(self):
        task, run = self.claim()
        self.store.transition(run["id"], "waiting_budget", {}, True)
        self.assertEqual([t["id"] for t in records(self.store, self.project, group="attention")["tasks"]], [task])
        self.assertEqual(records(self.store, self.project, group="history")["tasks"], [])

    def test_invalid_issue_page_does_not_advance_cursor(self):
        config = merge(self.runtime.config(self.project), {"github": {"repository": "owner/repo"}})
        with patch("adaptive_rsi.runtime.checked", return_value='{"error":"bad"}'):
            with self.assertRaisesRegex(RuntimeError, "Unexpected"):
                self.runtime.sync_issues(self.runtime.project(self.project), config)
        self.assertIsNone(self.store.setting("issue-sync:" + self.project))

    def test_issue_revision_held_by_active_run_survives_sync_watermark(self):
        config = merge(self.runtime.config(self.project), {"github": {"repository": "owner/repo"}})
        task = self.store.add_task(self.project, "issue", "issue:1", "Old issue", "old",
                                  [{"number": 1, "updated": "2020-01-01T00:00:00Z", "url": "https://github.com/owner/repo/issues/1"}])
        self.store.execute("UPDATE tasks SET state='executing' WHERE id=?", (task,))
        self.store.put_setting("issue-sync:" + self.project,
                               {"repository": "owner/repo", "policy": fingerprint({"labels": [], "exclude": config["github"]["exclude_labels"]}),
                                "since": "2025-01-01T00:00:00Z", "page": 1})
        issue = {"number": 1, "title": "Revised issue", "body": "new", "labels": [], "state": "open",
                 "updated_at": "2024-01-01T00:00:00Z", "html_url": "https://github.com/owner/repo/issues/1"}
        def gh(args, **kwargs):
            return encode([issue]) if args[1] == "api" else "[]"
        with patch("adaptive_rsi.runtime.checked", side_effect=gh):
            self.runtime.sync_issues(self.runtime.project(self.project), config)
            self.assertEqual(self.store.one("SELECT body FROM tasks WHERE id=?", (task,))["body"], "old")
            self.store.execute("UPDATE tasks SET state='blocked' WHERE id=?", (task,))
            self.runtime.sync_issues(self.runtime.project(self.project), config)
        row = self.store.one("SELECT * FROM tasks WHERE id=?", (task,))
        self.assertEqual((row["state"], row["body"]), ("queued", "new"))

    def test_legacy_budget_wait_resumes_without_quota(self):
        task, run = self.claim()
        self.store.transition(run["id"], "waiting_budget", {"failure": {"code": "budget"}}, True)
        low = merge(self.runtime.config(self.project), {"limits": {"daily_calls": 3}})
        self.runtime.resume_budget(self.project, low)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "queued")
        self.runtime.resume_budget(self.project, self.runtime.config(self.project))
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "queued")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_value_assessment_yields_and_reuses_plan_without_spending_retry(self):
        first, run = self.claim("Fix addition first")
        second = self.runtime.goal(self.project, "Correct arithmetic boundary")
        self.runtime.process(run)
        row = self.store.one("SELECT * FROM tasks WHERE id=?", (first,))
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 0)
        next_run = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(next_run["task"], second)
        self.runtime.process(next_run)
        final = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(final["task"], first)
        self.runtime.process(final)
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("planning"), 2)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (first,))["state"], "awaiting_approval")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_high_risk_requires_additional_review_and_preserves_blocking_result(self):
        class HighRisk(FakeAgent):
            reviews = 0
            def invoke(self, role, *args, **kwargs):
                result = super().invoke(role, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                    result["scope"] = ["calculator.py", "auth.py", "tests"]
                if role == "implementation":
                    (args[1] / "auth.py").write_text("PERMISSION_BOUNDARY = 'owner'\n")
                if role == "review":
                    self.reviews += 1
                    if self.reviews == 2:
                        result["assessments"][1]["decision"] = "insufficient_evidence"
                return result
        self.runtime.agent = HighRisk()
        task, blocked_run = self.claim()
        self.runtime.process(blocked_run)
        blocked = self.store.one("SELECT state,result FROM runs WHERE id=?", (blocked_run["id"],))
        self.assertEqual(blocked["state"], "blocked")
        self.assertEqual(json.loads(blocked["result"])["candidate_static_review"]["paths"], ["auth.py"])
        self.assertEqual(self.runtime.agent.reviews, 0)
        self.runtime.retry(task, "Reviewed the fixture patch", candidate_review=blocked_run["id"])
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(run)
        self.assertEqual(self.runtime.agent.reviews, 2)
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertEqual(result["risk_review"]["decision"], "insufficient_evidence")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "insufficient_evidence")
        self.assertFalse(self.store.query("SELECT * FROM stages WHERE run=? AND stage='validated_candidate'", (run["id"],)))

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_passing_high_risk_rereview_keeps_first_round_evidence_gap(self):
        from adaptive_rsi.review import risk_review_evidence_requests

        class HighRisk(FakeAgent):
            reviews = 0

            def invoke(self, role, *args, **kwargs):
                result = super().invoke(role, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                if role == "review":
                    self.reviews += 1
                    if self.reviews == 1:
                        result["assessments"][1]["decision"] = "insufficient_evidence"
                    else:
                        result["findings"].append({"area": "security", "severity": "low", "path": "calculator.py",
                            "line": 1, "title": "Boundary coverage", "reason": "An error path lacks a check",
                            "suggestion": "Add a regression check asserting denial leaves state unchanged"})
                return result

        self.runtime.agent = HighRisk()
        task, run = self.claim()
        self.runtime.process(run)
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertEqual(self.runtime.agent.reviews, 2)
        self.assertEqual(result["review"]["decision"], "insufficient_evidence")
        self.assertEqual(result["risk_review"]["decision"], "pass")
        self.assertEqual(risk_review_evidence_requests(result["risk_review"])[0]["suggestion"],
                         "Add a regression check asserting denial leaves state unchanged")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "insufficient_evidence")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_ordinary_high_risk_does_not_force_a_second_review(self):
        class HighRisk(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                result = super().invoke(role, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                return result
        self.runtime.agent = HighRisk()
        task, run = self.claim()
        self.runtime.process(run)
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("review"), 1)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")

    def test_code_map_reuses_content_index_and_invalidates_dirty_changes(self):
        before = _code_index.cache_info()
        mapping_before = _code_map_cached.cache_info()
        self.assertEqual(code_map(self.repo, "calculator", limit=1)["files"][0]["path"], "calculator.py")
        self.assertEqual(code_map(self.repo, "calculator", limit=1)["files"][0]["path"], "calculator.py")
        cached = _code_index.cache_info()
        mapping_cached = _code_map_cached.cache_info()
        self.assertEqual(cached.misses, before.misses + 1)
        self.assertEqual(mapping_cached.misses, mapping_before.misses + 1)
        self.assertGreater(mapping_cached.hits, mapping_before.hits)
        (self.repo / "calculator.py").write_text("def add(a, b):\n    return a + b\n")
        self.assertEqual(code_map(self.repo, "calculator", limit=1)["files"][0]["path"], "calculator.py")
        self.assertEqual(_code_index.cache_info().misses, cached.misses + 1)
        self.assertEqual(_code_map_cached.cache_info().misses, mapping_cached.misses + 1)

    def test_code_map_ranks_a_late_declaration_above_callers(self):
        symbol = "locate_sealed_snapshot"
        large = self.repo / "storage.py"
        prefix = "def placeholder(): pass\n" * 10000
        declaration = f"def {symbol}(workspace):"
        large.write_text(prefix + declaration + "\n    return workspace\n")
        for i in range(13):
            (self.repo / f"caller_{i}.py").write_text(f"storage.{symbol}(workspace)\n")
        result = code_map(self.repo, symbol, limit=12)
        self.assertEqual(result["files"][0]["path"], "storage.py")
        self.assertEqual(result["files"][0]["anchors"][0], {"line": 10001, "declaration": declaration})
        explicit = code_map(self.repo, "unrelated", limit=1,
                            evidence=(("caller_1.py", f"storage.{symbol}(workspace)"),))
        self.assertIn("evidence", explicit["files"][0]["reasons"])
        self.assertEqual({k: explicit["files"][0][k] for k in ("path", "anchors")},
                         {"path": "caller_1.py", "anchors": [
            {"line": 1, "declaration": f"storage.{symbol}(workspace)"}]})
        large.write_text(prefix + "def updated_snapshot(): pass\n")
        self.assertNotEqual(code_map(self.repo, symbol, limit=1)["files"][0]["path"], "storage.py")

    def test_evaluation_baseline_cache_is_project_and_config_scoped(self):
        base = git(self.repo, "rev-parse", "HEAD")
        candidate = snapshot(self.repo, self.root / "candidate")
        (candidate / "calculator.py").write_text("def add(a, b):\n    return a + b\n")
        image_id = "sha256:" + "a" * 64
        calls = []
        lock = threading.Lock()
        def check(_sandbox, check, workspace, *args, **kwargs):
            with lock:
                calls.append((Path(workspace).name, check["name"], _sandbox.config["sandbox"]["image"]))
            return {"argv": check["argv"], "name": check["name"], "exit_code": 0,
                    "stdout": "Ran 1 test\n", "stderr": "", "seconds": 0.0, "error": None}
        evaluator = Evaluator(self.store)
        config = self.runtime.config(self.project)
        with patch("adaptive_rsi.evaluator.Sandbox.backend", return_value="docker"), \
                patch("adaptive_rsi.evaluator.run_process", return_value={
                    "exit_code": 0, "error": None, "stdout": image_id, "stderr": ""}), \
                patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
            for directory in ["one", "two"]:
                result = evaluator.evaluate(self.repo, candidate, CHECKS, self.root / directory, config,
                                            cache_scope="project-a", cache_base=base, environment_digest="deps-v1")
            self.assertTrue(result["candidate_full_reused"])
            self.assertEqual(sum(label == "baseline" for label, _, _ in calls), 1)
            changed_checks = [{"name": "different", "argv": ["python3", "-c", "print('ok')"]}]
            result = evaluator.evaluate(self.repo, candidate, changed_checks, self.root / "three", config,
                                        cache_scope="project-a", cache_base=base, environment_digest="deps-v1")
            self.assertFalse(result["candidate_full_reused"])
            self.assertEqual(sum(label == "baseline" for label, _, _ in calls), 2)
            evaluator.evaluate(self.repo, candidate, CHECKS, self.root / "four", config,
                               cache_scope="project-b", cache_base=base, environment_digest="deps-v1")
            self.assertEqual(sum(label == "baseline" for label, _, _ in calls), 3)
            evaluator.evaluate(self.repo, candidate, CHECKS, self.root / "five", config,
                               cache_scope="project-a", cache_base=base, environment_digest="deps-v2")
            self.assertEqual(sum(label == "baseline" for label, _, _ in calls), 4)
            self.assertEqual(sum(label == "candidate" for label, _, _ in calls), 5)
            full_runs = sum(label == "candidate_full" for label, _, _ in calls)
            self.assertGreater(full_runs, 0)
            self.assertLess(full_runs, sum(label == "candidate" for label, _, _ in calls))
            self.assertTrue(all(image == image_id for _, _, image in calls))

    def test_evaluation_baseline_cache_keeps_artifact_identity_only(self):
        evaluator = Evaluator(self.store)
        content = "J" * (2 * 1024 * 1024)
        rows = [{"name": "unit", "argv": ["python3", "-m", "unittest"], "cwd": ".", "passed": True,
                 "exit_code": 0, "stdout": "Ran 1 test\n", "stderr": "", "test_summary": {"tests": 1},
                 "artifacts": {
                     "junit.xml": {"state": "collected", "bytes": len(content),
                                   "sha256": "a" * 64, "content": content},
                     "coverage.xml": {"state": "rejected", "reason": "symlink"}}}]
        self.assertGreater(len(encode(rows)), 2 * 1024 * 1024)
        evaluator._cache_put("project-a", "key", rows)
        raw = self.store.one("SELECT length(value) AS size FROM settings WHERE key=?",
                             ("evaluation-baseline-entry:project-a:key",))["size"]
        self.assertLess(raw, 64 * 1024)
        cached = evaluator._cache_get("project-a", "key")[0]
        self.assertEqual({key: cached[key] for key in ("name", "argv", "cwd", "passed", "exit_code",
                                                       "test_summary", "cached")},
                         {"name": "unit", "argv": ["python3", "-m", "unittest"], "cwd": ".", "passed": True,
                          "exit_code": 0, "test_summary": {"tests": 1}, "cached": True})
        self.assertNotIn("stdout", cached)
        self.assertEqual(cached["artifacts"]["junit.xml"],
                         {"state": "collected", "bytes": len(content), "sha256": "a" * 64})
        self.assertEqual(cached["artifacts"]["coverage.xml"], {"state": "rejected", "reason": "symlink"})

    def test_early_refusal_evaluations_persist_their_report(self):
        # 行内摘要只保留 decision 与 report.json 链接；提前返回也必须落盘，
        # 否则 no-checks 与无法证明变更来源时的 reason/provenance 会永久丢失。
        evaluator = Evaluator(self.store)
        config = self.runtime.config(self.project)
        empty = self.root / "no-checks"
        result = evaluator.evaluate(self.repo, self.repo, [], empty, config)
        self.assertEqual(result["decision"], "insufficient_evidence")
        report = json.loads((empty / "report.json").read_text(encoding="utf-8"))
        self.assertEqual((report["decision"], report["reason"], report["checks"]),
                         ("insufficient_evidence", result["reason"], {}))

        test_first = self.root / "test-first"
        evaluator.evaluate(self.repo, self.repo, CHECKS, test_first, config, test_first=True,
                           changed_files=["calculator.py", "pyproject.toml", "tests/test_behavior.py"])
        report = json.loads((test_first / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["decision"], "insufficient_evidence")
        self.assertIn("test harness", report["reason"])

        provenance = self.root / "unavailable-provenance"
        result = evaluator.evaluate(self.repo, self.repo, CHECKS, provenance, config, changed_files=False)
        report = json.loads((provenance / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(report["changed_files_available"])
        self.assertEqual(report["reason"], result["reason"])

    def test_test_first_evaluation_blocks_changed_harness_before_running_checks(self):
        evaluator = Evaluator(self.store)
        with patch.object(evaluator, "_execution_environment", return_value=(self.runtime.config(self.project), None)), \
                patch("adaptive_rsi.evaluator.Sandbox.check") as check:
            result = evaluator.evaluate(
                self.repo, self.repo, CHECKS, self.root / "test-first", self.runtime.config(self.project),
                test_first=True, changed_files=["calculator.py", "pyproject.toml", "tests/test_behavior.py"])
        self.assertEqual(result["decision"], "insufficient_evidence")
        self.assertIn("test harness", result["reason"])
        check.assert_not_called()

    def test_performance_acceptance_remeasures_baseline_on_repeated_runs(self):
        acceptance = {"spec": {"files": [], "checks": []}, "checks": CHECKS, "criteria": [], "hash": "benchmark",
                      "change_kind": "performance", "contract": {"threshold": {
                          "metric": "latency", "unit": "ms", "target": 5, "tolerance": 1,
                          "direction": "lower"}}}
        evaluator = Evaluator(self.store)
        config = self.runtime.config(self.project)
        identity = {"backend": "docker", "image_id": "sha256:" + "a" * 64}
        labels = []
        stage_run_checks = []
        def stage(label, *args, **kwargs):
            labels.append(label)
            if label == "candidate":
                stage_run_checks.append(kwargs.get("run_checks"))
            value = 10 if label == "acceptance_baseline" else 4
            return {"rows": [{"passed": True, "exit_code": 0, "error": None, "stderr": "",
                              "stdout": json.dumps({"metric": "latency", "unit": "ms", "value": value})}]}
        with patch.object(evaluator, "_execution_environment", return_value=(config, identity)), \
                patch.object(evaluator, "_acceptance_stage", side_effect=stage), \
                patch.object(evaluator, "_standard_stage", side_effect=stage):
            for name in ["first", "second"]:
                directory = self.root / name
                early = evaluator.evaluate_acceptance_baseline(
                    self.repo, acceptance, directory, config, cache_scope=self.project, cache_base="base")
                result = evaluator.evaluate(self.repo, self.repo, CHECKS, directory, config,
                    acceptance=acceptance, acceptance_baseline=early,
                    cache_scope=self.project, cache_base="base")
                self.assertEqual(result["decision"], "pass")
                self.assertEqual(result["improvement"]["before"], 10)
                self.assertEqual(result["improvement"]["after"], 4)
        self.assertEqual(labels.count("acceptance_baseline"), 2)
        # Default config keeps affected-check scheduling off, so the candidate
        # stage must never receive a scheduled check subset.
        self.assertEqual(stage_run_checks, [None, None])

    def test_performance_pipeline_runs_each_sealed_repetition(self):
        from adaptive_rsi.delivery_replay_checks import _acceptance

        class BenchmarkAgent(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                if role == "acceptance":
                    self.prompt = prompt
                    return {"files": [{"path": ".rsi-acceptance/benchmark.py", "content": (
                        "import json, secrets\n"
                        "from calculator import add\n"
                        "print(secrets.token_hex(16))\n"
                        "for load in ('idle', 'busy'):\n"
                        "    print(json.dumps(dict(metric='latency', unit='ms', load=load, "
                        "value=4 if add(2, 3) == 5 else 10, repetition=99)))\n"
                        "    print(json.dumps(dict(metric='memory', unit='MiB', load=load, value=1)))\n"
                    )}], "checks": [{"name": "benchmark", "criteria": [0], "argv": [
                        "python3", "-c", "exec(open('.rsi-acceptance/benchmark.py').read())"]}]}
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result.update(change_kind="performance", repetitions=3, load_conditions=["idle", "busy"],
                                  performance_threshold={"metric": "latency", "unit": "ms", "target": 5,
                                                         "tolerance": 0, "direction": "lower"},
                                  guardrails=[{"metric": "memory", "unit": "MiB", "target": 2,
                                               "tolerance": 0, "direction": "lower"}])
                return result

        agent = BenchmarkAgent()
        self.runtime.agent = agent
        _, run = self.claim("Reduce addition latency")
        self.runtime.process(run)
        saved = self.store.one("SELECT state,result,path FROM runs WHERE id=?", (run["id"],))
        outcome = json.loads(saved["result"])
        self.assertEqual("awaiting_approval", saved["state"], outcome)
        self.assertIn("the host reruns all sealed checks", agent.prompt)
        directory = Path(saved["path"])
        report = json.loads((directory / "evaluation/report.json").read_text())
        receipt = json.loads(self.store.one("SELECT data FROM stages WHERE run=? AND stage='evaluation'",
                                           (run["id"],))["data"])
        self.assertEqual(receipt["contract"], _acceptance(directory, receipt, receipt["source"])["contract"])
        tokens = set()
        for label in ("acceptance_baseline", "acceptance_candidate"):
            rows = report["checks"][label]
            fields = ("performance_repetition", "argv", "stdout", "exit_code")
            self.assertEqual([{key: row[key] for key in fields} for row in receipt["checks"][label]],
                             [{key: row[key] for key in fields} for row in rows])
            self.assertEqual([1, 2, 3], [row["performance_repetition"] for row in rows])
            for row in rows:
                token, *samples = row["stdout"].splitlines()
                tokens.add(token)
                self.assertEqual(4, len(samples))
        self.assertEqual(6, len(tokens))
        gate = report["improvement"]
        self.assertEqual("pass", gate["decision"])
        self.assertEqual([3, 3, 3, 3], [row["samples"] for row in gate["uncertainty"] + gate["guardrails"]])

    def test_baseline_cache_invalidates_when_same_tag_image_id_changes(self):
        base = git(self.repo, "rev-parse", "HEAD")
        candidate = snapshot(self.repo, self.root / "candidate")
        first = "sha256:" + "a" * 64
        second = "sha256:" + "b" * 64
        calls = []
        def check(_sandbox, check, workspace, *args, **kwargs):
            calls.append((Path(workspace).name, _sandbox.config["sandbox"]["image"]))
            return {"argv": check["argv"], "name": check["name"], "exit_code": 0,
                    "stdout": "Ran 1 test\n", "stderr": "", "seconds": 0.0, "error": None}
        images = iter([first, first, second])
        def inspect(*args, **kwargs):
            return {"exit_code": 0, "error": None, "stdout": next(images), "stderr": ""}
        evaluator = Evaluator(self.store)
        config = self.runtime.config(self.project)
        with patch("adaptive_rsi.evaluator.Sandbox.backend", return_value="docker"), \
                patch("adaptive_rsi.evaluator.run_process", side_effect=inspect), \
                patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
            for directory in ["one", "two", "three"]:
                evaluator.evaluate(self.repo, candidate, CHECKS, self.root / directory, config,
                                   cache_scope="project", cache_base=base, environment_digest="deps")
        baselines = [image for label, image in calls if label == "baseline"]
        self.assertEqual(baselines, [first, second])

    def test_baseline_cache_is_disabled_for_unidentified_native_toolchains(self):
        base = git(self.repo, "rev-parse", "HEAD")
        candidate = snapshot(self.repo, self.root / "candidate")
        calls = []
        def check(_sandbox, check, workspace, *args, **kwargs):
            calls.append(Path(workspace).name)
            return {"argv": check["argv"], "name": check["name"], "exit_code": 0,
                    "stdout": "Ran 1 test\n", "stderr": "", "seconds": 0.0, "error": None}
        evaluator = Evaluator(self.store)
        config = self.runtime.config(self.project)
        with patch("adaptive_rsi.evaluator.Sandbox.backend", return_value="seatbelt"), \
                patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
            for directory in ["one", "two"]:
                result = evaluator.evaluate(self.repo, candidate, CHECKS, self.root / directory, config,
                                            cache_scope="project", cache_base=base, environment_digest="deps")
        self.assertEqual(calls.count("baseline"), 2)
        self.assertIsNone(result["execution_environment"])

    def test_baseline_cache_invalidates_when_evaluator_build_changes(self):
        base = git(self.repo, "rev-parse", "HEAD")
        candidate = snapshot(self.repo, self.root / "candidate")
        image_id = "sha256:" + "a" * 64
        calls = []
        def check(_sandbox, check, workspace, *args, **kwargs):
            calls.append(Path(workspace).name)
            return {"argv": check["argv"], "name": check["name"], "exit_code": 0,
                    "stdout": "Ran 1 test\n", "stderr": "", "seconds": 0.0, "error": None}
        evaluator = Evaluator(self.store)
        config = self.runtime.config(self.project)
        with patch("adaptive_rsi.evaluator.Sandbox.backend", return_value="docker"), \
                patch("adaptive_rsi.evaluator.run_process", return_value={
                    "exit_code": 0, "error": None, "stdout": image_id, "stderr": ""}), \
                patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
            evaluator.evaluate(self.repo, candidate, CHECKS, self.root / "one", config,
                               cache_scope="project", cache_base=base, environment_digest="deps")
            with patch("adaptive_rsi.evaluator.BUILD_ID", "different-build"):
                evaluator.evaluate(self.repo, candidate, CHECKS, self.root / "two", config,
                                   cache_scope="project", cache_base=base, environment_digest="deps")
        self.assertEqual(calls.count("baseline"), 2)

    def test_early_acceptance_baseline_reruns_when_docker_image_id_changes(self):
        base = git(self.repo, "rev-parse", "HEAD")
        candidate = snapshot(self.repo, self.root / "candidate")
        first = "sha256:" + "a" * 64
        second = "sha256:" + "b" * 64
        acceptance = {
            "spec": {"files": [], "checks": []},
            "checks": [{"name": "acceptance", "cwd": ".", "argv": ["true"]}],
            "criteria": [],
            "hash": "acceptance-hash",
        }
        calls = []
        def check(_sandbox, check, workspace, *args, **kwargs):
            label = Path(workspace).name
            calls.append((label, _sandbox.config["sandbox"]["image"]))
            failed = label.startswith("acceptance_baseline")
            return {"argv": check["argv"], "name": check["name"], "exit_code": 1 if failed else 0,
                    "stdout": "Ran 1 test\n", "stderr": "AssertionError" if failed else "",
                    "seconds": 0.0, "error": None}
        images = iter([first, second])
        def inspect(*args, **kwargs):
            return {"exit_code": 0, "error": None, "stdout": next(images), "stderr": ""}
        evaluator = Evaluator(self.store)
        config = self.runtime.config(self.project)
        directory = self.root / "evaluation"
        with patch("adaptive_rsi.evaluator.Sandbox.backend", return_value="docker"), \
                patch("adaptive_rsi.evaluator.run_process", side_effect=inspect), \
                patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
            early = evaluator.evaluate_acceptance_baseline(
                self.repo, acceptance, directory, config,
                cache_scope="project", cache_base=base, environment_digest="deps")
            result = evaluator.evaluate(
                self.repo, candidate, CHECKS, directory, config, acceptance=acceptance,
                acceptance_baseline=early, cache_scope="project", cache_base=base,
                environment_digest="deps")
        baseline_runs = [(label, image) for label, image in calls if label.startswith("acceptance_baseline")]
        self.assertEqual([image for _, image in baseline_runs], [first, second])
        self.assertTrue(baseline_runs[1][0].startswith("acceptance_baseline_"))
        self.assertEqual(result["decision"], "pass")

    def test_evaluation_runs_independent_stages_concurrently(self):
        candidate = snapshot(self.repo, self.root / "candidate")
        active = 0
        maximum = 0
        lock = threading.Lock()
        def check(_sandbox, check, workspace, *args, **kwargs):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return {"argv": check["argv"], "name": check["name"], "exit_code": 0,
                    "stdout": "Ran 1 test\n", "stderr": "", "seconds": 0.05, "error": None}
        with patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
            result = Evaluator(self.store).evaluate(
                self.repo, candidate, CHECKS, self.root / "parallel",
                merge(self.runtime.config(self.project), {"limits": {"concurrency": 2}}))
        self.assertEqual(result["decision"], "pass")
        self.assertGreaterEqual(maximum, 2)

    def test_evaluation_obeys_concurrency_one(self):
        candidate = snapshot(self.repo, self.root / "candidate")
        active = 0
        maximum = 0
        lock = threading.Lock()
        def check(_sandbox, check, workspace, *args, **kwargs):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return {"argv": check["argv"], "name": check["name"], "exit_code": 0,
                    "stdout": "Ran 1 test\n", "stderr": "", "seconds": 0.03, "error": None}
        with patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
            result = Evaluator(self.store).evaluate(
                self.repo, candidate, CHECKS, self.root / "serial",
                merge(self.runtime.config(self.project), {"limits": {"concurrency": 1}}))
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(maximum, 1)

    def test_compact_baseline_cache_retains_failure_evidence_fields(self):
        evaluator = Evaluator(self.store)
        evaluator._cache_put("project", "key", [{
            "name": "acceptance", "argv": ["python3", "check.py"], "cwd": ".",
            "passed": False, "exit_code": 1, "error": None,
            "stdout": "x" * 100000, "stderr": "ModuleNotFoundError: missing dependency",
            "empty_tests": False, "seconds": 1.0}])
        cached = evaluator._cache_get("project", "key")
        self.assertNotIn("stdout", cached[0])
        self.assertEqual(cached[0]["exit_code"], 1)
        self.assertIn("ModuleNotFoundError", cached[0]["stderr"])
        self.assertEqual(improvement(
            {"acceptance_baseline": cached, "acceptance_candidate": [{"passed": True}]},
            {"change_kind": "behavior"})["decision"], "insufficient_evidence")
        evaluator._cache_put("project", "long-environment-error", [{
            "name": "acceptance", "argv": ["python3", "check.py"], "cwd": ".",
            "passed": False, "exit_code": 1, "error": None,
            "stdout": "ImportError: private module\n" + ("x" * (CACHE_STDERR_LIMIT + 1024)),
            "stderr": "", "empty_tests": False, "seconds": 1.0}])
        long_cached = evaluator._cache_get("project", "long-environment-error")
        self.assertTrue(long_cached[0]["environment_error"])
        self.assertEqual(improvement(
            {"acceptance_baseline": long_cached, "acceptance_candidate": [{"passed": True}]},
            {"change_kind": "behavior"})["decision"], "insufficient_evidence")
        evaluator._cache_put("project", "timed-out", [{
            "name": "slow", "argv": ["sleep"], "passed": False, "exit_code": 0,
            "error": "Command timed out", "stderr": "", "stdout": ""}])
        self.assertIsNone(evaluator._cache_get("project", "timed-out"))

    def test_cached_baseline_keeps_unavailable_candidate_detection_intact(self):
        base = git(self.repo, "rev-parse", "HEAD")
        candidate = snapshot(self.repo, self.root / "candidate")
        image_id = "sha256:" + "a" * 64
        unavailable = [False]
        calls = []
        def check(_sandbox, check, workspace, *args, **kwargs):
            label = Path(workspace).name
            calls.append(label)
            missing = unavailable[0] and label in ["candidate", "candidate_full"]
            return {"argv": check["argv"], "name": check["name"], "exit_code": 127 if missing else 0,
                    "stdout": "" if missing else "Ran 1 test\n",
                    "stderr": "execvp(): No such file or directory" if missing else "",
                    "seconds": 0.0, "error": None}
        evaluator = Evaluator(self.store)
        config = self.runtime.config(self.project)
        with patch("adaptive_rsi.evaluator.Sandbox.backend", return_value="docker"), \
                patch("adaptive_rsi.evaluator.run_process", return_value={
                    "exit_code": 0, "error": None, "stdout": image_id, "stderr": ""}), \
                patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
            first = evaluator.evaluate(self.repo, candidate, CHECKS, self.root / "available", config,
                                       cache_scope="project", cache_base=base, environment_digest="deps")
            self.assertEqual(first["decision"], "pass")
            unavailable[0] = True
            second = evaluator.evaluate(self.repo, candidate, CHECKS, self.root / "unavailable", config,
                                        cache_scope="project", cache_base=base, environment_digest="deps")
        self.assertEqual(second["decision"], "insufficient_evidence")
        self.assertIn("unavailable", second["reason"])
        self.assertEqual(calls.count("baseline"), 1)

    def import_cases(self):
        for split in ["validation", "holdout"]:
            for index in range(3):
                case = f"{split}-{index}"
                Evolution(self.runtime).import_case(self.project, {"family": case, "split": split,
                    "repository": str(self.repo), "base": "HEAD", "task": case + " addition", "checks": CHECKS, "source": "synthetic"})

    def test_experiment_preflight_does_not_spend_when_budget_or_cases_are_missing(self):
        task, run = self.claim()
        directory = self.root / "experiment"
        directory.mkdir()
        result = Evolution(self.runtime).propose_and_evaluate(self.runtime.project(self.project), self.repo, directory, run)
        self.assertEqual(result["status"], "insufficient_evidence")
        self.assertEqual(self.runtime.agent.roles, [])
        self.assertEqual(self.store.query("SELECT * FROM calls"), [])

    def no_change_agent(self):
        class NoChange(FakeAgent):
            """实现模型声称完成，却没有改动任何文件。"""
            def invoke(self, role, prompt, workspace, project, run, config, cancel=None, protected=()):
                if role == "implementation":
                    return {"summary": "Claimed no file needed changing"}
                return super().invoke(role, prompt, workspace, project, run, config, cancel, protected)
        return NoChange()

    def no_change_inputs(self, text):
        """真实工作区上直接调用流水线的空补丁输入；不接受模型自报成功。"""
        task_id, run = self.claim(text)
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        project = self.runtime.project(self.project)
        base = git(project["path"], "rev-parse", "HEAD")
        directory = self.store.root / "runs" / run["id"]
        directory.mkdir(parents=True, exist_ok=True)
        return task, run, project, base, directory, snapshot(project["path"], directory / "workspace", base)

    def test_experiment_without_code_changes_is_insufficient_without_evaluation(self):
        """空补丁在实验里与 baseline 是同一棵树：refactor 验收会空过，不能计为 pass。"""
        from adaptive_rsi import pipeline
        self.runtime.agent = self.no_change_agent()
        task, run, project, base, directory, workspace = self.no_change_inputs(
            "Refactor the calculator helper without changing behavior")
        trial = self.runtime.new_trial_context(run)
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "pass", "checks": {}, "improvement": {"decision": "pass"}}) as evaluate:
            outcome = pipeline.execute_candidate(
                self.runtime, trial, project, task, project["path"], base, directory, workspace,
                [], experiment=True)
        # 报告中的可达输入：计划被判成 refactor（baseline 全过即可 pass 的分支）。
        self.assertEqual(change_kind(task, json.loads((directory / "plan.json").read_text())), "refactor")
        # 修复前：空补丁仍进入评估，评估器返回 pass，试验被计为成功。
        self.assertFalse(evaluate.called)
        self.assertEqual(outcome["decision"], "insufficient_evidence")
        self.assertTrue(outcome["no_change"])
        self.assertEqual(outcome["reason"], "Experiment produced no code changes")

    def test_production_without_code_changes_still_becomes_obsolete(self):
        """生产路径的空补丁语义不变：记为 obsolete 而不是进入评估。"""
        from adaptive_rsi import pipeline
        self.runtime.agent = self.no_change_agent()
        task, run, project, base, directory, workspace = self.no_change_inputs(
            "Refactor the calculator helper without changing behavior")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate") as evaluate:
            outcome = pipeline.execute_candidate(
                self.runtime, run, project, task, project["path"], base, directory, workspace, [])
        self.assertIsNone(outcome)
        self.assertFalse(evaluate.called)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "obsolete")

    def test_missing_acceptance_checks_is_a_host_hold_not_an_empty_trial(self):
        """无验收检查是宿主侧早退：实验要返回真实原因，不能记成“模型没有改动”。"""
        from adaptive_rsi import pipeline
        bare = self.root / "bare"
        bare.mkdir()
        git(bare, "init", "--quiet")
        (bare / "notes.txt").write_text("no manifest and no discoverable checks\n")
        git(bare, "add", ".")
        git(bare, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--quiet", "-m", "bare")
        project_id = self.runtime.add_project(bare)
        self.runtime.configure({"checks": [], "limits": {"retries": 0}, "evolution": {"enabled": False}}, project_id)
        self.runtime.pause(project_id, False)
        project = self.runtime.project(project_id)
        task_id = self.runtime.goal(project_id, "Fix addition")
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        run = self.store.claim(project_id, self.runtime.config(project_id))
        base = git(project["path"], "rev-parse", "HEAD")
        directory = self.root / "no-checks"
        workspace = snapshot(project["path"], directory / "workspace", base)
        trial = self.runtime.new_trial_context(run)
        ready = {"ready": True, "items": []}
        with patch("adaptive_rsi.readiness.inspect", return_value=ready):
            outcome = pipeline.execute_candidate(
                self.runtime, trial, project, task, project["path"], base, directory, workspace,
                [], experiment=True)
        # 实验早退返回决策字典，原因来自宿主侧，no_change 不参与映射。
        self.assertEqual(outcome["decision"], "insufficient_evidence")
        self.assertIn("acceptance checks", outcome["reason"])
        self.assertNotIn("no_change", outcome)
        with patch("adaptive_rsi.readiness.inspect", return_value=ready):
            production = pipeline.execute_candidate(
                self.runtime, run, project, task, project["path"], base,
                self.root / "no-checks-production", workspace, [])
        # 生产路径语义不变：仍然是 None，run 以 insufficient_evidence 收尾。
        self.assertIsNone(production)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"],
                         "insufficient_evidence")
        # 试验账本把这次早退记成宿主侧保留，而不是“模型没有改动”。
        # 账本早退发生在规划之后，仍需真实 case 记录满足曝光上限。
        case_id = "case-no-checks"
        self.store.execute("INSERT INTO cases VALUES (?,?,?,?,?,?,?)",
                           (case_id, project_id, "no-checks", "validation",
                            encode({"task": "Fix addition", "base": base, "checks": []}), 0, time.time()))
        with patch("adaptive_rsi.readiness.inspect", return_value=ready):
            mapped = Evolution(self.runtime).run_configuration(
                {**run, "task": task_id}, project, {"id": case_id, "family": "no-checks", "split": "validation"},
                {"task": "Fix addition", "base": base, "checks": [], "repository": str(bare), "overlay": None},
                "candidate", 0, [], self.root / "mapped", "candidate", self.runtime.config(project_id))
        self.assertFalse(mapped["pass"])
        self.assertFalse(mapped["no_change"])
        self.assertIn("acceptance checks", mapped["reason"])
        self.assertNotEqual(mapped["reason"], "No change")

    def scope_agent(self, implementation, scope=("src",), change_kind="refactor"):
        """计划范围固定为窄目录，实现模型在工作区直接执行给定的文件动作。"""
        class Scoped(FakeAgent):
            def invoke(self, role, prompt, workspace, project, run, config, cancel=None, protected=()):
                if role == "implementation":
                    self.roles.append((role, config["models"][role]))
                    implementation(Path(workspace))
                    return {"summary": "Scoped implementation"}
                result = super().invoke(role, prompt, workspace, project, run, config, cancel, protected)
                if role == "planning":
                    result["scope"] = list(scope)
                    result["change_kind"] = change_kind
                return result
        return Scoped()

    def scoped_repo(self, files):
        for path, content in files.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost",
            "commit", "-qm", "scoped tree")

    def test_scope_gate_rejects_rename_source_outside_plan(self):
        """rename 只报目标路径时，计划外文件可以借改名“删除”而躲过范围门禁。"""
        from adaptive_rsi import pipeline
        self.scoped_repo({"conftest.py": "COLLECTED = True\n", "src/app.py": "VALUE = 1\n"})

        def implementation(workspace):
            git(workspace, "mv", "conftest.py", "src/conftest.py")
            (workspace / "src/app.py").write_text("VALUE = 2\n")
        self.runtime.agent = self.scope_agent(implementation)
        task, run, project, base, directory, workspace = self.no_change_inputs(
            "Refactor the scoped tree layout while preserving behavior")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "fail", "reason": "Scope gate bypassed", "checks": {},
                 "execution_environment": {"backend": "test", "build": "test"}}) as evaluate:
            with self.assertRaisesRegex(RuntimeError, "Change escaped planned scope: conftest.py"):
                pipeline.execute_candidate(self.runtime, run, project, task, project["path"], base,
                                           directory, workspace, [])
        self.assertFalse(evaluate.called)
        self.assertFalse((directory / "candidate.patch").exists())

    def test_scope_gate_allows_rename_inside_plan(self):
        """范围内 rename 仍通过范围校验，补丁照常封存。"""
        from adaptive_rsi import pipeline
        self.scoped_repo({"src/a.py": "VALUE = 1\n", "src/app.py": "VALUE = 1\n"})

        def implementation(workspace):
            git(workspace, "mv", "src/a.py", "src/b.py")
            (workspace / "src/app.py").write_text("VALUE = 2\n")
        self.runtime.agent = self.scope_agent(implementation)
        task, run, project, base, directory, workspace = self.no_change_inputs(
            "Refactor the scoped tree layout while preserving behavior")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "fail", "reason": "Scope gate passed", "checks": {},
                 "execution_environment": {"backend": "test", "build": "test"}}) as evaluate:
            outcome = pipeline.execute_candidate(self.runtime, run, project, task, project["path"], base,
                                                 directory, workspace, [])
        self.assertTrue(evaluate.called)
        self.assertEqual(outcome["decision"], "fail")
        self.assertIn("rename from src/a.py", (directory / "candidate.patch").read_text())

    def planning_agent(self, **overrides):
        """Schema-valid ready plan with fields overridden by the case."""
        class Planned(FakeAgent):
            def invoke(self, role, prompt, workspace, project, run, config, cancel=None, protected=()):
                result = super().invoke(role, prompt, workspace, project, run, config, cancel, protected)
                if role == "planning":
                    result.update(overrides)
                return result
        return Planned()

    def test_empty_acceptance_plan_stops_as_insufficient_evidence(self):
        """schema 合法但 acceptance 为空的 ready 计划是需要重新评估的证据问题，不是内部故障。"""
        self.runtime.agent = self.planning_agent(scope=["src"], acceptance=[])
        self.scoped_repo({"src/app.py": "VALUE = 1\n"})
        task, run = self.claim("Fix the scoped value")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}):
            self.runtime.process(run)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        result = json.loads(row["result"] or "{}")
        self.assertEqual(row["state"], "insufficient_evidence", result)
        self.assertEqual(result["failure"]["code"], "improvement")
        self.assertEqual(result["failure"]["action"], "inspect_evidence")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "insufficient_evidence")
        plan = json.loads((self.store.root / "runs" / run["id"] / "plan.json").read_text())
        self.assertEqual(plan["acceptance"], [])
        self.assertFalse((self.store.root / "runs" / run["id"] / "tool-scope.json").exists())

    def test_whole_repository_plan_scope_stops_as_insufficient_evidence(self):
        """把整个仓库当范围的计划同样停在 insufficient_evidence，且不生成授权范围。"""
        from adaptive_rsi import pipeline
        self.runtime.agent = self.planning_agent(scope=["."])
        self.scoped_repo({"src/app.py": "VALUE = 1\n"})
        task, run, project, base, directory, workspace = self.no_change_inputs("Fix the scoped value")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}):
            outcome = pipeline.execute_candidate(self.runtime, run, project, task, project["path"], base,
                                                 directory, workspace, [])
        self.assertIsNone(outcome)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        result = json.loads(row["result"] or "{}")
        self.assertEqual(row["state"], "insufficient_evidence", result)
        self.assertEqual(result["failure"]["code"], "improvement")
        self.assertEqual(result["reason"], "Plan must name narrower scope than the entire repository")
        self.assertTrue((directory / "plan.json").exists())
        self.assertFalse((directory / "tool-scope.json").exists())

    def test_experiment_plan_contract_failure_returns_insufficient_evidence(self):
        """实验路径不写运行状态，但必须返回 insufficient_evidence 而不是抛异常。"""
        from adaptive_rsi import pipeline
        self.runtime.agent = self.planning_agent(scope=["src"], acceptance=[])
        self.scoped_repo({"src/app.py": "VALUE = 1\n"})
        task, run, project, base, directory, workspace = self.no_change_inputs("Fix the scoped value")
        trial = self.runtime.new_trial_context(run)
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}):
            outcome = pipeline.execute_candidate(self.runtime, trial, project, task, project["path"], base,
                                                 directory, workspace, [], experiment=True)
        self.assertEqual(outcome["decision"], "insufficient_evidence")
        self.assertEqual(outcome["reason"], "Plan lacks scope or acceptance criteria")
        self.assertTrue((directory / "plan.json").exists())

    def rollback_fixture(self, forward, saved_files, patch_edit=None):
        """构造一次已完成的候选 run（可含 rename）和它的 rollback 任务。"""
        (self.repo / "pkg").mkdir(parents=True, exist_ok=True)
        (self.repo / "pkg/keep.py").write_text("KEEP = 1\n")
        (self.repo / "pkg/legacy.py").write_text(
            "\n".join(f"VALUE_{index} = {index}" for index in range(40)) + "\n")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost",
            "commit", "-qm", "rollback baseline")
        base_before = git(self.repo, "rev-parse", "HEAD")
        forward(self.repo)
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost",
            "commit", "-qm", "prior candidate")
        base_after = git(self.repo, "rev-parse", "HEAD")
        patch = git(self.repo, "diff", "--binary", base_before, base_after)
        if patch_edit:
            patch = patch_edit(patch)
        prior = self.store.root / "runs" / "prior-run"
        prior.mkdir(parents=True)
        (prior / "candidate.patch").write_text(patch + "\n", encoding="utf-8")
        task = self.runtime.goal(self.project, "Revert the prior candidate")
        # 原始 run 的 files 与 changes() 一致：rename 只留下目标路径。
        self.store.execute(
            "INSERT INTO runs(id,task,project,state,config,strategy,base,path,started,ended,result) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("prior-run", task, self.project, "merged", "{}", "[]", base_before, str(prior),
             1.0, 2.0, json.dumps({"files": list(saved_files), "summary": "prior candidate"})))
        self.store.execute("UPDATE tasks SET source='rollback', evidence=? WHERE id=?",
                           (json.dumps([{"run": "prior-run"}]), task))
        return self.store.claim(self.project, self.runtime.config(self.project))

    def test_rollback_of_renamed_candidate_declares_rename_source(self):
        """回滚含 rename 的候选：计划范围必须补上反向补丁恢复的源路径。"""
        def forward(repo):
            git(repo, "mv", "pkg/legacy.py", "pkg/moved.py")
            with (repo / "pkg/moved.py").open("a") as stream:
                stream.write("EXTRA = 1\n")
        run = self.rollback_fixture(forward, ["pkg/moved.py"])
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "pass", "reason": "Reverse patch restores the baseline", "checks": {},
                 "execution_environment": {"backend": "test", "build": "test"}}):
            self.runtime.process(run)
        row = self.store.one("SELECT state,result,path FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "awaiting_approval", row["result"])
        plan = json.loads((Path(row["path"]) / "plan.json").read_text())
        self.assertEqual(sorted(plan["scope"]), ["pkg/legacy.py", "pkg/moved.py"])

    def test_rollback_rejects_paths_injected_into_saved_patch(self):
        """损坏或篡改的存档补丁多出的路径仍被范围门禁拒绝。"""
        def forward(repo):
            git(repo, "mv", "pkg/legacy.py", "pkg/moved.py")
            with (repo / "pkg/moved.py").open("a") as stream:
                stream.write("EXTRA = 1\n")

        def tamper(patch):
            # git() 去掉了补丁末尾换行，拼接前补回，模拟被追加了一段额外 hunk。
            return patch + "\ndiff --git a/pkg/keep.py b/pkg/keep.py\n--- a/pkg/keep.py\n+++ b/pkg/keep.py\n" \
                           "@@ -1 +1 @@\n-KEEP = 0\n+KEEP = 1\n"
        run = self.rollback_fixture(forward, ["pkg/moved.py"], patch_edit=tamper)
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate") as evaluate:
            self.runtime.process(run)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "blocked", row["result"])
        self.assertIn("Change escaped planned scope: pkg/keep.py", json.loads(row["result"])["reason"])
        self.assertFalse(evaluate.called)

    @staticmethod
    def staged_diff_failure(real):
        """只让读取暂存路径列表的 git 调用失败，其余 git 命令照常执行。"""
        def runner(root, *args, **kwargs):
            if tuple(args[:3]) == ("diff", "--cached", "--no-renames"):
                raise RuntimeError("git diff --cached failed: index.lock exists")
            return real(root, *args, **kwargs)
        return runner

    def test_scope_gate_fails_closed_when_touched_paths_cannot_be_read(self):
        """git 读不到暂存改动时不能退回 rename 折叠列表，否则计划外删除会静默放行。"""
        from adaptive_rsi import pipeline
        self.scoped_repo({"conftest.py": "COLLECTED = True\n", "src/app.py": "VALUE = 1\n"})

        def implementation(workspace):
            git(workspace, "mv", "conftest.py", "src/conftest.py")
            (workspace / "src/app.py").write_text("VALUE = 2\n")
        self.runtime.agent = self.scope_agent(implementation)
        task, run, project, base, directory, workspace = self.no_change_inputs(
            "Refactor the scoped tree layout while preserving behavior")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "fail", "reason": "Scope gate bypassed", "checks": {},
                 "execution_environment": {"backend": "test", "build": "test"}}) as evaluate, \
             patch("adaptive_rsi.pipeline.git", new=self.staged_diff_failure(git)):
            with self.assertRaisesRegex(RuntimeError, "Cannot verify touched paths"):
                pipeline.execute_candidate(self.runtime, run, project, task, project["path"], base,
                                           directory, workspace, [])
        self.assertFalse(evaluate.called)
        self.assertFalse((directory / "candidate.patch").exists())

    def test_documentation_gate_fails_closed_when_touched_paths_cannot_be_read(self):
        """文档门禁同样不能退回折叠列表：读不到被删掉的源文件就必须拒绝。"""
        from adaptive_rsi import pipeline
        self.scoped_repo({"calculator.py": "VALUE = 1\n"})

        def implementation(workspace):
            (workspace / "docs").mkdir(exist_ok=True)
            git(workspace, "mv", "calculator.py", "docs/guide.md")
        self.runtime.agent = self.scope_agent(implementation, scope=("docs",), change_kind="documentation")
        task, run, project, base, directory, workspace = self.no_change_inputs("Update usage guide")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "fail", "reason": "Documentation gate bypassed", "checks": {},
                 "execution_environment": {"backend": "test", "build": "test"}}) as evaluate, \
             patch("adaptive_rsi.pipeline.git", new=self.staged_diff_failure(git)):
            with self.assertRaisesRegex(RuntimeError, "Cannot verify touched paths"):
                pipeline.execute_candidate(self.runtime, run, project, task, project["path"], base,
                                           directory, workspace, [])
        self.assertFalse(evaluate.called)
        self.assertFalse((directory / "candidate.patch").exists())

    def test_scope_gate_rejects_empty_touched_paths_for_non_empty_patch(self):
        """读取“成功”却给出空列表时同样失败：非空补丁不可能一个路径都没有。"""
        from adaptive_rsi import pipeline
        self.scoped_repo({"src/app.py": "VALUE = 1\n"})

        def implementation(workspace):
            (workspace / "src/app.py").write_text("VALUE = 2\n")
        self.runtime.agent = self.scope_agent(implementation)
        task, run, project, base, directory, workspace = self.no_change_inputs(
            "Refactor the scoped tree layout while preserving behavior")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "fail", "reason": "Scope gate bypassed", "checks": {},
                 "execution_environment": {"backend": "test", "build": "test"}}) as evaluate, \
             patch("adaptive_rsi.pipeline._touched_paths", return_value=set()):
            with self.assertRaisesRegex(RuntimeError, "git reported no staged paths"):
                pipeline.execute_candidate(self.runtime, run, project, task, project["path"], base,
                                           directory, workspace, [])
        self.assertFalse(evaluate.called)
        self.assertFalse((directory / "candidate.patch").exists())

    def high_risk_agent(self):
        """Use a patch that reaches evaluation and would otherwise require additional review."""
        class HighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, project, run, config, cancel=None, protected=()):
                result = super().invoke(role, prompt, workspace, project, run, config, cancel, protected)
                if role == "planning":
                    result["risk"] = "high"
                if role == "implementation":
                    calculator = workspace / "calculator.py"
                    calculator.write_text(calculator.read_text() + "# Preserve permissions for callers\n")
                return result
        return HighRisk()

    def test_experiment_eval_failure_skips_paid_review(self):
        """评估已失败的试验 verdict 必然被丢弃，review/risk_review 都不再付费执行。"""
        from adaptive_rsi import pipeline
        self.runtime.agent = self.high_risk_agent()
        task, run, project, base, directory, workspace = self.no_change_inputs("Fix addition")
        trial = self.runtime.new_trial_context(run)
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline",
                          return_value={"decision": "pass", "checks": {}}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "fail", "reason": "Candidate regressed on protected checks",
                 "checks": {}}) as evaluate:
            outcome = pipeline.execute_candidate(
                self.runtime, trial, project, task, project["path"], base, directory, workspace,
                [], experiment=True)
        self.assertTrue(evaluate.called)
        self.assertEqual(outcome["decision"], "fail")
        self.assertEqual(outcome["review"]["decision"], "skipped")
        self.assertEqual(outcome["review"]["reason"], "Candidate regressed on protected checks")
        self.assertEqual(outcome["review"]["evaluation"]["decision"], "fail")
        self.assertIsNone(outcome["risk_review"])
        # The high-risk plan and permissions change would otherwise require another review.
        self.assertNotIn("review", [role for role, _ in self.runtime.agent.roles])
        self.assertEqual(self.store.query("SELECT * FROM calls WHERE role='review'"), [])

    def test_experiment_passing_evaluation_still_runs_review(self):
        """回归保护：评估通过的试验照常执行评审。"""
        from adaptive_rsi import pipeline
        task, run, project, base, directory, workspace = self.no_change_inputs("Fix addition")
        trial = self.runtime.new_trial_context(run)
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                 "decision": "pass", "reason": "Fixed checks passed", "checks": {}}):
            outcome = pipeline.execute_candidate(
                self.runtime, trial, project, task, project["path"], base, directory, workspace,
                [], experiment=True)
        self.assertEqual(outcome["decision"], "pass")
        self.assertEqual(outcome["review"]["decision"], "pass")
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("review"), 1)

    def test_validation_failure_never_exposes_holdout_and_uses_production_path(self):
        self.import_cases()
        self.runtime.configure({"limits": {"daily_calls": 100}, "evolution": {"max_calls": 100}}, self.project)
        task, run = self.claim()
        directory = self.root / "experiment"
        directory.mkdir()
        def execute(run, project, task, *args, **kwargs):
            self.assertTrue(kwargs["experiment"])
            self.assertIn("validation", task["body"])
            call = self.store.reserve_call(self.project, run["id"], "implementation", DEFAULTS["models"]["implementation"], json.loads(run["config"]))
            self.store.execute("UPDATE calls SET tokens=100,state='completed' WHERE id=?", (call,))
            return {"decision": "fail", "reason": "No demonstrated gain"}
        with patch.object(self.runtime, "execute_candidate", side_effect=execute) as pipeline:
            result = Evolution(self.runtime).propose_and_evaluate(self.runtime.project(self.project), self.repo, directory, run)
        self.assertEqual(result["status"], "insufficient_evidence")
        self.assertEqual(pipeline.call_count, 12)
        self.assertEqual(self.store.query("SELECT id FROM cases WHERE split='holdout' AND uses != 0"), [])

    def test_monitor_ignores_unrelated_and_infrastructure_failures(self):
        evidence = {"compatibility": compatibility(self.runtime.config(self.project)), "monitor": {"passed": 0, "failed": 0}}
        for candidate in ["used", "unused"]:
            self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,'stable','{}',?,?)",
                               (candidate, self.project, candidate, encode(evidence), time.time()))
        task, run = self.claim()
        self.store.execute("UPDATE runs SET strategy=? WHERE id=?", (encode([{"id": "used"}]), run["id"]))
        evolution = Evolution(self.runtime)
        evolution.monitor(self.project, False, run, attributable=False)
        self.assertEqual(len(self.store.query("SELECT * FROM candidates WHERE status='stable'")), 2)
        evolution.monitor(self.project, False, run, attributable=True)
        self.assertEqual(self.store.one("SELECT status FROM candidates WHERE id='used'")["status"], "rolled_back")
        self.assertEqual(self.store.one("SELECT status FROM candidates WHERE id='unused'")["status"], "stable")

    def test_context_and_deduplication_use_evidence_without_collapsing_unrelated_titles(self):
        mapping = code_map(self.repo, "calculator", limit=1)
        self.assertEqual(mapping["files"][0]["path"], "calculator.py")
        self.assertTrue(mapping["files"][0]["anchors"])
        rows = [{"content": "addition lesson", "triggers": ["add"], "created": 1}]
        self.assertEqual(len(related(rows, "add")), 1)
        finding = {"title": "Wrong addition", "path": "calculator.py", "quote": "a - b"}
        backlog = [{"id": "a", "title": "Wrong addition", "evidence": "[]"}]
        self.assertIsNone(related_task(backlog, finding))
        backlog[0]["evidence"] = encode([finding])
        self.assertEqual(related_task(backlog, finding), "a")

    def test_chinese_goals_find_relevant_code_by_content(self):
        (self.repo / "login.py").write_text("def login(user):\n    # 登录失败时清理旧会话\n    return user is not None\n")
        git(self.repo, "add", "login.py")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "login")
        self.assertIn("登录", terms("修复登录失败"))
        mapping = code_map(self.repo, "修复登录失败", limit=3)
        self.assertEqual(mapping["files"][0]["path"], "login.py")
        self.assertTrue(any(anchor["line"] == 2 for anchor in mapping["files"][0]["anchors"]))
        self.assertLessEqual(len(terms("登录失败" * 6000)), 512)

    def test_detection_disabled_without_checks_stops_before_environment_and_planning(self):
        self.runtime.configure({'detected_checks': False, 'checks': []}, self.project)
        _, run = self.claim()
        with patch('adaptive_rsi.readiness.Sandbox.backend', return_value='docker'), \
             patch('adaptive_rsi.adapters.detect') as detect, \
             patch('adaptive_rsi.pipeline._prepare_environment') as prepare:
            self.runtime.process(run)
        row = self.store.one('SELECT state,result FROM runs WHERE id=?', (run['id'],))
        self.assertEqual(row['state'], 'insufficient_evidence', row)
        result = json.loads(row['result'])
        self.assertEqual(result['failure']['action'], 'check_readiness')
        self.assertEqual(result['readiness']['checks'], [])
        detect.assert_not_called()
        prepare.assert_not_called()
        self.assertEqual(self.runtime.agent.roles, [])

    def test_environment_tool_identity_uses_the_effective_detection_policy(self):
        detected = {'name': 'detected', 'cwd': '.', 'argv': ['npm', 'run', 'test']}
        (self.repo / 'deps').mkdir()
        (self.repo / 'deps/value.txt').write_text('seed')
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.runtime.configure({'detected_checks': enabled, 'environment': {'seed_paths': ['deps']}}, self.project)
                _, run = self.claim('Fix addition ' + str(enabled))
                with patch('adaptive_rsi.readiness.Sandbox.backend', return_value='docker'), \
                     patch('adaptive_rsi.adapters.detect', return_value={'checks': [detected]}) as detect, \
                     patch('adaptive_rsi.pipeline.detect', return_value={'checks': [detected]}) as planning_detect, \
                     patch('adaptive_rsi.evaluator.host_tool_versions', return_value={}) as tools, \
                     patch.object(self.runtime.evaluator, 'evaluate', return_value={
                         'decision': 'pass', 'reason': 'Fixed checks passed', 'checks': {}}) as evaluate:
                    self.runtime.process(run)
                tools.assert_called_once_with(CHECKS + ([detected] if enabled else []))
                self.assertEqual(evaluate.call_args.args[2], CHECKS)
                if not enabled:
                    detect.assert_not_called()
                    planning_detect.assert_not_called()
                from adaptive_rsi.readiness import verified_check_proof
                config = self.runtime.config(self.project)
                self.assertIsNotNone(verified_check_proof(self.store, self.runtime.project(self.project), config))
                self.assertIsNone(verified_check_proof(self.store, self.runtime.project(self.project),
                                                       {**config, 'detected_checks': not enabled}))

    def test_prepared_environment_is_reused_on_the_normal_pipeline_path(self):
        (self.repo / "deps").mkdir()
        (self.repo / "deps/value.txt").write_text("sealed dependency")
        self.runtime.configure({"environment": {"seed_paths": ["deps"]}}, self.project)
        task, run = self.claim("Fix addition")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": [], "checks": CHECKS}), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                "decision": "pass", "reason": "Fixed checks passed", "checks": {}}) as evaluate:
            self.runtime.process(run)
            second_task, second_run = self.claim("Correct addition again")
            self.runtime.process(second_run)
        self.assertEqual(evaluate.call_count, 2)
        messages = [row["message"] for row in self.store.query(
            "SELECT message FROM events WHERE project=? AND kind='environment' ORDER BY seq", (self.project,))]
        self.assertIn("Sealed dependency preparation frozen", messages)
        self.assertIn("Sealed dependency preparation reused", messages)
        self.assertEqual((Path(self.store.one("SELECT path FROM runs WHERE id=?", (run["id"],))["path"])
                          / "workspace/deps/value.txt").read_text(), "sealed dependency")
        self.assertEqual((Path(self.store.one("SELECT path FROM runs WHERE id=?", (run["id"],))["path"])
                          / "dependencies/deps/value.txt").read_text(), "sealed dependency")

    def test_cached_rejected_review_is_invalidated_without_reuse_event(self):
        from types import SimpleNamespace
        from adaptive_rsi.recovery import cached, save
        task, _ = self.claim()
        for identifier in ("prior-review-run", "next-review-run"):
            self.store.execute("INSERT INTO runs(id,task,project,state,config,started,ended) "
                               "VALUES (?,?,?,'failed','{}',1,2)", (identifier, task, self.project))
        runtime = SimpleNamespace(store=self.store)
        save(runtime, {"id": "prior-review-run"}, "review", {"decision": "fail"}, "review-signature")
        accept = lambda value: value.get("decision") == "pass"
        self.assertIsNone(cached(runtime, {"id": "next-review-run", "task": task, "project": self.project},
                                 "review", "review-signature", accept=accept))
        events = self.store.query("SELECT kind,data FROM events WHERE run='next-review-run' ORDER BY seq")
        self.assertNotIn("stage_reused", [row["kind"] for row in events])
        invalid = [json.loads(row["data"]) for row in events if row["kind"] == "stage_invalidated"]
        self.assertEqual(invalid[-1]["reason"], "result_requires_rework")
        save(runtime, {"id": "prior-review-run"}, "review", {"decision": "pass"}, "review-signature")
        self.assertEqual(cached(runtime, {"id": "next-review-run", "task": task, "project": self.project},
                                "review", "review-signature", accept=accept)["decision"], "pass")

    def test_reused_dirty_review_record_only_invalidates_its_own_stage(self):
        class RejectOnce(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                result = super().invoke(role, *args, **kwargs)
                if role == "review" and not getattr(self, "reviewed", False):
                    self.reviewed = True
                    result["decision"] = "fail"
                    result["reason"] = "Rejected to create a retryable failed run"
                return result
        self.runtime.agent = RejectOnce()
        task, run = self.claim()
        baseline = (str(self.repo), git(self.repo, "rev-parse", "HEAD"), "main")
        # 恢复只复用完整且来源一致的评估记录，桩数据需具备真实记录的判定、
        # 检查明细和 harness 指纹，否则会被当作不完整记录重新评价。
        identity = {"build": "test-build", "backend": "docker", "image_id": "sha256:" + "a" * 64}
        evaluation = {"decision": "pass", "reason": "Fixed checks passed", "harness_hash": "stub",
                      "checks": {"candidate": [{"name": "real unittest regression", "cwd": ".",
                                                "argv": ["python3", "-m", "unittest"], "passed": True,
                                                "exit_code": 0, "error": None}]}}
        with patch("adaptive_rsi.delivery.baseline", return_value=baseline), \
             patch("adaptive_rsi.readiness.inspect", return_value={"ready": True}), \
             patch.object(self.runtime.evaluator, "_execution_environment",
                          return_value=(self.runtime.config(self.project), identity)), \
             patch.object(self.runtime.evaluator, "evaluate", return_value=evaluation):
            self.runtime.process(run)
            self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "failed")
            result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
            self.assertEqual(result["review"]["decision"], "fail")
            # 模拟历史脏记录：schema 内但缺必需字段，归一化后仍无法通过校验；
            # accept 只看 decision，脏记录伪装成 pass 仍然会被复用路径拦下。
            dirty = {key: value for key, value in result["review"].items() if key != "findings"}
            dirty["decision"] = "pass"
            self.store.execute("UPDATE stages SET data=? WHERE run=? AND stage='review'", (encode(dirty), run["id"]))
            self.runtime.retry(task)
            second = self.store.claim(self.project, self.runtime.config(self.project))
            self.runtime.process(second)
            # 单条脏记录只作废评审项；其余阶段照常复用，恢复不被中断。
            self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")
            events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
            invalid = [json.loads(row["data"]) for row in events if row["kind"] == "stage_invalidated"]
            invalidated = [row for row in invalid if row["reason"] == "reused_record_invalid"]
            self.assertEqual([row["stage"] for row in invalidated], ["review"])
            self.assertTrue(invalidated[0]["from_run"])
            self.assertIn("schema", invalidated[0]["error"])
            reused = [json.loads(row["data"])["stage"] for row in events if row["kind"] == "stage_reused"]
            self.assertIn("planning", reused)
            # 脏记录在复用事件之前就被拦下，不会让用量统计虚增复用阶段。
            self.assertNotIn("review", reused)
            review = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (second["id"],))["result"])["review"]
            self.assertEqual(review["decision"], "pass")
            self.assertIn("findings", review)
        # 脏记录被作废后重新评审；取消候选后重试，修正后的记录照常复用，不再重跑评审角色。
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("review"), 2)
        # 评审否决的是这个补丁本身，重试必须重新实现而不是重放被否决的补丁。
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("implementation"), 2)
        self.runtime.cancel_task(task)
        self.runtime.retry(task)
        third = self.store.claim(self.project, self.runtime.config(self.project))
        with patch("adaptive_rsi.delivery.baseline", return_value=baseline), \
             patch("adaptive_rsi.readiness.inspect", return_value={"ready": True}), \
             patch.object(self.runtime.evaluator, "_execution_environment",
                          return_value=(self.runtime.config(self.project), identity)), \
             patch.object(self.runtime.evaluator, "evaluate", return_value=evaluation):
            self.runtime.process(third)
        third_events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (third["id"],))
        third_reused = [json.loads(row["data"])["stage"] for row in third_events if row["kind"] == "stage_reused"]
        self.assertIn("review", third_reused)
        self.assertIn("validated_candidate", third_reused)
        self.assertNotIn("reused_record_invalid", [json.loads(row["data"]).get("reason") for row in third_events])
        self.assertEqual([r[0] for r in self.runtime.agent.roles].count("review"), 2)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")

    def test_sealed_insufficient_review_is_reviewed_again_on_retry(self):
        """封存的评审结果同样要过审批门禁：证据不足的复查必须真正重跑。"""
        class UnsureFirst(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                result = super().invoke(role, *args, **kwargs)
                if role == "review" and [r[0] for r in self.roles].count("review") == 1:
                    result["decision"] = "insufficient_evidence"
                    result["reason"] = "Deferred: the first pass did not inspect the staged diff"
                return result
        self.runtime.agent = UnsureFirst()
        self.runtime.configure({"checks": CHECKS, "recovery": {"reuse_sealed_checkpoints": True}}, self.project)
        task, run = self.claim()
        identity = {"build": "test-build", "backend": "docker", "image_id": "sha256:" + "a" * 64}
        scenarios = (*self.evaluation_sandbox(),
                     patch.object(self.runtime.evaluator, "_execution_environment",
                                  return_value=(self.runtime.config(self.project), identity)))
        reviews = lambda: [r[0] for r in self.runtime.agent.roles].count("review")
        checkpoint = {}
        real_execute = self.runtime.evaluator.execute_stage
        def recording_execute(name, inputs, action, **options):
            # 记下 pipeline 为 review 阶段算出的封存键，稍后用同一份输入封存旧记录。
            if name.startswith("review:"):
                checkpoint.update(name=name, inputs=inputs)
            return real_execute(name, inputs, action, **options)
        with ExitStack() as stack:
            for scenario in scenarios:
                stack.enter_context(scenario)
            # 只旁听不改变行为：封存判定与真实评审执行都走原路径。
            stack.enter_context(patch.object(self.runtime.evaluator, "execute_stage",
                                             side_effect=recording_execute))
            self.runtime.process(run)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "insufficient_evidence")
        first = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertEqual(first["review"]["decision"], "insufficient_evidence")
        self.assertEqual(reviews(), 1)
        # 旧行为会把证据不足的评审结果一起封存，重试时原样播回，复发永远拿不到新结论。
        self.runtime.evaluator.seal_checkpoint(checkpoint["name"], checkpoint["inputs"], first["review"],
                                               effect="read_only")
        self.runtime.retry(task)
        second = self.store.claim(self.project, self.runtime.config(self.project))
        with ExitStack() as stack:
            for scenario in scenarios:
                stack.enter_context(scenario)
            self.runtime.process(second)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")
        # 封存的不足证据没有被播回：评审角色被真实调用了一次。
        self.assertEqual(reviews(), 2)
        second_events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
        invalidated = [json.loads(row["data"]) for row in second_events if row["kind"] == "stage_invalidated"]
        self.assertIn(("review", "result_requires_rework"),
                      [(row["stage"], row["reason"]) for row in invalidated])
        self.assertFalse([json.loads(row["data"]) for row in second_events if row["kind"] == "stage_reused"
                          and "checkpoint" in json.loads(row["data"])])
        # 通过的复查结果正常封存：清掉阶段记录后只剩检查点，重试直接复用而不再评审。
        self.store.execute("DELETE FROM stages WHERE stage='review' AND run IN (SELECT id FROM runs WHERE task=?)",
                           (task,))
        self.runtime.cancel_task(task)
        self.runtime.retry(task)
        third = self.store.claim(self.project, self.runtime.config(self.project))
        with ExitStack() as stack:
            for scenario in scenarios:
                stack.enter_context(scenario)
            self.runtime.process(third)
        self.assertEqual(reviews(), 2)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")
        third_events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (third["id"],))
        self.assertIn({"stage": "review", "checkpoint": checkpoint["name"]},
                      [json.loads(row["data"]) for row in third_events if row["kind"] == "stage_reused"])

    def test_stored_review_records_are_renormalized_before_reuse(self):
        from adaptive_rsi.recovery import enforce_cached_review
        from adaptive_rsi.review import enforce_review
        review = enforce_review(self.runtime.agent.invoke("review", "", None, None, None, DEFAULTS), DEFAULTS)
        self.assertEqual(review["decision"], "pass")
        # 落库形态（含派生字段）先被归一化回 schema 字段，再重新校验，健康记录照常复用。
        healthy = enforce_cached_review(review, DEFAULTS)
        self.assertEqual(healthy["decision"], "pass")
        self.assertEqual(healthy["reported_decision"], "pass")
        # 自称通过但含阻断性发现：重新推导的结论优先，旧记录不能放宽门禁。
        stale = {**review, "findings": [{"severity": "critical", "area": "correctness", "path": "calculator.py",
                                         "line": 2, "title": "Wrong addition", "reason": "add subtracts",
                                         "suggestion": "Use addition"}]}
        self.assertEqual(enforce_cached_review(stale, DEFAULTS)["decision"], "fail")
        # 无法重建的脏记录继续抛错，由 cached() 捕获后只作废该项。
        dirty = {key: value for key, value in review.items() if key != "findings"}
        with self.assertRaises(RuntimeError):
            enforce_cached_review(dirty, DEFAULTS)

    def test_documentation_plan_cannot_change_source_even_with_real_scope(self):
        class Drift(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                if role == "planning":
                    result = super().invoke(role, *args, **kwargs)
                    result.update(change_kind="documentation", scope=["calculator.py", "docs"])
                    return result
                if role == "implementation":
                    (args[1] / "docs").mkdir(exist_ok=True)
                    (args[1] / "docs/guide.md").write_text("guide\n")
                    (args[1] / "calculator.py").write_text("def add(a, b):\n    return a + b\n")
                    return {"summary": "Documented the arithmetic contract"}
                return super().invoke(role, *args, **kwargs)
        self.runtime.agent = Drift()
        task, run = self.claim("Update usage guide")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": [], "checks": CHECKS}), \
             patch.object(self.runtime.evaluator, "evaluate", wraps=self.runtime.evaluator.evaluate) as evaluate:
            self.runtime.process(run)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        result = json.loads(row["result"])
        self.assertEqual(row["state"], "insufficient_evidence")
        self.assertIn("documentation", result["reason"].lower())
        self.assertEqual(evaluate.call_count, 0)
        self.assertNotIn("review", [role for role, _ in self.runtime.agent.roles])

    def test_documentation_change_still_runs_fixed_checks(self):
        class Docs(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                if role == "planning":
                    result = super().invoke(role, *args, **kwargs)
                    result.update(change_kind="documentation", scope=["docs"])
                    return result
                if role == "implementation":
                    (args[1] / "docs").mkdir(exist_ok=True)
                    (args[1] / "docs/guide.md").write_text("guide\n")
                    return {"summary": "Documented the arithmetic contract"}
                return super().invoke(role, *args, **kwargs)
        self.runtime.agent = Docs()
        task, run = self.claim("Update usage guide")
        # 保存被替换的评估结果时会在缺少执行身份的情况下回填 execution_identity，
        # 真实探测宿主机 docker；CI 冷启动探测偶发失败，就会把「文档改动仍跑固定
        # 检查」误报成 blocked。后端探测与本用例无关，固定返回值即可。
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": [], "checks": CHECKS}), \
             patch("adaptive_rsi.evaluator.Sandbox.backend", return_value="stub"), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                "decision": "pass", "reason": "Fixed checks passed", "checks": {}}) as evaluate:
            self.runtime.process(run)
        self.assertEqual(evaluate.call_count, 1)
        self.assertEqual(evaluate.call_args.args[2], CHECKS)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"],
                         "awaiting_approval")

    def test_evaluation_identity_probe_failure_keeps_completed_evaluation(self):
        # 评估器返回缺 execution_environment 的记录时，保存前补写身份要探测沙箱；
        # 探测失败只能放弃补写（缺键记录不会被复用），不能把已完成的评估判成环境故障。
        class Docs(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                if role == "planning":
                    result = super().invoke(role, *args, **kwargs)
                    result.update(change_kind="documentation", scope=["docs"])
                    return result
                if role == "implementation":
                    (args[1] / "docs").mkdir(exist_ok=True)
                    (args[1] / "docs/guide.md").write_text("guide\n")
                    return {"summary": "Documented the arithmetic contract"}
                return super().invoke(role, *args, **kwargs)
        self.runtime.agent = Docs()
        task, run = self.claim("Update usage guide")
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": [], "checks": CHECKS}), \
             patch.object(self.runtime.evaluator, "execution_identity",
                          side_effect=RuntimeError("No working sandbox")), \
             patch.object(self.runtime.evaluator, "evaluate", return_value={
                "decision": "pass", "reason": "Fixed checks passed", "checks": {}}):
            self.runtime.process(run)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"],
                         "awaiting_approval")
        saved = json.loads(self.store.one("SELECT data FROM stages WHERE run=? AND stage='evaluation'",
                                          (run["id"],))["data"])
        self.assertEqual(saved["decision"], "pass")
        self.assertNotIn("execution_environment", saved)

    def test_stage_cache_keys_only_change_for_relevant_settings(self):
        config = self.runtime.config(self.project)
        before, _ = _stage_config(config, "planning")
        changed = json.loads(json.dumps(config))
        changed["models"]["implementation"]["effort"] = "high"
        after, _ = _stage_config(changed, "planning")
        self.assertEqual(fingerprint(before), fingerprint(after))
        implementation_before, _ = _stage_config(config, "implementation")
        implementation_after, _ = _stage_config(changed, "implementation")
        self.assertNotEqual(fingerprint(implementation_before), fingerprint(implementation_after))

    def test_stage_cache_keys_ignore_providers_the_stage_never_routes_to(self):
        config = json.loads(json.dumps(self.runtime.config(self.project)))
        config["providers"] = [
            {"id": "local_gw", "name": "Local gateway", "protocol": "chat_completions",
             "base_url": "http://127.0.0.1:8080/v1", "env_key": ""},
            {"id": "spare_gw", "name": "Spare gateway", "protocol": "chat_completions",
             "base_url": "http://127.0.0.1:8081/v1", "env_key": ""},
        ]
        config["models"]["evolution"]["provider"] = "local_gw"
        stages = ["planning", "acceptance", "implementation", "review"]
        before = {stage: fingerprint(_stage_config(config, stage)[0]) for stage in stages}
        changed = json.loads(json.dumps(config))
        changed["providers"][0]["base_url"] = "http://127.0.0.1:9080/v1"
        changed["providers"][1]["base_url"] = "http://127.0.0.1:9081/v1"
        for stage in stages:
            self.assertEqual(fingerprint(_stage_config(changed, stage)[0]), before[stage], stage)

    def test_stage_cache_keys_change_for_the_provider_the_stage_routes_to(self):
        config = json.loads(json.dumps(self.runtime.config(self.project)))
        config["providers"] = [
            {"id": "plan_gw", "name": "Planning gateway", "protocol": "chat_completions",
             "base_url": "http://127.0.0.1:8080/v1", "env_key": ""},
            {"id": "fallback_gw", "name": "Fallback gateway", "protocol": "chat_completions",
             "base_url": "http://127.0.0.1:8081/v1", "env_key": ""},
        ]
        config["models"]["planning"]["provider"] = "plan_gw"
        config["models"]["planning"]["fallback"] = {"provider": "fallback_gw", "model": "local-model",
                                                    "effort": "high", "fallback": None}
        before_planning, _ = _stage_config(config, "planning")
        before_acceptance, _ = _stage_config(config, "acceptance")
        before_implementation, _ = _stage_config(config, "implementation")

        primary = json.loads(json.dumps(config))
        primary["providers"][0]["base_url"] = "http://127.0.0.1:9080/v1"
        self.assertNotEqual(fingerprint(_stage_config(primary, "planning")[0]), fingerprint(before_planning))
        self.assertNotEqual(fingerprint(_stage_config(primary, "acceptance")[0]), fingerprint(before_acceptance))
        self.assertEqual(fingerprint(_stage_config(primary, "implementation")[0]), fingerprint(before_implementation))

        fallback = json.loads(json.dumps(config))
        fallback["providers"][1]["base_url"] = "http://127.0.0.1:9081/v1"
        self.assertNotEqual(fingerprint(_stage_config(fallback, "planning")[0]), fingerprint(before_planning))

    def test_review_evidence_keeps_results_without_full_check_transcripts(self):
        evaluation = {"decision": "pass", "checks": {"candidate": [{
            "name": "tests", "argv": ["python3", "-m", "unittest"], "passed": True,
            "stdout": "x" * 100000, "stderr": "noise"}]}}
        evidence = _review_evidence(evaluation)
        self.assertTrue(evidence["checks"]["candidate"][0]["passed"])
        self.assertNotIn("stdout", evidence["checks"]["candidate"][0])
        self.assertNotIn("stderr", evidence["checks"]["candidate"][0])

    def test_documentation_commit_does_not_repeat_module_inspection(self):
        self.assertFalse(Runtime._module_changed(None, {"README.md", "docs/diagram.png"}))
        self.assertTrue(Runtime._module_changed(None, {"desktop/icon.svg"}))
        self.assertTrue(Runtime._module_changed(
            {"cwd": ".", "language": "Python", "manifest": "pyproject.toml"},
            {"scripts/install-server.sh"}))
        self.runtime.configure({"sources": {"inspection": True}, "evolution": {"enabled": False}}, self.project)
        self.runtime.pause(self.project, False)
        self.runtime.request(self.project, "light")
        self.runtime.process(self.store.claim(self.project, self.runtime.config(self.project)))
        (self.repo / "README.md").write_text("documentation only\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "docs")
        self.runtime.request(self.project, "light")
        self.runtime.process(self.store.claim(self.project, self.runtime.config(self.project)))
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("analysis"), 1)

    def test_declared_module_paths_trigger_only_matching_inspection(self):
        class SyntheticScan(FakeAgent):
            malformed = False

            def invoke(self, role, prompt, *args, **kwargs):
                self.roles.append((role, json.loads(prompt.rsplit("\n", 1)[1])))
                return {} if self.malformed else {"findings": []}

        def commit_file(path):
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# synthetic change\n")
            git(self.repo, "add", path)
            git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", path)

        def scan(task, state="completed", origin="manual_scan"):
            run = self.store.claim(self.project, self.runtime.config(self.project))
            self.assertIsNotNone(run)
            self.assertEqual(run["task"], task)
            self.runtime.process(run)
            row = self.store.one("SELECT state,origin,result FROM runs WHERE id=?", (run["id"],))
            self.assertEqual(row["state"], state, row["result"])
            self.assertEqual(row["origin"], origin)
            return json.loads(row["result"])

        def request():
            return self.runtime.request(self.project, "light")

        self.runtime.agent = SyntheticScan()
        self.runtime.configure({"inspection": {"module_paths": [
            {"cwd": "services/api", "paths": ["shared/schema", "package-lock.json"]}]}}, self.project)
        module = {"cwd": "services/api", "language": "Python", "manifest": "services/api/pyproject.toml"}
        with patch("adaptive_rsi.runtime.detect", return_value={"modules": [module], "checks": []}):
            task = request()
            self.assertEqual(request(), task)
            scan(task)
            self.assertIsNone(self.store.claim(self.project, self.runtime.config(self.project)))
            scan(request())
            commit_file("shared/schema-other/file.py")
            scan(request())
            self.assertEqual(len(self.runtime.agent.roles), 1)

            commit_file("shared/schema/file.py")
            self.runtime.agent.malformed = True
            failed = scan(request(), state="blocked")
            self.assertEqual(failed["failure"]["code"], "inspection_malformed")
            self.runtime.agent.malformed = False
            self.runtime.retry(task)
            scan(task, origin="manual_retry")
            scan(request())
            self.assertEqual(len(self.runtime.agent.roles), 3)

            commit_file("services/api/handler.py")
            scan(request())
            commit_file("package-lock.json")
            scan(request())
        payloads = [data for _, data in self.runtime.agent.roles]
        self.assertEqual([data["changed_paths"] for data in payloads],
                         [None, ["shared/schema/file.py"], ["shared/schema/file.py"],
                          ["services/api/handler.py"], ["package-lock.json"]])
        self.assertEqual(payloads[-1]["selected_module"]["dependency_paths"], ["package-lock.json", "shared/schema"])

    def test_cited_file_is_read_before_the_context_budget_is_spent(self):
        (self.repo / "aaa.py").write_text("# noise long enough to spend the content budget\n")
        quote = "return a - b"
        with patch("adaptive_rsi.context._INDEX_BYTES", 36):
            mapping = code_map(self.repo, "noise", limit=1, evidence=[("calculator.py", quote)])
        self.assertEqual(mapping["files"][0]["path"], "calculator.py")
        self.assertIn({"line": 2, "declaration": "    " + quote}, mapping["files"][0]["anchors"])

    def test_cooldown_only_waits_persist_and_stop_after_three_deferrals(self):
        from adaptive_rsi.provider_health import ModelFailure, ProviderHealth
        task, run = self.claim()
        config = self.runtime.config(self.project)
        provider = config["models"]["planning"]["provider"]
        health = ProviderHealth(self.store)
        rate_limit = ModelFailure("HTTP 429 from synthetic provider", "rate_limit")
        rate_limit.retry_after = 3600
        health.record(config, provider, self.project, rate_limit)
        latest = health.status(config, provider, self.project)["retry_at"]

        def admit(*_, solver_policy):
            health.require(config, provider, self.project)
            self.fail("local admission should stop the candidate")

        with patch.object(self.runtime, "execute_candidate", side_effect=admit):
            for attempt in range(4):
                # A billing reservation alone does not prove a dispatched call.
                self.store.reserve_call(self.project, run["id"], "planning", config["models"]["planning"], config)
                self.runtime.process(run)
                reopened = Store(self.store.root)
                try:
                    row = reopened.one("SELECT * FROM tasks WHERE id=?", (task,))
                finally:
                    reopened.close()
                self.assertEqual((row["infra_retries"], row["cooldown_waits"], row["attempts"]),
                                 (0, min(3, attempt + 1), 0))
                problem = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])["failure"]
                self.assertEqual(problem["remote_attempt"], False)
                if attempt == 3:
                    self.assertEqual(row["state"], "blocked")
                    self.assertTrue(problem["auto_retry_exhausted"])
                    break
                self.assertEqual((row["state"], row["available"], problem["retry_kind"]),
                                 ("queued", latest, "provider_cooldown"))
                self.assertIsNone(self.store.claim(self.project, config))
                # Simulate independent renewals of the shared account cooldown.
                self.store.execute("UPDATE tasks SET available=0 WHERE id=?", (task,))
                run = self.store.claim(self.project, config)
        self.assertEqual(health.status(config, provider, self.project)["failures"], 1)
        self.runtime.retry(task)
        next_run = self.store.claim(self.project, config)
        self.assertEqual(next_run["origin"], "manual_retry")
        self.assertEqual(self.store.one("SELECT cooldown_waits FROM tasks WHERE id=?", (task,))["cooldown_waits"], 0)

    def test_dispatched_call_with_later_cooldown_preserves_infra_retry_and_cancellation(self):
        from adaptive_rsi.provider_health import ModelFailure, ProviderHealth
        task, run = self.claim()
        config = self.runtime.config(self.project)
        route = config["models"]["planning"]
        health = ProviderHealth(self.store)
        rate_limit = ModelFailure("HTTP 429 from synthetic provider", "rate_limit")
        rate_limit.retry_after = 3600
        health.record(config, route["provider"], self.project, rate_limit)
        cancelled = False

        def invoke_then_require(active, *_, solver_policy):
            call = self.store.reserve_call(self.project, active["id"], "planning", route, config)
            self.store.execute("UPDATE calls SET remote_attempt=1 WHERE id=?", (call,))
            if cancelled:
                self.runtime.cancel_task(task)
            health.require(config, route["provider"], self.project)

        with patch.object(self.runtime, "execute_candidate", side_effect=invoke_then_require):
            self.runtime.process(run)
            row = self.store.one("SELECT state,available,infra_retries,cooldown_waits FROM tasks WHERE id=?", (task,))
            self.assertEqual((row["state"], row["infra_retries"], row["cooldown_waits"]), ("queued", 1, 0))
            self.assertEqual(row["available"], health.status(config, route["provider"], self.project)["retry_at"])
            problem = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])["failure"]
            self.assertTrue(problem["remote_attempt"])
            self.assertEqual(problem["retry_kind"], "infrastructure_retry")
            self.runtime.retry(task)
            cancelled = True
            run = self.store.claim(self.project, config)
            self.runtime.process(run)
        self.assertEqual(self.store.one("SELECT state,infra_retries,cooldown_waits FROM tasks WHERE id=?", (task,)),
                         {"state": "cancelled", "infra_retries": 0, "cooldown_waits": 0})
        self.assertIsNone(self.store.claim(self.project, config))

    def test_due_scan_yields_to_an_existing_repair_backlog(self):
        self.runtime.configure({"sources": {"inspection": True, "issues": False}}, self.project)
        self.store.add_task(self.project, "goal", "repair", "Repair existing defect")
        self.runtime.schedule(self.project, self.runtime.config(self.project), now=100)
        task = self.store.one("SELECT * FROM tasks WHERE source='system_light'")
        self.assertEqual(task["priority"], 55)
        self.store.execute("UPDATE tasks SET state='completed' WHERE fingerprint='repair'")
        self.store.execute("UPDATE tasks SET state='completed' WHERE source='system_light'")
        self.store.execute("DELETE FROM schedules")
        self.runtime.schedule(self.project, self.runtime.config(self.project), now=200)
        self.assertEqual(self.store.query("SELECT * FROM tasks WHERE source='system_light' ORDER BY created")[-1]["priority"], 90)

    def test_readiness_separates_configuration_tool_tests_and_real_tasks(self):
        config = self.runtime.config(self.project)
        proof = config["models"]["planning"]
        provider = next(item for item in BUILTIN_PROVIDERS if item["id"] == proof["provider"])
        self.store.put_setting("task-proof-current:" + self.project, {"planning": {
            **proof, "signature": self.runtime.model_center.signature(provider),
            "at": time.time(), "base": git(self.repo, "rev-parse", "HEAD")}})
        result = readiness(self.runtime, self.runtime.project(self.project), config)
        evidence = {row["role"]: row for row in result["model_evidence"]}
        self.assertTrue(evidence["planning"]["configured"])
        self.assertTrue(evidence["planning"]["task_verified"])
        self.assertFalse(evidence["implementation"]["task_verified"])

        changed_provider = {**provider, "base_url": "https://changed.example.invalid"}
        self.store.put_setting("task-proof-current:" + self.project, {"planning": {
            **proof, "signature": self.runtime.model_center.signature(changed_provider),
            "at": time.time(), "base": git(self.repo, "rev-parse", "HEAD")}})
        evidence = {row["role"]: row for row in readiness(
            self.runtime, self.runtime.project(self.project), config)["model_evidence"]}
        self.assertFalse(evidence["planning"]["task_verified"])

    def drop_stage_rows(self, stage):
        """Simulate run-retention cleanup: the stage row is gone, settings remain."""
        self.store.execute("DELETE FROM stages WHERE stage=?", (stage,))

    def test_resume_reuses_sealed_planning_checkpoint_when_opted_in(self):
        self.runtime.configure({"recovery": {"reuse_sealed_checkpoints": True}}, self.project)
        task, run = self.interrupt("review")
        self.assertIsNotNone(self.store.setting("sealed-read-checkpoint:planning:" + self.project))
        self.drop_stage_rows("planning")
        second = self.resume(task)
        # 规划只读阶段由封存检查点提供结果，模型不再被重新调用。
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("planning"), 1)
        events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
        reused = [json.loads(row["data"]) for row in events if row["kind"] == "stage_reused"]
        self.assertIn("planning:" + self.project, [item.get("checkpoint") for item in reused])
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")

    def test_resume_without_opt_in_reruns_planning_instead_of_reusing_checkpoint(self):
        task, run = self.interrupt("review")
        self.assertIsNone(self.store.setting("sealed-read-checkpoint:planning:" + self.project))
        self.drop_stage_rows("planning")
        second = self.resume(task)
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("planning"), 2)
        events = self.store.query("SELECT kind,data FROM events WHERE run=? ORDER BY seq", (second["id"],))
        reused = [json.loads(row["data"]) for row in events if row["kind"] == "stage_reused"]
        self.assertNotIn("checkpoint", {key for item in reused for key in item})



class EvidenceContractTest(unittest.TestCase):
    def test_behavior_configuration_and_ui_changes_use_test_first_unless_high_risk(self):
        for kind in ["behavior", "configuration", "ui"]:
            with self.subTest(kind=kind):
                self.assertTrue(_uses_test_first(kind, "low"))
                self.assertFalse(_uses_test_first(kind, "high"))
        for kind in ["performance", "documentation", "refactor"]:
            with self.subTest(kind=kind):
                self.assertFalse(_uses_test_first(kind, "low"))

    def results(self, before, after, **extras):
        return {"acceptance_baseline": [{"passed": before, "error": "", "exit_code": 0 if before else 1, "stderr": "AssertionError", **extras}],
                "acceptance_candidate": [{"passed": after}]}

    def test_documentation_paths_are_explicit_and_mixed_source_is_not_documentation(self):
        from adaptive_rsi.workflow import documentation_only
        self.assertTrue(documentation_only(["docs/guide.txt", "docs/image.svg", "README.md",
                                            "CHANGELOG.en.md", "LICENSE", "LICENSE.txt", "README"]))
        self.assertFalse(documentation_only([]))
        self.assertFalse(documentation_only(["calculator.py"]))
        self.assertFalse(documentation_only(["docs/guide.md", "calculator.py"]))
        self.assertFalse(documentation_only(["docs/../calculator.py"]))
        self.assertFalse(documentation_only(["/docs/guide.md"]))
        self.assertFalse(documentation_only(["docs\\calculator.py"]))
        for path in ["docs/calculator.py", "docs/build.js", "docs/config.toml", "README.py", "docs/Makefile"]:
            with self.subTest(path=path):
                self.assertFalse(documentation_only([path]))

    def test_documentation_boundary_sees_rename_source_paths(self):
        from adaptive_rsi.pipeline import _touched_paths
        from adaptive_rsi.workflow import documentation_only
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            (repo / "calculator.py").write_text("VALUE = 1\n")
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
            (repo / "docs").mkdir()
            git(repo, "mv", "calculator.py", "docs/calculator.py")
            touched = _touched_paths(repo)
            self.assertIn("calculator.py", touched)
            self.assertIn("docs/calculator.py", touched)
            self.assertFalse(documentation_only(touched))

    def test_review_identity_excludes_timing_but_keeps_full_result_identity(self):
        from adaptive_rsi.pipeline import _review_key
        config = merge(DEFAULTS, {})
        task = {"title": "Fix addition", "body": "", "source": "goal", "evidence": "[]", "acceptance": "[]"}
        run = {"id": "review-run", "config": json.dumps(config)}
        plan = {"scope": ["calculator.py"]}
        def evaluation(seconds, executed):
            return {"decision": "pass", "reason": "Checks passed", "harness_hash": "harness",
                    "execution_environment": {"build": "build", "backend": "seatbelt"},
                    "host_tools": {"python3": {"state": "available", "version": "3.14.0",
                                               "binary_sha256": "binary"}},
                    "checks": {"candidate": [{
                        "name": "tests", "argv": ["python3", "-m", "unittest"], "cwd": ".",
                        "passed": True, "exit_code": 0, "error": None, "seconds": seconds,
                        "test_summary": {"format": "pytest_cli", "executed": 1},
                        "test_identities": {"state": "reported", "executed": executed, "skipped": []},
                        "artifacts": {"junit.xml": {"state": "collected", "bytes": 10,
                                                    "sha256": "artifact"}}}]}}
        first = _review_key(run, task, "base", [], config, plan,
                            evaluation(0.1, ["tests.test_add"]), "summary", "diff")
        second = _review_key(run, task, "base", [], config, plan,
                             evaluation(9.9, ["tests.test_add"]), "summary", "diff")
        self.assertEqual(first, second)
        changed_tests = _review_key(run, task, "base", [], config, plan,
                                    evaluation(0.1, ["tests.test_add", "tests.test_other"]),
                                    "summary", "diff")
        self.assertNotEqual(first, changed_tests)
        changed_patch = _review_key(run, task, "base", [], config, plan,
                                    evaluation(0.1, ["tests.test_add"]), "summary", "different")
        self.assertNotEqual(first, changed_patch)
        diagnostic = evaluation(0.1, ["tests.test_add"])
        diagnostic["checks"]["candidate"][0]["stderr"] = "new diagnostic"
        self.assertNotEqual(first, _review_key(run, task, "base", [], config, plan,
                                             diagnostic, "summary", "diff"))

    def test_rejected_review_cache_is_not_reusable(self):
        from adaptive_rsi.pipeline import _approved_review
        self.assertFalse(_approved_review(None))
        self.assertFalse(_approved_review({"decision": "fail"}))
        self.assertFalse(_approved_review({"decision": "insufficient_evidence"}))
        self.assertTrue(_approved_review({"decision": "pass"}))

    def test_no_gain_and_environment_failure_are_not_improvements(self):
        self.assertEqual(improvement(self.results(True, True), {})["decision"], "not_requested")
        acceptance = {"change_kind": "behavior"}
        self.assertEqual(improvement(self.results(True, True), acceptance)["decision"], "insufficient_evidence")
        self.assertEqual(improvement(self.results(False, True), acceptance)["decision"], "pass")
        self.assertEqual(improvement(self.results(False, True, stderr="ModuleNotFoundError"), acceptance)["decision"], "insufficient_evidence")
        self.assertEqual(improvement(self.results(True, True), {"change_kind": "refactor"})["decision"], "pass")

    def test_test_first_requires_a_real_isolated_test_exit_status_pair(self):
        before = {"passed": False, "empty_tests": False, "error": None, "exit_code": 1,
                  "stderr": "AssertionError", "name": "isolated regression: project tests",
                  "argv": ["python3", "-m", "unittest", "tests.test_behavior"], "cwd": "."}
        after = {**before, "passed": True, "exit_code": 0, "stderr": ""}
        contract = {"mode": "test_first", "change_kind": "behavior",
                    "regression_test_files": ["tests/test_behavior.py"]}
        focused = {"test_first_baseline": [before], "test_first_candidate": [after]}
        self.assertEqual(improvement(focused, contract)["decision"], "pass")
        self.assertEqual(improvement(focused, {**contract, "regression_test_files": []})["decision"],
                         "insufficient_evidence")
        unisolated = {"baseline": [{**before, "name": "project tests", "stderr":
                                    "FAIL: test_behavior (tests.test_behavior.BehaviorTests.test_behavior)"}],
                      "candidate": [{**after, "name": "project tests"}]}
        self.assertEqual(improvement(unisolated, contract)["decision"], "insufficient_evidence")
        mismatched = {"test_first_baseline": [before], "test_first_candidate": [{**after, "argv": ["pytest", "-q"]}]}
        self.assertEqual(improvement(mismatched, contract)["decision"], "insufficient_evidence")
        spoofed_success = {"test_first_baseline": [{**before, "exit_code": 0, "stderr": "FAIL: fake"}],
                           "test_first_candidate": [after]}
        self.assertEqual(improvement(spoofed_success, contract)["decision"], "insufficient_evidence")
        environment_error = {"test_first_baseline": [{**before, "stderr": "ModuleNotFoundError: pytest"}],
                             "test_first_candidate": [after]}
        self.assertEqual(improvement(environment_error, contract)["decision"], "insufficient_evidence")

    def test_isolated_test_check_builds_targeted_commands_only_for_supported_runners(self):
        root = Path("/project")
        self.assertEqual(_isolated_test_check(
            [{"name": "unit", "cwd": ".", "argv": ["python3", "-m", "unittest", "discover", "-s", "tests"]}],
            root, "tests/test_new.py")["argv"],
            ["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "tests", "-p", "test_new.py"])
        self.assertEqual(_isolated_test_check(
            [{"name": "node", "cwd": ".", "argv": ["node", "--test"]}],
            root, "tests/new.test.js")["argv"], ["node", "--test", "tests/new.test.js"])
        self.assertEqual(_isolated_test_check(
            [{"name": "node", "cwd": ".", "argv": ["node", "--test", "--require", "./preload.cjs", "tests"]}],
            root, "tests/new.test.js")["argv"],
            ["node", "--test", "--require", "./preload.cjs", "tests/new.test.js"])
        self.assertTrue(supports_test_first([{"name": "node", "argv": ["node", "--test", "--require", "./preload.cjs"]}]))
        self.assertFalse(supports_test_first([{"name": "node", "argv": ["node", "--test", "--test-name-pattern", "legacy"]}]))
        self.assertTrue(supports_test_first([{"name": "unit", "argv": ["python3", "-m", "unittest",
                                                                            "discover", "-s", "tests"]}]))
        self.assertFalse(supports_test_first([{"name": "unit", "argv": ["python3", "-m", "unittest",
                                                                             "discover", "--unknown"]}]))
        module_check = _isolated_test_check(
            [{"name": "backend", "cwd": "backend", "argv": ["python3", "-m", "pytest", "tests"]},
             {"name": "frontend", "cwd": "frontend", "argv": ["python3", "-m", "pytest", "tests"]}],
            root, "frontend/tests/test_new.py")
        self.assertEqual((module_check["cwd"], module_check["argv"]),
                         ("frontend", ["python3", "-m", "pytest", "tests/test_new.py"]))
        self.assertEqual(_isolated_test_check(
            [{"name": "python", "cwd": "backend", "argv": ["python3", "-m", "pytest", "tests"]},
             {"name": "frontend", "cwd": ".", "argv": ["node", "--test"]}],
            root, "frontend/tests/new.test.js")["argv"],
            ["node", "--test", "frontend/tests/new.test.js"])
        self.assertEqual(_isolated_test_check(
            [{"name": "go", "cwd": ".", "argv": ["go", "test", "./..."]}],
            root, "pkg/new_test.go", ["TestNew"])["argv"],
            ["go", "test", "-run", "^(TestNew)$", "./pkg"])
        self.assertEqual(_isolated_test_check(
            [{"name": "go", "cwd": ".", "argv": ["go", "test", "-tags", "integration", "./..."]}],
            root, "pkg/new_test.go", ["TestNew"])["argv"],
            ["go", "test", "-tags", "integration", "-run", "^(TestNew)$", "./pkg"])
        self.assertIsNone(_isolated_test_check(
            [{"name": "go", "cwd": ".", "argv": ["go", "test", "-unknown", "value", "./..."]}],
            root, "pkg/new_test.go", ["TestNew"]))
        for argv in [["go", "test", "-exec", "true"], ["go", "test", "-test.run=^Legacy$"],
                     ["go", "test", "-c"], ["go", "test", "-list", "."],
                     ["go", "test", "-unknown=value"], ["go", "test", "-skip", "^TestNew$"],
                     ["go", "test", "-skip=^TestNew$"], ["go", "test", "-count", "0"],
                     ["go", "test", "-count=0"], ["go", "test", "-short"]]:
            with self.subTest(argv=argv):
                self.assertFalse(supports_test_first([{"name": "go", "argv": argv}]))
        self.assertEqual(_isolated_test_check(
            [{"name": "phpunit", "cwd": ".", "argv": ["vendor/bin/phpunit", "tests"]}],
            root, "tests/NewTest.php")["argv"], ["vendor/bin/phpunit", "tests/NewTest.php"])

    def test_cargo_workspace_checks_fall_back_to_sealed_acceptance(self):
        for argv in [["cargo", "test", "--workspace"], ["cargo", "test", "--package", "calc"]]:
            with self.subTest(argv=argv):
                self.assertFalse(supports_test_first([{"name": "cargo", "argv": argv}]))

    def test_freeze_harness_restores_or_removes_cargo_runner_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            baseline = root / "baseline"
            target = root / "target"
            (baseline / ".cargo").mkdir(parents=True)
            (target / ".cargo").mkdir(parents=True)
            (baseline / ".cargo/config.toml").write_text('[target.x86_64-unknown-linux-gnu]\nrunner = "real"\n')
            (target / ".cargo/config.toml").write_text('[target.x86_64-unknown-linux-gnu]\nrunner = "true"\n')
            freeze_harness(baseline, target)
            self.assertEqual((target / ".cargo/config.toml").read_text(),
                             (baseline / ".cargo/config.toml").read_text())
            nested_config = Path("crates/calc/.cargo/config.toml")
            (baseline / nested_config).parent.mkdir(parents=True)
            (target / nested_config).parent.mkdir(parents=True)
            (baseline / nested_config).write_text('[target.x86_64-unknown-linux-gnu]\nrunner = "real"\n')
            (target / nested_config).write_text('[target.x86_64-unknown-linux-gnu]\nrunner = "true"\n')
            freeze_harness(baseline, target)
            self.assertEqual((target / nested_config).read_text(), (baseline / nested_config).read_text())
            baseline_without_config = root / "baseline-without-config"
            target_with_added_config = root / "target-with-added-config"
            baseline_without_config.mkdir()
            nested_added_config = target_with_added_config / nested_config
            nested_added_config.parent.mkdir(parents=True)
            nested_added_config.write_text('runner = "true"\n')
            freeze_harness(baseline_without_config, target_with_added_config)
            self.assertFalse(nested_added_config.exists())

    def test_test_first_runner_support_is_fail_closed_for_unrecognised_npm_script(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            check = {"cwd": ".", "argv": ["npm", "test"]}
            package = root / "package.json"
            package.write_text('{"scripts":{"test":"custom-runner"}}')
            self.assertFalse(supports_test_first([check], root))
            self.assertIsNone(_isolated_test_check([check], root, "tests/new.test.ts"))
            package.write_text('{"scripts":{"test":"vitest run tests"}}')
            self.assertFalse(supports_test_first([check], root))
            self.assertIsNone(_isolated_test_check([check], root, "tests/new.test.ts"))
            package.write_text('{"scripts":{"test":"vitest run"}}')
            self.assertTrue(supports_test_first([{"cwd": ".", "argv": ["npm", "test"]}], root))
            self.assertEqual(_isolated_test_check([check], root, "tests/new.test.ts")["argv"],
                             ["npm", "exec", "--", "vitest", "run", "tests/new.test.ts"])

    def test_unittest_discovery_isolates_one_file_without_losing_helper_imports(self):
        import subprocess

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tests = root / "tests"
            tests.mkdir()
            (tests / "helpers.py").write_text("VALUE = 42\n")
            (tests / "test_new.py").write_text(
                "import unittest\nimport helpers\n"
                "class RegressionTest(unittest.TestCase):\n"
                "    def test_import_context(self):\n"
                "        self.assertEqual(helpers.VALUE, 42)\n")
            checks = [{"name": "unit", "cwd": ".", "argv": ["python3", "-m", "unittest", "discover", "-s", "tests"]}]
            isolated = _isolated_test_check(checks, root, "tests/test_new.py")
            self.assertEqual(isolated["argv"], ["python3", "-m", "unittest", "discover", "-s", "tests",
                                                "-t", "tests", "-p", "test_new.py"])
            result = subprocess.run(isolated["argv"], cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_change_kind_keeps_docs_and_performance_contracts_distinct(self):
        self.assertEqual(change_kind({"title": "Fix slow query", "body": "Optimize latency"}), "performance")
        self.assertEqual(change_kind({"title": "Update guide"}, {"change_kind": "documentation"}),
                         "documentation")

    def test_tiny_or_unrepeated_experiments_cannot_promote(self):
        def trials(count, repetitions):
            return [{"case": str(i), "source": "real", "split": "validation" if i % 2 else "holdout", "repetition": r,
                     "stable": {"pass": False, "tokens": 100, "seconds": 1},
                     "candidate": {"pass": True, "tokens": 100, "seconds": 1}}
                    for i in range(count) for r in range(repetitions)]
        self.assertEqual(Evolution.decide(trials(2, 10), merge(DEFAULTS, {"evolution": {"repeats": 10}}))["decision"], "insufficient_evidence")
        self.assertEqual(Evolution.decide(trials(6, 1), DEFAULTS)["decision"], "insufficient_evidence")
        self.assertEqual(Evolution.decide(trials(6, 2), DEFAULTS)["decision"], "pass")
        regressed = trials(6, 2)
        regressed[0]["stable"]["pass"] = True
        regressed[0]["candidate"]["pass"] = False
        self.assertEqual(Evolution.decide(regressed, DEFAULTS)["decision"], "fail")

    def test_failure_codes_and_value_ordering_are_explicit(self):
        self.assertEqual(failure(RuntimeError("Model call budget exhausted"))["code"], "budget")
        self.assertEqual(failure(RuntimeError("Provider HTTP 503"))["action"], "retry_later")
        self.assertEqual(failure(RuntimeError("opencode_incompatible_2.1.3"))["code"], "environment")
        high = {"impact": "high", "effort": "low", "confidence": "high"}
        low = {"impact": "low", "effort": "high", "confidence": "low"}
        self.assertGreater(value_priority(high, "low"), value_priority(low, "high"))

    def test_high_risk_second_review_covers_manifests_and_core_paths(self):
        high_risk = {"risk": "high"}
        passing_review = {"decision": "pass", "assessments": [{"decision": "pass"}]}
        insufficient_review = {"decision": "insufficient_evidence", "assessments": []}
        self.assertFalse(risk_review_required(high_risk, passing_review, ["calculator.py"], "return a + b"))
        for path in ["adaptive_rsi/auth.py", "pyproject.toml", "setup.py", "setup.cfg", "requirements.in",
                     "adaptive_rsi/pipeline.py", "adaptive_rsi/evaluator.py", ".cargo/config.toml",
                     ".github/workflows/release.yml"]:
            with self.subTest(path=path):
                self.assertTrue(risk_review_required(high_risk, passing_review, [path], ""))
        self.assertTrue(risk_review_required(high_risk, insufficient_review))
        self.assertFalse(risk_review_required({"risk": "low"}, insufficient_review))
