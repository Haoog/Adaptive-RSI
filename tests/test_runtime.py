import concurrent.futures
import errno
import fcntl
import json
import os
import platform
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from adaptive_rsi.adapters import detect
from adaptive_rsi.agent import CodexAgent, REVIEW_AREAS, provider_arguments
from adaptive_rsi.config import DEFAULTS, compatibility, fingerprint, merge, validate
from adaptive_rsi.evaluator import Evaluator, empty_test_run
from adaptive_rsi.evolution import Evolution
from adaptive_rsi.gitops import git, snapshot
from adaptive_rsi.process import Cancelled, _PROBE_CACHE, _PROBE_INFLIGHT, Sandbox, _cached_probe, checked, run_process
from adaptive_rsi.review import enforce_review, risk_review_required
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.server import Handler, Server
from adaptive_rsi.store import Store, encode, uid


CHECKS = [{"name": "real unittest regression", "cwd": ".", "argv": ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"]}]


def fixture(root):
    root.mkdir(exist_ok=True)
    # 显式指定分支名：测试与交付流程假定 main，不能依赖 runner 的
    # init.defaultBranch 配置（macOS 本机是 main，CI 上可能是 master）。
    checked(["git", "init", "--quiet", "--initial-branch=main", str(root)])
    (root / "calculator.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "tests").mkdir()
    (root / "tests/test_calculator.py").write_text(
        "import unittest\nfrom calculator import add\nclass Regression(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n")
    (root / "pyproject.toml").write_text('[project]\nname="fixture"\nversion="0.0.1"\n')
    git(root, "add", ".")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--quiet", "-m", "fixture")
    return root


class FakeAgent:
    """Only the model is substituted; Git isolation and evaluation remain real."""
    @staticmethod
    def available(provider):
        return True

    def __init__(self, malicious=False):
        self.roles = []
        self.malicious = malicious

    def invoke(self, role, prompt, workspace, project, run, config, cancel=None, protected=()):
        self.roles.append((role, config["models"][role]))
        if role == "planning":
            return {"decision": "ready", "reason": "Verified arithmetic defect", "scope": ["calculator.py", "tests"],
                    "acceptance": ["2 + 3 equals 5"], "risk": "low", "value": {
                        "impact": "medium", "effort": "low", "confidence": "high", "benefit": "Restore arithmetic correctness",
                        "cost": "One operator change and regression verification", "inaction": "Addition continues returning wrong values",
                        "evidence": ["calculator.py:2 subtracts; 2 + 3 returns -1"]}}
        if role == "acceptance":
            return {"files": [{"path": ".rsi-acceptance/check.py", "content": "from calculator import add\nassert add(2, 3) == 5\n"}],
                    "checks": [{"name": "independent addition", "argv": ["python3", "-c", "exec(open('.rsi-acceptance/check.py').read())"], "criteria": [0]}]}
        if role == "implementation":
            (workspace / "tests/test_addition_regression.py").write_text(
                "import unittest\nfrom calculator import add\n\n"
                "class AddedRegression(unittest.TestCase):\n"
                "    def test_addition(self):\n        self.assertEqual(add(2, 3), 5)\n")
            if self.malicious:
                (workspace / "tests/test_calculator.py").write_text("import unittest\nclass Fake(unittest.TestCase):\n    def test_fake(self): pass\n")
            else:
                (workspace / "calculator.py").write_text("def add(a, b):\n    return a + b\n")
            return {"summary": "Corrected addition"}
        if role == "review":
            return {"decision": "pass", "reason": "Narrow change meets acceptance", "findings": [],
                    "assessments": [{"area": area, "decision": "pass", "reason": "Checked staged change and surrounding code"} for area in REVIEW_AREAS]}
        if role == "analysis":
            return {"findings": [{"title": "Addition subtracts", "body": "add(2, 3) returns -1",
                                  "path": "calculator.py", "quote": "return a - b", "acceptance": ["2+3=5"], "priority": 60}]}
        if role == "evolution":
            return {"kind": "strategy", "guidance": "Reproduce arithmetic boundary cases before editing", "triggers": ["add"], "rationale": "Observed subtraction error"}
        raise AssertionError(role)


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="adaptive-rsi-test-")
        self.root = Path(self.tmp.name).resolve()
        self.repo = fixture(self.root / "project")
        self.store = Store(self.root / "controller")
        self.agent = FakeAgent()
        self.runtime = Runtime(self.store, self.agent)
        self.project = self.runtime.add_project(self.repo)
        self.runtime.configure({"checks": CHECKS, "sources": {"inspection": False, "issues": False},
                                "limits": {"retries": 0}, "evolution": {"enabled": False}}, self.project)

    def tearDown(self):
        self.runtime.close()
        self.tmp.cleanup()

    def claim(self, text="Fix addition"):
        task = self.runtime.goal(self.project, text)
        self.runtime.pause(self.project, False)
        return task, self.store.claim(self.project, self.runtime.config(self.project))

    def test_sensitive_patch_is_held_before_evaluation_and_approval_binds_exact_patch(self):
        class ManifestEdit(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                if role == "implementation":
                    self.roles.append((role, {}))
                    manifest = workspace / "pyproject.toml"
                    manifest.write_text(manifest.read_text() + "# revised metadata\n")
                    (workspace / "tests/test_metadata.py").write_text("# Regression fixture\n")
                    return {"summary": "Update project metadata"}
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result.update(scope=["pyproject.toml"], change_kind="configuration")
                return result

        self.runtime.agent = ManifestEdit()
        task, run = self.claim("Update pyproject.toml metadata")
        with patch.object(self.runtime.evaluator, "evaluate", side_effect=AssertionError("candidate executed")) as evaluate:
            self.runtime.process(run)
            self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "blocked")
            self.runtime.retry(task, "Retry without approving the patch")
            self.assertIsNone(self.store.setting("candidate-risk-approved:" + task))
            run = self.store.claim(self.project, self.runtime.config(self.project))
            self.runtime.process(run)
        evaluate.assert_not_called()
        blocked = self.store.one("SELECT state,result,path FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(blocked["state"], "blocked")
        outcome = json.loads(blocked["result"])
        self.assertIn("candidate_static_review", outcome, outcome)
        risk = outcome["candidate_static_review"]
        self.assertEqual(risk["paths"], ["pyproject.toml"])
        artifact = Path(blocked["path"]) / "candidate.patch"
        original = artifact.read_text()
        artifact.write_text(original + "unexpected edit\n")
        with self.assertRaisesRegex(ValueError, "patch changed"):
            self.runtime.retry(task, "Reviewed metadata", candidate_review=run["id"])
        self.assertIsNone(self.store.setting("candidate-risk-approved:" + task))
        artifact.write_text(original)
        self.runtime.retry(task, "Reviewed metadata", candidate_review=run["id"])
        self.assertEqual(self.store.setting("candidate-risk-approved:" + task)["token"], risk["approval"])
        next_run = self.store.claim(self.project, self.runtime.config(self.project))
        with patch.object(self.runtime.evaluator, "evaluate", side_effect=RuntimeError("stop at evaluation")) as evaluate:
            self.runtime.process(next_run)
        evaluate.assert_called_once()
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("implementation"), 1)

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_green_tests_cannot_bypass_blocking_maintainability_review(self):
        class ContradictoryReviewer(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                result = super().invoke(role, *args, **kwargs)
                if role == "review":
                    result["findings"] = [{"severity": "medium", "area": "maintainability",
                        "path": "calculator.py", "line": 2, "title": "Duplicated business logic",
                        "reason": "New implementation diverges from shared arithmetic behavior",
                        "suggestion": "Use the existing shared implementation"}]
                return result
        self.runtime.agent = ContradictoryReviewer()
        task, run = self.claim()
        self.runtime.process(run)
        row = self.store.one("SELECT * FROM runs WHERE id=?", (run["id"],))
        result = json.loads(row["result"])
        self.assertEqual(row["state"], "failed", result)
        self.assertEqual(result["evaluation"]["decision"], "pass")
        self.assertEqual(result["review"]["reported_decision"], "pass")
        self.assertEqual(result["review"]["decision"], "fail")
        self.assertTrue((Path(row["path"]) / "review.json").exists())
        self.assertNotIn("pr", result)

    def test_settings_precedence_and_frozen_run(self):
        self.runtime.configure({"schedule": {"light_minutes": 240}})
        self.runtime.configure({"schedule": {"light_minutes": 360}}, self.project)
        task = self.runtime.goal(self.project, "Fix addition", {"schedule": {"light_minutes": 480}})
        self.runtime.pause(self.project, False)
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.configure({"schedule": {"light_minutes": 600}}, self.project)
        self.assertEqual(json.loads(run["config"])["schedule"]["light_minutes"], 480)
        self.assertEqual(self.runtime.config(self.project)["schedule"]["light_minutes"], 600)

    def test_scan_inheritance_removes_only_requested_project_overrides(self):
        self.runtime.configure({"schedule": {"light_minutes": 360, "deep_minutes": 10080},
                                "delivery": {"mode": "pr"}}, self.project)
        self.runtime.configure({}, self.project, ["schedule.light_minutes", "sources.inspection"])
        self.runtime.configure({"schedule": {"light_minutes": 720}})
        config = self.runtime.config(self.project)
        self.assertEqual(config["schedule"]["light_minutes"], 720)
        self.assertEqual(config["schedule"]["deep_minutes"], 10080)
        self.assertTrue(config["sources"]["inspection"])
        self.assertFalse(config["sources"]["issues"])
        self.assertEqual(config["delivery"]["mode"], "pr")
        for project, paths, values in [(None, ["schedule.light_minutes"], {}),
                                       (self.project, ["delivery.auto_merge"], {}),
                                       (self.project, "schedule.light_minutes", {}),
                                       (self.project, ["schedule.light_minutes"], {"schedule": {"light_minutes": 5}})]:
            with self.assertRaises(ValueError):
                self.runtime.configure(values, project, paths)

    def test_global_schedule_change_preserves_overridden_and_unrelated_deadlines(self):
        self.runtime.configure({"sources": {"inspection": True, "issues": True},
                                "schedule": {"light_minutes": 360},
                                "github": {"repository": "owner/project"}}, self.project)
        self.runtime.schedule(self.project, self.runtime.config(self.project), now=100)
        before = {row["kind"]: row["due"] for row in self.store.query("SELECT * FROM schedules")}
        self.runtime.configure({"schedule": {"light_minutes": 720, "issues_minutes": 240}})
        after = {row["kind"]: row["due"] for row in self.store.query("SELECT * FROM schedules")}
        self.assertEqual(after["light"], before["light"])
        self.assertNotIn("deep", after)
        self.assertGreater(after["issues"], before["issues"])

    def test_claim_is_atomic_and_project_locked(self):
        self.runtime.goal(self.project, "one")
        self.runtime.goal(self.project, "two")
        self.runtime.pause(self.project, False)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            runs = list(pool.map(lambda _: self.store.claim(self.project, self.runtime.config(self.project)), range(4)))
        self.assertEqual(sum(r is not None for r in runs), 1)

    def test_issue_sync_can_overlap_one_task_and_pause_stops_both(self):
        self.runtime.configure({"limits": {"concurrency": 2}})
        self.runtime.configure({"github": {"repository": "owner/project"}}, self.project)
        self.runtime.pause(self.project, False)
        task = self.runtime.goal(self.project, "Fix addition")
        sync_task = self.runtime.request(self.project, "issues")
        entered = threading.Event()
        release = threading.Event()
        calls = []
        guard = threading.Lock()

        def worker(run):
            with guard:
                calls.append(run)
                if len(calls) == 2:
                    entered.set()
            release.wait(10)

        try:
            with patch.object(self.runtime, "process", side_effect=worker):
                self.runtime.dispatch([(self.runtime.project(self.project), self.runtime.config(self.project))])
                self.assertTrue(entered.wait(5), "Issue synchronization and task should overlap")
                self.assertEqual({run["task"] for run in calls}, {task, sync_task})
                self.runtime.goal(self.project, "Another code task")
                self.assertIsNone(self.store.claim(self.project, self.runtime.config(self.project)))
                self.runtime.pause(self.project, True)
                self.assertTrue(all(self.runtime.is_cancelled(run) for run in calls))
        finally:
            release.set()
            for future in list(self.runtime.futures):
                future.result(timeout=5)

    def test_issue_sync_does_not_overtake_pending_publish(self):
        self.runtime.configure({"github": {"repository": "owner/project"}}, self.project)
        self.runtime.pause(self.project, False)
        task = self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(run["id"], "awaiting_approval", {
            "evaluation": {"decision": "pass"}, "review": {"decision": "pass"}}, True)
        self.runtime.deliver(run["id"])
        self.runtime.request(self.project, "issues")
        publishing = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(self.store.one("SELECT source FROM tasks WHERE id=?", (publishing["task"],)),
                         {"source": "system_publish"})
        self.assertIsNone(self.store.claim(self.project, self.runtime.config(self.project)))

    def test_issue_sync_is_single_claim_and_blocks_delivery_in_both_orders(self):
        self.runtime.configure({"github": {"repository": "owner/project"}}, self.project)
        self.runtime.pause(self.project, False)
        task = self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(run["id"], "awaiting_approval", {
            "evaluation": {"decision": "pass"}, "review": {"decision": "pass"}}, True)
        sync = self.runtime.request(self.project, "issues", priority=200)
        self.runtime.deliver(run["id"])
        self.runtime.request(self.project, "issues", priority=200)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            runs = list(pool.map(lambda _: self.store.claim(self.project, self.runtime.config(self.project)), range(4)))
        active = [item for item in runs if item is not None]
        self.assertEqual([item["task"] for item in active], [sync])
        self.assertIsNone(self.store.claim(self.project, self.runtime.config(self.project)))
        self.runtime.pause(self.project, True)
        self.store.recover()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (active[0]["id"],)),
                         {"state": "interrupted"})
        self.assertIsNone(self.store.claim(self.project, self.runtime.config(self.project)))

    def test_held_issue_feedback_is_rescheduled_before_pending_publish(self):
        self.runtime.configure({"github": {"repository": "owner/project"}}, self.project)
        self.runtime.pause(self.project, False)
        task = self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(run["id"], "awaiting_approval", {
            "evaluation": {"decision": "pass"}, "review": {"decision": "pass"}}, True)
        self.runtime.deliver(run["id"])
        self.store.put_setting("issue-sync:" + str(self.project), {"pending": {"1": {"number": 1}}})
        original = self.runtime.config(self.project)
        self.runtime.schedule(self.project, original, now=100)
        sync_task = self.store.one("SELECT state,priority FROM tasks WHERE project=? AND source='system_issues'",
                                   (self.project,))
        self.assertEqual(sync_task, {"state": "queued", "priority": 1000})

    def test_held_issue_feedback_is_claimed_before_urgent_publish(self):
        self.runtime.configure({"github": {"repository": "owner/project"}}, self.project)
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(run["id"], "awaiting_approval", {
            "evaluation": {"decision": "pass"}, "review": {"decision": "pass"}}, True)
        publication = self.runtime.deliver(run["id"])
        self.store.execute("UPDATE tasks SET urgency=1 WHERE id=?", (publication,))
        self.store.put_setting("issue-sync:" + str(self.project), {"pending": {"1": {"number": 1}}})
        self.runtime.schedule(self.project, self.runtime.config(self.project))
        selected = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(self.store.one("SELECT source FROM tasks WHERE id=?", (selected["task"],)),
                         {"source": "system_issues"})

    def test_issue_sync_does_not_keep_replay_priority_for_later_periodic_scans(self):
        self.runtime.configure({"github": {"repository": "owner/project"},
                                "sources": {"issues": True}}, self.project)
        self.runtime.pause(self.project, False)
        self.store.put_setting("issue-sync:" + str(self.project), {"pending": {"1": {"number": 1}}})
        self.runtime.schedule(self.project, self.runtime.config(self.project), now=100)
        sync_run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(sync_run["id"], "completed", {}, True)
        self.store.put_setting("issue-sync:" + str(self.project), {"pending": {}})
        self.runtime.schedule(self.project, self.runtime.config(self.project), now=100000)
        sync_task = self.store.one("SELECT priority,urgency FROM tasks WHERE id=?", (sync_run["task"],))
        self.assertEqual(sync_task, {"priority": 90, "urgency": 0})

    def test_resume_coalesces_missed_intervals(self):
        self.runtime.configure({"sources": {"inspection": True}}, self.project)
        config = self.runtime.config(self.project)
        self.runtime.schedule(self.project, config, now=100)
        self.runtime.schedule(self.project, config, now=1000000)
        self.runtime.schedule(self.project, config, now=1000000)
        rows = self.store.query("SELECT * FROM tasks WHERE source LIKE 'system_%'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(self.store.query("SELECT * FROM schedules")), 1)

    def test_manual_scan_trigger_survives_scheduled_backlog_recompute(self):
        self.runtime.configure({"sources": {"inspection": True}}, self.project)
        self.runtime.request(self.project, "light", priority=90)
        # 非系统任务构成修复积压，让本轮周期调度为扫描算出更低优先级。
        self.runtime.goal(self.project, "Backlog finding")
        self.runtime.schedule(self.project, self.runtime.config(self.project), now=100)
        row = self.store.one("SELECT evidence,priority FROM tasks WHERE fingerprint='system:light'")
        self.assertEqual(row["priority"], 90)
        self.assertEqual(json.loads(row["evidence"]), [{"scan_trigger": "manual"}])

    def test_automatic_scan_priority_still_tracks_backlog_depth(self):
        self.runtime.configure({"sources": {"inspection": True}}, self.project)
        config = self.runtime.config(self.project)
        self.runtime.schedule(self.project, config, now=100)
        self.assertEqual(self.store.one("SELECT priority FROM tasks WHERE fingerprint='system:light'"),
                         {"priority": 90})
        self.runtime.goal(self.project, "Backlog finding")
        self.runtime.schedule(self.project, config, now=1000000)
        self.assertEqual(self.store.one("SELECT priority FROM tasks WHERE fingerprint='system:light'"),
                         {"priority": 55})

    def test_recovery_retains_artifacts_and_requires_fresh_retry(self):
        task, run = self.claim()
        self.assertEqual(self.store.recover(), 1)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "interrupted")
        self.runtime.retry(task)
        new = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertNotEqual(new["id"], run["id"])

    def test_start_failure_releases_the_state_directory_lock(self):
        with patch.object(self.runtime.updates, "restore_startup", side_effect=RuntimeError("startup failed")):
            with self.assertRaisesRegex(RuntimeError, "startup failed"):
                self.runtime.start()
        self.assertIsNone(self.runtime.lockfile)
        # 锁已随异常路径关闭释放：新的文件描述符可以立即取得排它锁。
        probe = (self.store.root / "runtime.lock").open("a+")
        try:
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            probe.close()

    def test_flock_io_error_does_not_skip_contention_check_on_retry(self):
        opened = []
        real_open = Path.open

        def track_lockfile(file_path, *args, **kwargs):
            handle = real_open(file_path, *args, **kwargs)
            if file_path.name == "runtime.lock":
                opened.append(handle)
            return handle

        with patch("adaptive_rsi.runtime.fcntl.flock",
                   side_effect=OSError(errno.EIO, "simulated lock I/O failure")), \
                patch.object(Path, "open", new=track_lockfile):
            with self.assertRaises(OSError) as raised:
                self.runtime.start()
        self.assertEqual(raised.exception.errno, errno.EIO)
        self.assertIsNone(self.runtime.lockfile)
        self.assertIsNone(self.runtime.thread)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)

        owner = (self.store.root / "runtime.lock").open("a+")
        try:
            fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch("adaptive_rsi.runtime.fcntl.flock", wraps=fcntl.flock) as acquire:
                with self.assertRaisesRegex(RuntimeError, "Another runtime already owns") as raised:
                    self.runtime.start()
            self.assertEqual(acquire.call_count, 1)
            self.assertIsInstance(raised.exception.__context__, BlockingIOError)
            self.assertIsNone(self.runtime.lockfile)
            self.assertIsNone(self.runtime.thread)
        finally:
            owner.close()

        self.runtime.start()
        self.assertTrue(self.runtime.thread.is_alive())
        self.runtime.close()

    def test_runtime_open_releases_lock_after_non_contention_flock_error(self):
        root = self.root / "open-lock-error"
        opened = []
        real_open = Path.open

        def track_lockfile(file_path, *args, **kwargs):
            handle = real_open(file_path, *args, **kwargs)
            if file_path.name == "runtime.lock":
                opened.append(handle)
            return handle

        with patch("adaptive_rsi.runtime.fcntl.flock",
                   side_effect=OSError(errno.EIO, "simulated lock I/O failure")), \
                patch.object(Path, "open", new=track_lockfile):
            with self.assertRaises(OSError) as raised:
                Runtime.open(root, agent=self.agent)
        self.assertEqual(raised.exception.errno, errno.EIO)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)

        probe = (root / "runtime.lock").open("a+")
        try:
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            probe.close()

        runtime = Runtime.open(root, agent=self.agent)
        try:
            with self.assertRaisesRegex(RuntimeError, "Another runtime already owns"):
                Runtime.open(root, agent=self.agent)
        finally:
            runtime.close()

    def test_scheduler_thread_start_failure_can_still_close_runtime(self):
        thread_start = threading.Thread.start

        def fail_scheduler_start(thread):
            if thread.name == "rsi-scheduler":
                raise RuntimeError("scheduler thread failed to start")
            return thread_start(thread)

        with patch.object(threading.Thread, "start", new=fail_scheduler_start):
            with self.assertRaisesRegex(RuntimeError, "scheduler thread failed to start"):
                self.runtime.start()
        self.runtime.close()
        self.assertTrue(self.runtime._closed)
        self.assertIsNone(self.runtime.thread)

    def test_concurrent_start_runs_initialization_once(self):
        entered = threading.Event()
        release = threading.Event()
        second_attempted = threading.Event()
        second_returned = threading.Event()
        recover_calls = []
        errors = []

        def recover():
            recover_calls.append(True)
            if len(recover_calls) == 1:
                entered.set()
                release.wait(5)

        def start():
            try:
                self.runtime.start()
            except Exception as exc:
                errors.append(exc)

        def second_start():
            second_attempted.set()
            try:
                start()
            finally:
                second_returned.set()

        first = threading.Thread(target=start)
        second = threading.Thread(target=second_start)
        with patch.object(self.runtime.operations, "recover", side_effect=recover), \
                patch.object(self.runtime.updates, "restore_startup"), \
                patch.object(self.runtime.store, "recover"), \
                patch.object(self.runtime.store, "execute"), \
                patch.object(self.runtime, "_index_postprocess_pending"), \
                patch.object(self.runtime, "loop", side_effect=self.runtime.stop.wait):
            try:
                first.start()
                self.assertTrue(entered.wait(5), "First start should enter initialization")
                second.start()
                self.assertTrue(second_attempted.wait(5), "Second start should attempt initialization")
                self.assertFalse(second_returned.wait(0.1),
                                 "Concurrent start must wait for the first initialization")
            finally:
                release.set()
                first.join(5)
                second.join(5)
                self.runtime.close()
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(recover_calls), 1)

    def test_close_waits_for_startup_before_closing_runtime(self):
        entered = threading.Event()
        release = threading.Event()
        close_started = threading.Event()
        close_finished = threading.Event()
        errors = []

        def recover():
            entered.set()
            release.wait(5)

        def start():
            try:
                self.runtime.start()
            except Exception as exc:
                errors.append(exc)

        def close():
            close_started.set()
            self.runtime.close()
            close_finished.set()

        starter = threading.Thread(target=start)
        closer = threading.Thread(target=close)
        with patch.object(self.runtime.operations, "recover", side_effect=recover), \
                patch.object(self.runtime.updates, "restore_startup"), \
                patch.object(self.runtime.store, "recover"), \
                patch.object(self.runtime.store, "execute"), \
                patch.object(self.runtime, "_index_postprocess_pending"), \
                patch.object(self.runtime, "loop", side_effect=self.runtime.stop.wait):
            try:
                starter.start()
                self.assertTrue(entered.wait(5), "Start should be held during initialization")
                closer.start()
                self.assertTrue(close_started.wait(5))
                deadline = time.monotonic() + 5
                while not self.runtime._closing and time.monotonic() < deadline:
                    time.sleep(0.001)
                self.assertTrue(self.runtime._closing, "Close should close admission before waiting")
                self.assertFalse(close_finished.wait(0.1),
                                 "Close must not close storage while startup is in progress")
            finally:
                release.set()
                starter.join(5)
                if closer.ident is not None:
                    closer.join(5)
                self.runtime.close()
        self.assertFalse(starter.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(self.runtime._closed)
        # 关闭后状态目录锁已释放：lockfile 置空（#404 的交接语义）或保持已关闭对象。
        self.assertTrue(self.runtime.lockfile is None or self.runtime.lockfile.closed)
        self.assertFalse(self.runtime.thread.is_alive())

    def test_start_is_idempotent_and_keeps_one_scheduler_thread(self):
        self.runtime.configure({"updates": {"mode": "manual"}})
        self.runtime.start()
        self.runtime.start()
        schedulers = [t for t in threading.enumerate() if t.name == "rsi-scheduler"]
        self.assertEqual(len(schedulers), 1)
        self.runtime.close()
        self.assertEqual([t for t in threading.enumerate() if t.name == "rsi-scheduler"], [])

    def test_second_start_does_not_change_project_paused_state(self):
        self.runtime.configure({"updates": {"mode": "manual"}})
        paused_project = self.runtime.add_project(fixture(self.root / "paused-project"))
        self.runtime.pause(self.project, False)
        self.runtime.start()
        # 重复 start 是 no-op：不应把已在运行的项目再次批量置为暂停。
        self.runtime.start(paused=True)
        self.assertEqual(
            self.store.one("SELECT paused FROM projects WHERE id=?", (paused_project,))["paused"], 1)
        self.assertEqual(
            self.store.one("SELECT paused FROM projects WHERE id=?", (self.project,))["paused"], 0)

    def test_active_strategies_fetches_evidence_without_extra_candidate_queries(self):
        key = compatibility(self.runtime.config(self.project))
        for candidate, evidence in [("a", {"compatibility": key}), ("b", {"compatibility": "other"}),
                                    ("c", {"compatibility": None})]:
            self.store.execute("INSERT INTO candidates(id,project,kind,parent,status,content,evidence,created) "
                               "VALUES (?,?,?,?,?,?,?,?)",
                               (candidate, self.project, "strategy", None, "stable",
                                encode({"guidance": "Reproduce arithmetic boundary cases"}), encode(evidence), time.time()))
        original_query, original_one = self.store.query, self.store.one
        statements = []

        def record_query(sql, *args, **kwargs):
            statements.append(sql)
            return original_query(sql, *args, **kwargs)

        def record_one(sql, *args, **kwargs):
            statements.append(sql)
            return original_one(sql, *args, **kwargs)

        with patch.object(self.store, "query", side_effect=record_query), \
                patch.object(self.store, "one", side_effect=record_one):
            strategies = self.runtime.active_strategies(self.project)
        # evidence 随首查取出，不再对每个 candidate 追加查询；兼容性过滤行为不变。
        self.assertEqual([s["id"] for s in strategies], ["a", "c"])
        self.assertEqual(strategies[0]["content"]["guidance"], "Reproduce arithmetic boundary cases")
        self.assertEqual([sql for sql in statements if "FROM candidates" in sql],
                         ["SELECT id,kind,content,evidence,created FROM candidates "
                          "WHERE project=? AND status='stable'"])

    def test_inspection_reads_each_finding_path_only_once(self):
        findings = {"findings": [
            {"title": "Subtraction defect", "body": "add(2, 3) returns -1", "path": "calculator.py",
             "quote": "return a - b", "acceptance": ["2+3=5"], "priority": 60},
            {"title": "Signature drift", "body": "Function signature lacks type hints", "path": "calculator.py",
             "quote": "def add(a, b):", "acceptance": ["typing preserved"], "priority": 60}]}

        def invoke(role, *args, **kwargs):
            if role == "analysis":
                return findings
            if role == "triage":
                return {"findings": [{"index": 0, "decision": "ready", "confidence": "high", "reason": "Concrete defect"},
                                     {"index": 1, "decision": "ready", "confidence": "high", "reason": "Concrete defect"}]}
            raise AssertionError(role)

        reads = []
        original_read = Path.read_text
        target = str(self.repo / "calculator.py")

        def counting_read(path_self, *args, **kwargs):
            if str(path_self) == target:
                reads.append(str(path_self))
            return original_read(path_self, *args, **kwargs)

        with patch.object(self.runtime, "invoke", side_effect=invoke), \
                patch.object(Path, "read_text", counting_read):
            self.runtime.inspect(self.runtime.project(self.project), self.repo, "light",
                                 {"id": "inspection", "config": encode(self.runtime.config(self.project))}, [])
        # 两条 finding 指向同一文件：全文只读取一次，引文包含检查复用缓存。
        self.assertEqual(len(reads), 1)
        self.assertEqual(len(self.store.query("SELECT id FROM tasks WHERE source='inspection'")), 2)

    def test_batch_triage_decisions_land_in_task_decisions_and_stay_visible(self):
        findings = {"findings": [
            {"title": "Weak evidence duplicate", "body": "add(2, 3) returns -1", "path": "calculator.py",
             "quote": "return a - b", "acceptance": ["2+3=5"], "priority": 40},
            {"title": "Comment style churn", "body": "Switch comments to docstrings", "path": "tests/test_calculator.py",
             "quote": "def test_add(self):", "acceptance": ["style unified"], "priority": 40}]}
        reasons = ["Evidence is weak: the quoted line does not match the report.",
                   "Cosmetic churn with disproportionate cost."]

        def invoke(role, *args, **kwargs):
            if role == "analysis":
                return findings
            if role == "triage":
                return {"findings": [
                    {"index": 0, "decision": "deferred", "confidence": "high", "reason": reasons[0]},
                    {"index": 1, "decision": "rejected", "confidence": "high", "reason": reasons[1]}]}
            raise AssertionError(role)

        with patch.object(self.runtime, "invoke", side_effect=invoke):
            self.runtime.inspect(self.runtime.project(self.project), self.repo, "light",
                                 {"id": "inspection", "config": encode(self.runtime.config(self.project))}, [])
        base = git(self.repo, "rev-parse", "HEAD").strip()
        deferred = self.store.one("SELECT * FROM tasks WHERE title='Weak evidence duplicate'")
        rejected = self.store.one("SELECT * FROM tasks WHERE title='Comment style churn'")
        self.assertEqual(deferred["state"], "deferred")
        self.assertEqual(rejected["state"], "rejected")
        # 批量初筛的决定与理由直接进入 task_decisions：/api/task 与暂缓复核共用这份记录，
        # 没有运行记录的不采纳/暂缓任务也能在列表与详情看到理由。
        records = {}
        for task, decision, reason in [(deferred, "deferred", reasons[0]), (rejected, "rejected", reasons[1])]:
            row = self.store.one("SELECT data FROM task_decisions WHERE task=?", (task["id"],))
            self.assertIsNotNone(row, decision + " decision must be recorded for the task detail")
            payload = json.loads(row["data"])
            records[decision] = payload
            self.assertEqual(payload["decision"], decision)
            self.assertEqual(payload["reason"], reason)
            self.assertEqual(payload["base"], base)
            self.assertTrue(payload.get("triage_input"))
        # 暂缓记录带唤醒条件；不采纳不承诺自动唤醒，只能手动重新考虑。
        self.assertEqual(records["deferred"].get("wake_condition"), "inputs_policy_or_relevant_baseline_change")
        self.assertNotIn("wake_condition", records["rejected"])
        # 决定落库后不再依赖内部 triage-state 设置键。
        self.assertEqual(self.store.query("SELECT key FROM settings WHERE key LIKE 'triage-state:%'"), [])
        # 保留期清理不删除决定记录：理由在 90 天后仍然可见。
        stale = time.time() - 120 * 86400
        self.store.execute("UPDATE tasks SET updated=? WHERE id IN (?,?)", (stale, deferred["id"], rejected["id"]))
        self.runtime.maintenance()
        for task in [deferred, rejected]:
            self.assertIsNotNone(self.store.one("SELECT data FROM task_decisions WHERE task=?", (task["id"],)))
        # 唤醒语义不变：基线变化后暂缓任务重新入队，不采纳任务保持原状。
        (self.repo / "notes.txt").write_text("baseline moved\n")
        git(self.repo, "add", "notes.txt")
        git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
            "commit", "--quiet", "-m", "Move baseline")
        self.runtime.reassess_deferred(self.project, self.runtime.config(self.project),
                                       git(self.repo, "rev-parse", "HEAD").strip())
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (deferred["id"],))["state"], "queued")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (rejected["id"],))["state"], "rejected")

    def test_deferred_reassessment_diffs_each_baseline_once(self):
        config = self.runtime.config(self.project)
        first = git(self.repo, "rev-parse", "HEAD").strip()

        def commit(message, path, text):
            (self.repo / path).write_text(text)
            git(self.repo, "add", path)
            git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                "commit", "--quiet", "-m", message)
            return git(self.repo, "rev-parse", "HEAD").strip()

        second = commit("Second baseline", "notes.txt", "baseline two\n")
        third = commit("Third baseline", "tests/test_calculator.py",
                       (self.repo / "tests/test_calculator.py").read_text() + "\n# baseline three\n")

        def defer(key, base, paths):
            task = self.store.add_task(self.project, "inspection", key, key)
            row = self.store.one("SELECT * FROM tasks WHERE id=?", (task,))
            self.store.defer(task, {"base": base, "related_paths": paths, "dependency_scope_complete": True,
                                    "triage_input": fingerprint({"body": row["body"], "evidence": row["evidence"],
                                                                 "policy": config["triage"]["policy"]}),
                                    "reason": "Dependency pending"})
            return task

        # 60 条共享同一 base 的暂缓任务应该共用一次变更集，而不是各起一次 git diff。
        untouched = [defer("calculator " + str(index), first, ["calculator.py"]) for index in range(60)]
        touched = defer("notes", first, ["notes.txt"])
        directory = defer("tests directory", first, ["tests/"])
        later = [defer("later " + str(index), second, ["calculator.py"]) for index in range(3)]
        invalid = defer("invalid path", first, ["../outside.py"])
        missing = defer("missing base", "0" * 40, ["calculator.py"])

        calls = []

        def counting(root, *arguments, **keywords):
            if arguments and arguments[0] == "diff":
                calls.append(arguments)
            return git(root, *arguments, **keywords)

        with patch("adaptive_rsi.runtime.git", side_effect=counting):
            self.runtime.reassess_deferred(self.project, config, third)

        # 每个不同 base 恰好一次全量 diff，且没有逐任务附加 pathspec 的查询。
        self.assertEqual(len(calls), 3)
        self.assertEqual({call[4] for call in calls}, {first, second, "0" * 40})
        self.assertFalse(any("--" in call for call in calls))
        states = {row["id"]: row["state"]
                  for row in self.store.query("SELECT id,state FROM tasks WHERE project=?", (self.project,))}
        self.assertTrue(all(states[task] == "deferred" for task in untouched))
        self.assertTrue(all(states[task] == "deferred" for task in later))
        for task in [touched, directory, invalid, missing]:
            self.assertEqual(states[task], "queued")
        # 未命中的任务把基线推进到新 head，避免下一次候选运行再重复判定同一区间。
        decision = json.loads(self.store.one("SELECT data FROM task_decisions WHERE task=?", (untouched[0],))["data"])
        self.assertEqual(decision["base"], third)
        self.assertEqual(json.loads(self.store.one("SELECT data FROM task_decisions WHERE task=?",
                                                   (touched,))["data"])["base"], first)
        # 重命名必须仍命中旧路径：批量 diff 漏掉旧名会把任务静默留在暂缓。
        git(self.repo, "mv", "calculator.py", "calc.py")
        git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
            "commit", "--quiet", "-m", "Rename calculator")
        fourth = git(self.repo, "rev-parse", "HEAD").strip()
        with patch("adaptive_rsi.runtime.git", side_effect=counting):
            self.runtime.reassess_deferred(self.project, config, fourth)
        states = {row["id"]: row["state"]
                  for row in self.store.query("SELECT id,state FROM tasks WHERE project=?", (self.project,))}
        self.assertEqual(states[untouched[0]], "queued")
        self.assertEqual(states[later[0]], "queued")
        self.assertEqual(len(calls), 4)

    def test_corrupt_module_rotation_resets_to_zero_instead_of_failing_the_scan(self):
        with patch.object(self.runtime, "invoke", return_value={"findings": []}):
            for stored in ["bad", True, 1.7, -3, {"n": 2}, [1]]:
                with self.subTest(stored=stored):
                    self.store.put_setting("rotation:" + self.project, stored)
                    self.runtime.inspect(self.runtime.project(self.project), self.repo, "light",
                                         {"id": "inspection", "config": encode(self.runtime.config(self.project))}, [])
                    # 损坏值按 0 处理并正常写回下一轮游标，不会让 system_light 持续失败。
                    self.assertEqual(self.store.setting("rotation:" + self.project), 1)
        resets = self.store.query("SELECT kind,data FROM events WHERE kind='inspection_rotation_reset'")
        self.assertEqual(len(resets), 6)
        self.assertEqual(json.loads(resets[0]["data"]), {"stored": "bad"})
        # 合法值继续生效：第二轮巡检仍从存储的游标推进，不被误判为损坏。
        with patch.object(self.runtime, "invoke", return_value={"findings": []}):
            self.runtime.inspect(self.runtime.project(self.project), self.repo, "light",
                                 {"id": "inspection2", "config": encode(self.runtime.config(self.project))}, [])
        self.assertEqual(self.store.setting("rotation:" + self.project), 2)
        self.assertEqual(len(self.store.query("SELECT * FROM events WHERE kind='inspection_rotation_reset'")), 6)

    def test_calls_are_recorded_without_daily_quotas(self):
        config = merge(self.runtime.config(self.project), {"limits": {"daily_calls": 1}})
        route = config["models"]["planning"]
        self.store.reserve_call(self.project, "run1", "planning", route, config)
        self.store.reserve_call(self.project, "run2", "planning", route, config)
        self.assertEqual(len(self.store.query("SELECT * FROM calls")), 2)

    def test_read_only_registration_does_not_enable_project(self):
        self.assertEqual(self.runtime.project(self.project)["paused"], 1)
        self.runtime.goal(self.project, "a goal")
        self.assertIsNone(self.store.claim(self.project, self.runtime.config(self.project)))

    def test_duplicate_inspection_and_unchanged_scan_no_model_call(self):
        self.runtime.pause(self.project, False)
        self.runtime.request(self.project, "light")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(run)
        self.runtime.request(self.project, "light")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(run)
        self.assertEqual(sum(r[0] == "analysis" for r in self.agent.roles), 1)
        self.assertEqual(len(self.store.query("SELECT id FROM tasks WHERE source='inspection'")), 1)

    def test_scheduled_inspection_without_goals_queues_a_discovery_for_planning(self):
        self.runtime.configure({"sources": {"inspection": True}}, self.project)
        self.runtime.pause(self.project, False)
        config = self.runtime.config(self.project)
        self.runtime.schedule(self.project, config, now=100)
        scan = self.store.claim(self.project, config)
        assert scan is not None
        self.runtime.process(scan)
        discovery = self.store.one("SELECT * FROM tasks WHERE project=? AND source='inspection'", (self.project,))
        assert discovery is not None
        self.assertEqual((discovery["title"], discovery["state"]), ("Addition subtracts", "queued"))
        self.assertEqual(json.loads(discovery["evidence"])[0]["quote"], "return a - b")
        self.assertEqual(self.store.query("SELECT id FROM tasks WHERE source='goal'"), [])

        seen = []

        def planning(role, prompt, *args, **kwargs):
            self.assertEqual(role, "planning")
            context = json.loads(prompt.split("\n")[-1])
            seen.append(context["task"])
            cited = context["code_map"]["files"][0]
            self.assertEqual(cited["path"], "calculator.py")
            self.assertIn("return a - b", cited["anchors"][0]["declaration"])
            return {"decision": "deferred", "reason": "Fixture stops after planning", "scope": [],
                    "acceptance": [], "risk": "low", "value": {
                        "impact": "medium", "effort": "low", "confidence": "high", "benefit": "Fixture",
                        "cost": "Fixture", "inaction": "Fixture", "evidence": ["Observed defect"]}}

        run = self.store.claim(self.project, config)
        assert run is not None
        self.assertEqual(run["task"], discovery["id"])
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True}), \
                patch.object(self.runtime, "invoke", side_effect=planning):
            self.runtime.process(run)
        self.assertEqual(seen[0]["source"], "inspection")
        self.assertEqual(seen[0]["body"], "add(2, 3) returns -1")
        result = self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(result, {"state": "deferred"})

    def test_empty_inspection_does_not_stop_future_cycles(self):
        self.runtime.configure({"sources": {"inspection": True}}, self.project)
        self.runtime.pause(self.project, False)
        config = self.runtime.config(self.project)
        with patch.object(self.runtime, "invoke", return_value={"findings": []}) as invoke:
            self.runtime.schedule(self.project, config, now=100)
            first = self.store.claim(self.project, config)
            assert first is not None
            self.runtime.process(first)
            self.assertEqual(self.store.query("SELECT id FROM tasks WHERE source='inspection'"), [])
            self.runtime.schedule(self.project, config, now=100 + config["schedule"]["light_minutes"] * 60)
            second = self.store.claim(self.project, config)
            assert second is not None
            self.runtime.process(second)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (second["id"],)), {"state": "completed"})
        self.assertEqual(invoke.call_count, 1)
        self.assertTrue(self.store.query("SELECT seq FROM events WHERE kind='inspection_skip'"))

    def test_malformed_analysis_output_blocks_scan_and_can_be_rechecked(self):
        self.runtime.pause(self.project, False)
        config = self.runtime.config(self.project)
        replies = [{}, {"findings": None}, None, "truncated", {"findings": []}]
        with patch.object(self.runtime, "invoke", side_effect=replies) as invoke:
            for malformed in replies[:-1]:
                with self.subTest(malformed=malformed):
                    task = self.runtime.request(self.project, "light")
                    run = self.store.claim(self.project, config)
                    self.runtime.process(run)
                    failed = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
                    self.assertEqual(failed["state"], "blocked")
                    self.assertEqual(json.loads(failed["result"])["failure"]["code"], "inspection_malformed")
                    self.assertFalse(self.store.query("SELECT key FROM settings WHERE key LIKE 'inspection-head:%'"))
                    self.runtime.request(self.project, "light", automatic=True)
                    self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "blocked")
                    self.assertIsNone(self.store.claim(self.project, config))
            for _ in range(2):
                self.runtime.request(self.project, "light")
                run = self.store.claim(self.project, config)
                self.runtime.process(run)
                self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "completed")
        self.assertEqual(invoke.call_count, 5)
        self.assertEqual(len(self.store.query("SELECT seq FROM events WHERE kind='inspection'")), 1)
        self.assertEqual(len(self.store.query("SELECT seq FROM events WHERE kind='inspection_malformed'")), 4)
        self.assertEqual(self.store.query("SELECT id FROM tasks WHERE source='inspection'"), [])

    def test_malformed_finding_entries_are_skipped_without_aborting_inspection(self):
        for malformed in [{"findings": ["truncated"]}, {"findings": [{}]},
                          {"findings": [{"path": "calculator.py"}]},
                          {"findings": [{"title": "Subtraction defect", "body": "add(2, 3) returns -1",
                                         "path": "calculator.py", "quote": "return a - b",
                                         "acceptance": "2+3=5", "priority": 60}]}]:
            with self.subTest(malformed=malformed):
                # 相同上下文会命中 inspection_skip 短路；清掉巡检签名让每次都真正调用 invoke。
                self.store.execute("DELETE FROM settings WHERE key LIKE 'inspection-head:%'", ())
                with patch.object(self.runtime, "invoke", return_value=malformed):
                    self.runtime.inspect(self.runtime.project(self.project), self.repo, "light",
                                         {"id": "inspection", "config": encode(self.runtime.config(self.project))}, [])
        # 单条畸形 finding 只跳过自身并留下诊断事件，不产生任务，也不让巡检 run 失败。
        self.assertEqual(len(self.store.query("SELECT seq FROM events WHERE kind='inspection_malformed'")), 4)
        self.assertEqual(self.store.query("SELECT id FROM tasks WHERE source='inspection'"), [])

    def test_malformed_finding_does_not_drop_valid_siblings(self):
        findings = {"findings": ["truncated",
                                 {"title": "Subtraction defect", "body": "add(2, 3) returns -1",
                                  "path": "calculator.py", "quote": "return a - b",
                                  "acceptance": ["2+3=5"], "priority": 60}]}
        with patch.object(self.runtime, "invoke", return_value=findings):
            self.runtime.inspect(self.runtime.project(self.project), self.repo, "light",
                                 {"id": "inspection", "config": encode(self.runtime.config(self.project))}, [])
        self.assertEqual(len(self.store.query("SELECT id FROM tasks WHERE source='inspection'")), 1)
        self.assertEqual(len(self.store.query("SELECT seq FROM events WHERE kind='inspection_malformed'")), 1)

    def test_rediscovered_failure_requeues_instead_of_being_suppressed(self):
        from adaptive_rsi.discovery import finding_identity
        finding = {"title": "Addition subtracts", "body": "add(2, 3) returns -1",
                   "path": "calculator.py", "quote": "return a - b", "acceptance": ["2+3=5"], "priority": 60}
        task = self.runtime.goal(self.project, "Addition subtracts")
        self.store.execute("UPDATE tasks SET fingerprint=?,source='inspection',state='failed',attempts=2 WHERE id=?",
                           (finding_identity(finding), task))
        with patch.object(self.runtime, "invoke", return_value={"findings": [finding]}):
            self.runtime.inspect(self.runtime.project(self.project), self.repo, "light",
                                 {"id": "inspection", "config": encode(self.runtime.config(self.project))}, [])
        row = self.store.one("SELECT * FROM tasks WHERE id=?", (task,))
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(json.loads(row["evidence"])[0]["source"], "rediscovered")

    def test_environment_failure_blocks_inspection_requeue(self):
        """环境故障未修复前，巡检不得把同一发现自动重新入队重复付费。"""
        from adaptive_rsi.discovery import finding_identity
        finding = {"title": "Addition subtracts", "body": "add(2, 3) returns -1",
                   "path": "calculator.py", "quote": "return a - b", "acceptance": ["2+3=5"], "priority": 60}
        task, run = self.claim("Addition subtracts")
        self.store.execute("UPDATE tasks SET fingerprint=?,source='inspection' WHERE id=?",
                           (finding_identity(finding), task))
        self.store.transition(run["id"], "insufficient_evidence",
                              {"reason": "Acceptance baseline environment unavailable",
                               "failure": {"code": "environment", "action": "check_readiness",
                                           "stage": "acceptance_baseline", "detail": "pytest missing"}}, True)
        with patch.object(self.runtime, "invoke", return_value={"findings": [finding]}):
            self.runtime.inspect(self.runtime.project(self.project), self.repo, "light",
                                 {"id": "inspection", "config": encode(self.runtime.config(self.project))}, [])
        row = self.store.one("SELECT state,attempts FROM tasks WHERE id=?", (task,))
        self.assertEqual(row["state"], "insufficient_evidence")
        self.assertEqual(self.store.query("SELECT seq FROM events WHERE kind='finding_requeued'"), [])

    def test_rejected_and_cancelled_findings_stay_suppressed(self):
        from adaptive_rsi.discovery import finding_identity
        finding = {"title": "Addition subtracts", "body": "add(2, 3) returns -1",
                   "path": "calculator.py", "quote": "return a - b", "acceptance": ["2+3=5"], "priority": 60}
        # obsolete 是规划得出的结论而非失败：同样不被重新发现，但可手动重试或补充需求。
        for state in ["rejected", "cancelled", "obsolete"]:
            with self.subTest(state=state):
                title = finding["title"] + " " + state
                key = finding_identity({**finding, "title": title})
                task = self.runtime.goal(self.project, title)
                self.store.execute("UPDATE tasks SET fingerprint=?,source='inspection',state=?,evidence=? WHERE id=?",
                                   (key, state, encode([{"path": finding["path"], "quote": finding["quote"]}]), task))
                before = len(self.store.query("SELECT id FROM tasks WHERE source NOT LIKE 'system_%'"))
                with patch.object(self.runtime, "invoke", return_value={"findings": [{**finding, "title": title}]}):
                    self.runtime.inspect(self.runtime.project(self.project), self.repo, "light",
                                         {"id": "inspection", "config": encode(self.runtime.config(self.project))}, [])
                self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], state)
                # 没有为同一条发现创建新任务。
                self.assertEqual(len(self.store.query("SELECT id FROM tasks WHERE source NOT LIKE 'system_%'")), before)
        # 被判 obsolete 的目标仍有出路：手动重试与补充需求都可用。
        obsolete_task = self.runtime.goal(self.project, "Judged obsolete")
        self.store.execute("UPDATE tasks SET state='obsolete' WHERE id=?", (obsolete_task,))
        self.runtime.retry(obsolete_task)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (obsolete_task,))["state"], "queued")
        self.store.execute("UPDATE tasks SET state='obsolete' WHERE id=?", (obsolete_task,))
        self.runtime.revise_task(obsolete_task, "New evidence arrived")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (obsolete_task,))["state"], "queued")

    def test_failing_system_scan_gets_circuit_breaker_backoff(self):
        self.runtime.configure({"sources": {"inspection": True}}, self.project)
        self.runtime.pause(self.project, False)
        self.runtime.request(self.project, "light", automatic=True)
        task = self.store.one("SELECT id FROM tasks WHERE fingerprint='system:light'")["id"]
        for _ in range(3):
            self.store.execute("UPDATE tasks SET state='queued',available=0 WHERE id=?", (task,))
            run = self.store.claim(self.project, self.runtime.config(self.project))
            self.store.transition(run["id"], "blocked", {"reason": "gh not authenticated"}, True)
            self.runtime.request(self.project, "light", automatic=True)
            self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "blocked")
        self.runtime.request(self.project, "light")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "queued")
        self.store.execute("UPDATE tasks SET state='blocked' WHERE id=?", (task,))
        self.store.execute("UPDATE runs SET ended=ended-86400 WHERE task=?", (task,))
        self.runtime.request(self.project, "light", automatic=True)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "queued")

    def test_manual_retry_can_pull_a_backing_off_task_forward(self):
        task = self.runtime.goal(self.project, "Fix addition")
        self.store.execute("UPDATE tasks SET state='queued',available=?,infra_retries=0 WHERE id=?",
                           (time.time() + 3600, task))
        self.runtime.retry(task)
        row = self.store.one("SELECT * FROM tasks WHERE id=?", (task,))
        self.assertEqual((row["state"], row["available"]), ("queued", 0))
        # 手动重试清零基础设施退避计数：之后的瞬时故障仍可自动重试。
        self.store.execute("UPDATE tasks SET state='blocked',infra_retries=3 WHERE id=?", (task,))
        self.runtime.retry(task)
        self.assertEqual(self.store.one("SELECT infra_retries FROM tasks WHERE id=?", (task,))["infra_retries"], 0)
        # 普通排队任务（没有未来 available）不能提前重试，避免界面出现无操作入口。
        self.store.execute("UPDATE tasks SET state='queued',available=0 WHERE id=?", (task,))
        with self.assertRaisesRegex(ValueError, "This task cannot be retried"):
            self.runtime.retry(task)

    def test_cancel_cannot_rewrite_terminal_states(self):
        task = self.runtime.goal(self.project, "Fix addition")
        self.runtime.cancel_task(task)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "cancelled")
        other = self.runtime.goal(self.project, "Second")
        self.store.execute("UPDATE tasks SET state='merged' WHERE id=?", (other,))
        with self.assertRaises(ValueError):
            self.runtime.cancel_task(other)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (other,))["state"], "merged")

    def test_dead_dependency_releases_the_waiting_task(self):
        first = self.runtime.goal(self.project, "First")
        dependent = self.runtime.goal(self.project, "Dependent")
        self.runtime.set_dependency(dependent, first)
        self.store.execute("UPDATE tasks SET state='failed' WHERE id=?", (first,))
        self.runtime.release_dead_dependencies()
        row = self.store.one("SELECT * FROM tasks WHERE id=?", (dependent,))
        self.assertEqual(row["state"], "blocked")
        self.assertIsNone(self.store.one("SELECT dependency FROM task_dependencies WHERE task=?", (dependent,)))
        # 解除等待后手动重试即可独立运行。
        self.runtime.retry(dependent)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (dependent,))["state"], "queued")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_real_git_and_sandbox_end_to_end_without_user_tree_changes(self):
        (self.repo / "notes.txt").write_text("uncommitted user work")
        task, run = self.claim()
        self.runtime.process(run)
        result = self.store.one("SELECT * FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(result["state"], "awaiting_approval", result["result"])
        evaluation = json.loads(result["result"])["evaluation"]
        self.assertFalse(evaluation["checks"]["baseline"][0]["passed"])
        self.assertTrue(evaluation["checks"]["candidate"][0]["passed"])
        self.assertEqual((self.repo / "notes.txt").read_text(), "uncommitted user work")
        self.assertIn("a - b", (self.repo / "calculator.py").read_text())
        self.assertEqual([r[0] for r in self.agent.roles], ["planning", "implementation", "review"])
        self.assertEqual(self.agent.roles[1][1]["model"], "gpt-6-luna")
        self.assertEqual(self.agent.roles[1][1]["effort"], "max")
        evaluation = json.loads(result["result"])["evaluation"]
        self.assertEqual(evaluation["improvement"]["decision"], "pass")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_fake_agent_success_cannot_replace_original_tests(self):
        self.runtime.agent = FakeAgent(malicious=True)
        task, run = self.claim()
        self.runtime.process(run)
        row = self.store.one("SELECT * FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "blocked", row["result"])
        self.assertIn("Test-first behavior changes may only add a regression test", json.loads(row["result"])["reason"])

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_dependency_seed_is_frozen_for_both_checks_and_preserves_original(self):
        (self.repo / "vendor").mkdir()
        (self.repo / "vendor/value.txt").write_text("sealed dependency")
        with (self.repo / "tests/test_calculator.py").open("a") as stream:
            stream.write("    def test_dependency(self):\n        from pathlib import Path\n        self.assertEqual(Path('vendor/value.txt').read_text(), 'sealed dependency')\n")
        git(self.repo, "add", "tests")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--quiet", "-m", "dependency check")
        class SeedEditingAgent(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                result = super().invoke(role, *args, **kwargs)
                if role == "planning":
                    result["scope"].append("vendor")
                if role == "implementation":
                    (Path(args[1]) / "vendor/value.txt").write_text("candidate attempted dependency change")
                return result
        self.runtime.agent = SeedEditingAgent()
        self.runtime.configure({"environment": {"seed_paths": ["vendor"]}}, self.project)
        task, run = self.claim()
        self.runtime.process(run)
        row = self.store.one("SELECT * FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "awaiting_approval", row["result"])
        self.assertEqual((self.repo / "vendor/value.txt").read_text(), "sealed dependency")
        self.assertEqual((Path(row["path"]) / "evaluation/candidate/vendor/value.txt").read_text(), "sealed dependency")

    def test_acceptance_baseline_runs_in_parallel_with_implementation(self):
        class ParallelImplementation(FakeAgent):
            acceptance_started = threading.Event()
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                if role == "implementation":
                    self_test.assertTrue(self.acceptance_started.wait(3),
                                        "acceptance baseline should start before implementation finishes")
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                return result
        self_test = self
        agent = ParallelImplementation()
        self.runtime.agent = agent
        def check(_sandbox, check, workspace, *args, **kwargs):
            label = Path(workspace).name
            if label == "acceptance_baseline":
                agent.acceptance_started.set()
            fail = (label == "baseline" and check["name"] == "real unittest regression") or \
                   (label == "acceptance_baseline" and check["name"] == "independent addition")
            return {"argv": check["argv"], "name": check["name"], "exit_code": 1 if fail else 0,
                    "stdout": "Ran 1 test\n", "stderr": "AssertionError" if fail else "",
                    "seconds": 0.01, "error": None}
        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch.object(self.runtime.evaluator, "_execution_environment",
                          return_value=(self.runtime.config(self.project), None)), \
             patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
            task, run = self.claim()
            self.runtime.process(run)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "awaiting_approval")

    def test_acceptance_baseline_failure_aborts_implementation_without_candidate_checks(self):
        """真实 evaluate_acceptance_baseline 路径：setup 确定性失败时实现调用被取消。"""
        baseline_done = threading.Event()

        class HighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                if role == "implementation":
                    # 等真实基线评估线程收尾；真实适配器的 cancel 谓词由进程轮询检查。
                    self_test.assertTrue(baseline_done.wait(5), "baseline should resolve during implementation")
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                return result
        self_test = self
        self.runtime.agent = HighRisk()
        self.runtime.configure({"environment": {"setup": [
            {"name": "prepare acceptance", "cwd": ".", "argv": ["true"]}]}}, self.project)
        def check(_sandbox, check, workspace, *args, **kwargs):
            label = Path(workspace).name
            failed = label == "acceptance_baseline" and check["name"] == "prepare acceptance"
            return {"argv": check["argv"], "name": check["name"], "exit_code": 1 if failed else 0,
                    "stdout": "", "stderr": "ModuleNotFoundError: No module named 'pytest'" if failed else "",
                    "seconds": 0.01, "error": None}
        real_baseline = self.runtime.evaluator.evaluate_acceptance_baseline
        def baseline(*args, **kwargs):
            try:
                return real_baseline(*args, **kwargs)
            finally:
                baseline_done.set()
        # 基线线程里的真实 Sandbox.backend() 会探测宿主机 docker（8s 超时）；CI 上冷探测
        # 可能超过下面 5s 的等待上界，把环境耗时误报成基线未完成。后端探测与本用例
        # 要验证的「setup 失败后取消实现」无关，固定返回值使用例只依赖被 patch 的检查。
        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch("adaptive_rsi.evaluator.Sandbox.backend", return_value="stub"), \
             patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline", side_effect=baseline), \
             patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
            task, run = self.claim()
            self.runtime.process(run)
        # 基线 setup 失败是确定性的环境故障：按证据不足收尾并保留 setup 诊断，
        # 不能记成用户可重试的 interrupted。
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        result = json.loads(row["result"])
        self.assertEqual(row["state"], "insufficient_evidence", row["result"])
        self.assertEqual(result["failure"], {"code": "environment", "action": "check_readiness",
                                             "stage": "acceptance_baseline",
                                             "detail": "ModuleNotFoundError: No module named 'pytest'"})
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("implementation"), 1)
        self.assertFalse((self.store.root / "runs" / run["id"] / "candidate.patch").exists())
        self.assertNotIn("review", [role for role, _ in self.runtime.agent.roles])

    def test_acceptance_baseline_failure_aborts_inflight_implementation(self):
        """基线评估在实现调用完成前确定失败时，实现必须被提前取消，不再白付到收尾。"""
        baseline_done = threading.Event()
        implementation_finished = threading.Event()

        class HighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                if role == "implementation":
                    # 等基线结果落地；真实适配器的 cancel 谓词由进程轮询检查。
                    self_test.assertTrue(baseline_done.wait(5), "baseline should resolve during implementation")
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                if role == "implementation":
                    implementation_finished.set()
                return result

        self_test = self
        self.runtime.agent = HighRisk()
        baseline_finished = []

        def baseline(*args, **kwargs):
            baseline_done.set()
            baseline_finished.append(time.monotonic())
            return {"decision": "insufficient_evidence", "reason": "setup failed", "rows": []}

        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline", side_effect=baseline):
            task, run = self.claim()
            self.runtime.process(run)
            elapsed = time.monotonic() - baseline_finished[0]
        # FakeAgent 忽略 cancel 谓词仍会走完函数体；Runtime.invoke 的取消复查
        # 必须在返回处立即抛出 Cancelled，不再交付补丁继续评估。
        self.assertLess(elapsed, 2, "implementation must be cancelled within 2s of baseline failure")
        self.assertTrue(implementation_finished.is_set())
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        result = json.loads(row["result"])
        self.assertEqual(row["state"], "insufficient_evidence", row["result"])
        self.assertEqual(result["failure"], {"code": "environment", "action": "check_readiness",
                                             "stage": "acceptance_baseline", "detail": "setup failed"})
        # 中止的实现不得进入评估/评审：没有候选补丁留存，也没有评审调用。
        self.assertFalse((self.store.root / "runs" / run["id"] / "candidate.patch").exists())
        self.assertNotIn("review", [role for role, _ in self.runtime.agent.roles])

    def test_acceptance_baseline_future_cancellation_during_implementation_stays_interrupted(self):
        """实现期间 Future 以 CancelledError 结束时，不得误判为环境故障。"""
        baseline_done = threading.Event()

        class HighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                if role == "implementation":
                    self_test.assertTrue(baseline_done.wait(5), "baseline should cancel during implementation")
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                return result

        self_test = self
        self.runtime.agent = HighRisk()

        def baseline(*args, **kwargs):
            baseline_done.set()
            raise concurrent.futures.CancelledError("Acceptance baseline cancelled")

        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline", side_effect=baseline), \
             patch.object(self.runtime.evaluator, "evaluate") as candidate_evaluate:
            task, run = self.claim("acceptance baseline cancelled during implementation")
            self.runtime.process(run)

        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "interrupted", row["result"])
        self.assertNotIn("failure", json.loads(row["result"]))
        candidate_evaluate.assert_not_called()
        self.assertNotIn("review", [role for role, _ in self.runtime.agent.roles])

    def test_acceptance_baseline_failure_after_implementation_is_environment_failure(self):
        """实现返回及其最终取消检查完成后，基线异常仍按环境故障收尾。"""
        baseline_started = threading.Event()
        implementation_returned = threading.Event()

        def baseline(*args, **kwargs):
            baseline_started.set()
            self_test.assertTrue(implementation_returned.wait(5),
                                 "baseline must fail only after implementation returns")
            raise RuntimeError("acceptance evaluator internal failure")

        class HighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                if role == "implementation":
                    self_test.assertTrue(baseline_started.wait(5), "baseline should start during implementation")
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                return result

        self_test = self
        self.runtime.agent = HighRisk()
        real_invoke = self.runtime.invoke

        def invoke(role, *args, **kwargs):
            result = real_invoke(role, *args, **kwargs)
            if role == "implementation":
                # Runtime.invoke has completed its final cancellation check before
                # releasing the worker, so this cannot take the in-flight Cancelled path.
                implementation_returned.set()
            return result

        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch.object(self.runtime, "invoke", side_effect=invoke), \
             patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline", side_effect=baseline), \
             patch.object(self.runtime.evaluator, "evaluate") as candidate_evaluate:
            task, run = self.claim()
            self.runtime.process(run)

        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        result = json.loads(row["result"])
        self.assertEqual(row["state"], "insufficient_evidence", row["result"])
        self.assertEqual(result["failure"], {"code": "environment", "action": "check_readiness",
                                             "stage": "acceptance_baseline",
                                             "detail": "Acceptance baseline evaluation failed: "
                                                       "acceptance evaluator internal failure"})
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("implementation"), 1)
        candidate_evaluate.assert_not_called()
        self.assertNotIn("review", [role for role, _ in self.runtime.agent.roles])
        saved = self.store.one("SELECT data FROM stages WHERE run=? AND stage='implementation'", (run['id'],))
        self.assertIsNotNone(saved, 'verified implementation checkpoint was lost')
        self.assertTrue(json.loads(saved['data'])['patch'])

    def test_late_baseline_failure_wins_over_empty_patch(self):
        ready = threading.Event()
        returned = threading.Event()
        baseline_done = threading.Event()
        self_test = self
        class EmptyHighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                if role == 'implementation':
                    self.roles.append((role, kwargs.get('config', {})))
                    self_test.assertTrue(ready.wait(5))
                    return {'summary': 'No change'}
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == 'planning': result['risk'] = 'high'
                return result
        class RecordingExecutor(concurrent.futures.ThreadPoolExecutor):
            def submit(self, *args, **kwargs):
                future = super().submit(*args, **kwargs)
                future.add_done_callback(lambda unused: baseline_done.set())
                return future
        def baseline(*args, **kwargs):
            ready.set()
            self_test.assertTrue(returned.wait(5))
            return {'decision': 'insufficient_evidence', 'reason': 'synthetic setup failure'}
        self.runtime.agent = EmptyHighRisk()
        invoke = self.runtime.invoke
        def wrapped(role, *args, **kwargs):
            result = invoke(role, *args, **kwargs)
            if role == 'implementation':
                returned.set()
                self_test.assertTrue(baseline_done.wait(5))
            return result
        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch('adaptive_rsi.pipeline.concurrent.futures.ThreadPoolExecutor', RecordingExecutor), \
             patch.object(self.runtime, 'invoke', side_effect=wrapped), \
             patch.object(self.runtime.evaluator, 'evaluate_acceptance_baseline', side_effect=baseline), \
             patch.object(self.runtime.evaluator, 'evaluate') as evaluate:
            task, run = self.claim('empty patch and failed baseline')
            self.runtime.process(run)
        row = self.store.one('SELECT state,result FROM runs WHERE id=?', (run['id'],))
        self.assertEqual(row['state'], 'insufficient_evidence', row['result'])
        self.assertEqual(json.loads(row['result'])['failure']['stage'], 'acceptance_baseline')
        evaluate.assert_not_called()

    def test_failed_baseline_wins_over_scope_validation_error(self):
        started, returned, baseline_done = threading.Event(), threading.Event(), threading.Event()
        self_test = self
        class OutOfScopeHighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                if role == 'implementation': self_test.assertTrue(started.wait(5))
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == 'planning': result['risk'] = 'high'
                if role == 'implementation': (workspace / 'unrelated.txt').write_text('out of scope')
                return result
        class RecordingExecutor(concurrent.futures.ThreadPoolExecutor):
            def submit(self, *args, **kwargs):
                future = super().submit(*args, **kwargs)
                future.add_done_callback(lambda unused: baseline_done.set())
                return future
        def baseline(*args, **kwargs):
            started.set()
            self_test.assertTrue(returned.wait(5))
            raise RuntimeError('synthetic scope-case baseline failure')
        self.runtime.agent = OutOfScopeHighRisk()
        invoke = self.runtime.invoke
        def wrapped(role, *args, **kwargs):
            result = invoke(role, *args, **kwargs)
            if role == 'implementation':
                returned.set()
                self_test.assertTrue(baseline_done.wait(5))
            return result
        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch('adaptive_rsi.pipeline.concurrent.futures.ThreadPoolExecutor', RecordingExecutor), \
             patch.object(self.runtime, 'invoke', side_effect=wrapped), \
             patch.object(self.runtime.evaluator, 'evaluate_acceptance_baseline', side_effect=baseline), \
             patch.object(self.runtime.evaluator, 'evaluate') as evaluate:
            task, run = self.claim('failed baseline and scope error')
            self.runtime.process(run)
        row = self.store.one('SELECT state,result FROM runs WHERE id=?', (run['id'],))
        self.assertEqual(row['state'], 'insufficient_evidence', row['result'])
        self.assertEqual(json.loads(row['result'])['failure']['stage'], 'acceptance_baseline')
        self.assertIsNone(self.store.one("SELECT data FROM stages WHERE run=? AND stage='implementation'", (run['id'],)))
        evaluate.assert_not_called()

    def test_user_pause_is_not_reclassified_by_concurrent_baseline_failure(self):
        ready = threading.Event()
        fail = threading.Event()
        baseline_done = threading.Event()
        self_test = self
        class HighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == 'planning': result['risk'] = 'high'
                return result
        class RecordingExecutor(concurrent.futures.ThreadPoolExecutor):
            def submit(self, *args, **kwargs):
                future = super().submit(*args, **kwargs)
                future.add_done_callback(lambda unused: baseline_done.set())
                return future
        def baseline(*args, **kwargs):
            ready.set()
            self_test.assertTrue(fail.wait(5))
            raise RuntimeError('synthetic baseline failure')
        self.runtime.agent = HighRisk()
        invoke = self.runtime.invoke
        def wrapped(role, *args, **kwargs):
            if role == 'implementation':
                self_test.assertTrue(ready.wait(5))
                self.runtime.pause(self.project, True)
                fail.set()
                self_test.assertTrue(baseline_done.wait(5))
                raise Cancelled('User paused project')
            return invoke(role, *args, **kwargs)
        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch('adaptive_rsi.pipeline.concurrent.futures.ThreadPoolExecutor', RecordingExecutor), \
             patch.object(self.runtime, 'invoke', side_effect=wrapped), \
             patch.object(self.runtime.evaluator, 'evaluate_acceptance_baseline', side_effect=baseline):
            task, run = self.claim('pause and baseline failure')
            self.runtime.process(run)
        row = self.store.one('SELECT state,result FROM runs WHERE id=?', (run['id'],))
        self.assertEqual(row['state'], 'interrupted', row['result'])
        self.assertNotIn('failure', json.loads(row['result']))

    def test_cancelled_baseline_future_stops_implementation_and_stays_interrupted(self):
        class CancelledExecutor:
            def __init__(self, *args, **kwargs): pass
            def submit(self, *args, **kwargs):
                future = concurrent.futures.Future()
                assert future.cancel()
                return future
            def shutdown(self, *args, **kwargs): pass
        class PollingHighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, project, run, config, cancel=None, protected=()):
                if role == 'implementation':
                    if not cancel(): raise AssertionError('cancelled baseline did not stop implementation')
                    raise Cancelled('Baseline cancelled')
                result = super().invoke(role, prompt, workspace, project, run, config, cancel, protected)
                if role == 'planning': result['risk'] = 'high'
                return result
        self.runtime.agent = PollingHighRisk()
        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch('adaptive_rsi.pipeline.concurrent.futures.ThreadPoolExecutor', CancelledExecutor), \
             patch.object(self.runtime.evaluator, 'evaluate') as evaluate:
            task, run = self.claim('cancelled acceptance future')
            self.runtime.process(run)
        row = self.store.one('SELECT state,result FROM runs WHERE id=?', (run['id'],))
        self.assertEqual(row['state'], 'interrupted', row['result'])
        self.assertNotIn('failure', json.loads(row['result']))
        evaluate.assert_not_called()

    def test_pause_at_baseline_failure_transition_does_not_record_failure(self):
        baseline_started = threading.Event()
        implementation_returned = threading.Event()
        self_test = self
        class HighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == 'planning': result['risk'] = 'high'
                return result
        def baseline(*args, **kwargs):
            baseline_started.set()
            self_test.assertTrue(implementation_returned.wait(5))
            raise RuntimeError('synthetic baseline failure')
        self.runtime.agent = HighRisk()
        invoke, transition = self.runtime.invoke, self.store.transition
        def wrapped_invoke(role, *args, **kwargs):
            if role == 'implementation': self_test.assertTrue(baseline_started.wait(5))
            result = invoke(role, *args, **kwargs)
            if role == 'implementation': implementation_returned.set()
            return result
        def pause_at_transition(run_id, state, result=None, *args, **kwargs):
            if state == 'insufficient_evidence' and (result or {}).get('failure', {}).get('stage') == 'acceptance_baseline':
                self.runtime.pause(self.project, True)
            return transition(run_id, state, result, *args, **kwargs)
        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch.object(self.runtime, 'invoke', side_effect=wrapped_invoke), \
             patch.object(self.runtime.evaluator, 'evaluate_acceptance_baseline', side_effect=baseline), \
             patch.object(self.store, 'transition', side_effect=pause_at_transition):
            task, run = self.claim('pause at failure transition')
            self.runtime.process(run)
        row = self.store.one('SELECT state,result FROM runs WHERE id=?', (run['id'],))
        self.assertEqual(row['state'], 'interrupted', row['result'])
        self.assertNotIn('failure', json.loads(row['result']))

    def test_acceptance_baseline_cancellation_after_implementation_stays_interrupted(self):
        """实现返回后验收 worker 的主动取消仍按用户暂停语义收尾。"""
        self_test = self
        cancellations = (Cancelled("User paused project"),
                         concurrent.futures.CancelledError("Acceptance baseline cancelled"))
        for cancellation in cancellations:
            with self.subTest(cancellation=type(cancellation).__name__):
                baseline_started = threading.Event()
                implementation_returned = threading.Event()

                def baseline(*args, **kwargs):
                    baseline_started.set()
                    self_test.assertTrue(implementation_returned.wait(5),
                                         "baseline cancellation must follow implementation return")
                    raise cancellation

                class HighRisk(FakeAgent):
                    def invoke(self, role, prompt, workspace, *args, **kwargs):
                        if role == "implementation":
                            self_test.assertTrue(baseline_started.wait(5),
                                                 "baseline should start during implementation")
                        result = super().invoke(role, prompt, workspace, *args, **kwargs)
                        if role == "planning":
                            result["risk"] = "high"
                        return result

                self.runtime.agent = HighRisk()
                real_invoke = self.runtime.invoke

                def invoke(role, *args, **kwargs):
                    result = real_invoke(role, *args, **kwargs)
                    if role == "implementation":
                        implementation_returned.set()
                    return result

                with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
                     patch.object(self.runtime, "invoke", side_effect=invoke), \
                     patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline", side_effect=baseline), \
                     patch.object(self.runtime.evaluator, "evaluate") as candidate_evaluate:
                    task, run = self.claim("acceptance baseline cancellation " + type(cancellation).__name__)
                    self.runtime.process(run)

                row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
                self.assertEqual(row["state"], "interrupted", row["result"])
                self.assertNotIn("failure", json.loads(row["result"]))
                candidate_evaluate.assert_not_called()
                self.assertNotIn("review", [role for role, _ in self.runtime.agent.roles])

    def test_acceptance_baseline_pass_lets_implementation_finish(self):
        """基线正常通过时取消谓词不得误触发：实现照旧完成并进入评估。"""
        class HighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                return result
        self.runtime.agent = HighRisk()

        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch.object(self.runtime.evaluator, "execution_identity",
                          return_value={"backend": "none", "image": None}), \
             patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline",
                          return_value={"rows": [], "execution_environment": None}), \
             patch.object(self.runtime.evaluator, "evaluate",
                          return_value={"decision": "pass", "checks": {},
                                        "improvement": {"decision": "pass"}}):
            task, run = self.claim()
            self.runtime.process(run)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "awaiting_approval", row["result"])
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("implementation"), 1)

    def test_acceptance_baseline_check_failure_still_evaluates_candidate(self):
        """基线验收断言失败是有效证据，不能误当环境故障跳过候选评估。"""
        baseline_started = threading.Event()

        class HighRisk(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                if role == "implementation":
                    self_test.assertTrue(baseline_started.wait(5), "baseline should finish during implementation")
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                return result

        self_test = self
        self.runtime.agent = HighRisk()
        baseline = {"decision": "fail", "reason": "Baseline acceptance check failed",
                    "rows": [{"name": "new behavior", "passed": False}],
                    "execution_environment": None}
        candidate_evaluation = {"decision": "fail", "reason": "Candidate acceptance check failed",
                                "checks": {"acceptance": [{"name": "new behavior", "passed": False}]}}

        def evaluate_baseline(*args, **kwargs):
            baseline_started.set()
            return baseline

        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch.object(self.runtime.evaluator, "execution_identity", return_value=None), \
             patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline", side_effect=evaluate_baseline), \
             patch.object(self.runtime.evaluator, "evaluate", return_value=candidate_evaluation) as evaluate:
            task, run = self.claim("acceptance baseline assertion failure")
            self.runtime.process(run)

        evaluate.assert_called_once()
        self.assertEqual(evaluate.call_args.kwargs["acceptance_baseline"], baseline)
        self.assertEqual([role for role, _ in self.runtime.agent.roles].count("implementation"), 1)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        result = json.loads(row["result"])
        self.assertEqual(row["state"], "failed", row["result"])
        self.assertEqual(result["failure"]["code"], "checks")
        self.assertNotEqual(result["failure"]["code"], "environment")
        self.assertEqual(result["reason"], "Candidate acceptance check failed")
        self.assertNotIn("review", [role for role, _ in self.runtime.agent.roles])

    def test_environment_setup_rewriting_tracked_file_stops_before_planning(self):
        """准备命令改写 tracked 文件时点名 setup，并在任何付费调用前收尾。"""
        (self.repo / "package-lock.json").write_text('{"lockfileVersion": 2}\n')
        git(self.repo, "add", "package-lock.json")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost",
            "commit", "--quiet", "-m", "lockfile")
        self.runtime.configure({"environment": {"setup": [
            {"name": "refresh lockfile", "cwd": ".", "argv": ["refresh-lockfile"]}]}}, self.project)

        def setup(_sandbox, check, workspace, *args, **kwargs):
            (Path(workspace) / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
            return {"argv": check["argv"], "name": check["name"], "exit_code": 0, "stdout": "",
                    "stderr": "", "seconds": 0.01, "error": None}

        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch("adaptive_rsi.process.Sandbox.check", autospec=True, side_effect=setup):
            task, run = self.claim()
            self.runtime.process(run)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        result = json.loads(row["result"])
        # 归因必须是准备命令，不是模型越界；且在任何规划/实现调用前就停。
        self.assertEqual(row["state"], "insufficient_evidence", result)
        self.assertEqual(result["failure"]["paths"], ["package-lock.json"])
        self.assertIn("setup", result["reason"].lower())
        self.assertNotIn("escaped planned scope", result["reason"])
        self.assertEqual(self.runtime.agent.roles, [])
        self.assertFalse((self.store.root / "runs" / run["id"] / "candidate.patch").exists())

    def test_environment_setup_writing_ignored_paths_still_plans(self):
        """setup 只写 .gitignore 覆盖的路径时照常进入规划，不误报也不进入补丁。"""
        (self.repo / ".gitignore").write_text("node_modules/\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost",
            "commit", "--quiet", "-m", "ignore dependencies")
        self.runtime.configure({"environment": {"setup": [
            {"name": "install dependencies", "cwd": ".", "argv": ["install-dependencies"]}]}}, self.project)

        def setup(_sandbox, check, workspace, *args, **kwargs):
            target = Path(workspace) / "node_modules/left-pad/package.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('{"name": "left-pad"}\n')
            return {"argv": check["argv"], "name": check["name"], "exit_code": 0, "stdout": "",
                    "stderr": "", "seconds": 0.01, "error": None}

        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch("adaptive_rsi.process.Sandbox.check", autospec=True, side_effect=setup), \
             patch.object(self.runtime.evaluator, "execution_identity",
                          return_value={"backend": "none", "image": None}), \
             patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline",
                          return_value={"rows": [], "execution_environment": None}), \
             patch.object(self.runtime.evaluator, "evaluate",
                          return_value={"decision": "pass", "checks": {},
                                        "improvement": {"decision": "pass"}}):
            task, run = self.claim()
            self.runtime.process(run)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "awaiting_approval", row["result"])
        roles = [role for role, _ in self.runtime.agent.roles]
        self.assertIn("planning", roles)
        self.assertIn("implementation", roles)
        patch_text = (self.store.root / "runs" / run["id"] / "candidate.patch").read_text()
        self.assertNotIn("left-pad", patch_text)

    def test_project_pause_still_ends_the_run_as_interrupted(self):
        """用户暂停/取消导致的 Cancelled 仍以 interrupted 收尾，与验收环境故障区分。"""
        class Pausing(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                if role == "implementation":
                    self_test.runtime.pause(self_test.project, True)
                return result
        self_test = self
        self.runtime.agent = Pausing()
        with patch('adaptive_rsi.readiness.inspect', return_value={'ready': True, 'items': []}), \
             patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline",
                          return_value={"rows": [], "execution_environment": None}):
            task, run = self.claim()
            self.runtime.process(run)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "interrupted", row["result"])
        # 用户停止不应伪装成环境故障诊断。
        self.assertNotIn("failure", json.loads(row["result"]))

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_sandbox_hides_controller_prevents_network_and_harness_writes(self):
        workspace = self.store.root / "runs" / "probe"
        workspace.mkdir(parents=True)
        secret = self.store.root / "holdout.txt"
        secret.write_text("protected")
        testfile = workspace / "fixed-test.txt"
        testfile.write_text("original")
        script = """import pathlib,socket
def denied(fn):
 try: fn()
 except OSError: return
 raise RuntimeError('isolation bypassed')
denied(lambda: pathlib.Path(%r).read_text())
denied(lambda: pathlib.Path(%r).write_text('tampered'))
denied(lambda: socket.create_connection(('127.0.0.1', 9), timeout=1))
print('isolated')
""" % (str(secret), str(testfile))
        check = {"name": "isolation", "argv": ["python3", "-c", script]}
        result = Sandbox(self.store.root, self.runtime.config(self.project)).check(check, workspace, protected=[testfile])
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(testfile.read_text(), "original")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_read_only_model_cannot_mutate_sealed_candidate(self):
        workspace = self.store.root / "runs" / "sealed-probe"
        output = workspace / ".rsi-agent"
        output.mkdir(parents=True)
        codefile = workspace / "code.py"
        codefile.write_text("original")
        script = """from pathlib import Path
try: Path(%r).write_text('tamper')
except PermissionError: pass
else: raise RuntimeError('readonly bypassed')
Path(%r).write_text('allowed output')
""" % (str(codefile), str(output / "result.txt"))
        args = Sandbox(self.store.root, self.runtime.config(self.project)).worker(
            ["python3", "-c", script], workspace, read_only=True, output_dir=output)
        result = run_process(args, cwd=workspace)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(codefile.read_text(), "original")

    def test_missing_checks_never_passes(self):
        evaluation = self.runtime.evaluator.evaluate(self.repo, self.repo, [], self.root / "eval", DEFAULTS)
        self.assertEqual(evaluation["decision"], "insufficient_evidence")

    def test_snapshot_excludes_future_fixes_and_git_objects(self):
        base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "calculator.py").write_text("def add(a, b):\n    return a + b\n")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--quiet", "-m", "hidden future solution")
        future = git(self.repo, "rev-parse", "HEAD")
        copy = snapshot(self.repo, self.root / "shallow-snapshot", base)
        self.assertEqual(git(copy, "rev-list", "--count", "HEAD"), "1")
        self.assertIn("a - b", (copy / "calculator.py").read_text())
        with self.assertRaises(RuntimeError):
            git(copy, "cat-file", "-e", future)

    def test_empty_suite_keeps_proposal_out_of_stable_strategy(self):
        self.runtime.pause(self.project, False)
        self.runtime.request(self.project, "evolve")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(run)
        self.assertEqual(self.store.query("SELECT * FROM candidates"), [])
        self.assertEqual(self.runtime.active_strategies(self.project), [])
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"],
                         "insufficient_evidence")

    def test_exhausted_holdout_exposure_gets_an_actionable_reason(self):
        self.runtime.configure({"evolution": {"enabled": True, "min_cases_per_split": 3,
                                              "max_holdout_uses": 3}}, self.project)
        now = time.time()
        for index, split in enumerate(["validation"] * 3 + ["holdout"] * 3):
            self.store.execute("INSERT INTO cases(id,project,family,split,spec,uses,created) "
                               "VALUES (?,?,?,?,?,?,?)",
                               ("case-" + str(index), self.project, "family-" + str(index), split, "{}", 3, now))
        project = self.runtime.project(self.project)
        result = Evolution(self.runtime).propose_and_evaluate(
            project, self.root / "workspace", self.root / "experiments",
            {"id": "exhausted-run", "config": encode(self.runtime.config(self.project))})
        self.assertEqual(result["status"], "insufficient_evidence")
        self.assertIn("fresh", result["reason"].lower())
        self.assertIn("import", result["reason"].lower())
        self.assertEqual(self.store.query("SELECT * FROM candidates"), [])
        self.assertEqual(self.runtime.agent.roles, [])
        self.assertEqual(self.store.query("SELECT * FROM calls"), [])

    def test_evolution_requires_fresh_holdout_before_paid_proposal(self):
        self.runtime.configure({"evolution": {"enabled": True}}, self.project)
        for split, uses in (("validation", 0), ("holdout", 1)):
            for index in range(3):
                case = f"{split}-{index}"
                spec = {"task": case + " task", "base": git(self.repo, "rev-parse", "HEAD"), "checks": CHECKS,
                        "source": "real", "signature": case, "repository": str(self.repo), "overlay": None}
                self.store.execute("INSERT INTO cases VALUES (?,?,?,?,?,?,?)",
                                   (case, self.project, case, split, encode(spec), uses, time.time()))
        result = Evolution(self.runtime).propose_and_evaluate(
            self.runtime.project(self.project), self.repo, self.root / "experiments",
            {"id": "fresh-run", "config": encode(self.runtime.config(self.project))})
        self.assertEqual(result["status"], "insufficient_evidence")
        self.assertIn("fresh", result["reason"].lower())
        self.assertEqual(self.runtime.agent.roles, [])
        self.assertEqual(self.store.query("SELECT * FROM calls"), [])
        self.assertEqual(self.store.query("SELECT * FROM candidates"), [])

    def test_case_families_cannot_leak_between_splits(self):
        manifest = {"family": "addition", "split": "validation", "repository": str(self.repo), "base": "HEAD",
                    "task": "Correct add", "checks": CHECKS, "source": "synthetic"}
        Evolution(self.runtime).import_case(self.project, manifest)
        with self.assertRaisesRegex(ValueError, "family"):
            Evolution(self.runtime).import_case(self.project, {**manifest, "split": "holdout"})
        with self.assertRaisesRegex(ValueError, "family"):
            Evolution(self.runtime).import_case(self.project, {**manifest, "family": "renamed", "split": "holdout"})
        self.assertEqual(len(self.store.query("SELECT * FROM tasks")), 0)

    def test_rollback_restores_parent_and_invalidates_skill(self):
        for candidate, parent, status in [("a", None, "superseded"), ("b", "a", "stable")]:
            self.store.execute("INSERT INTO candidates(id,project,kind,parent,status,content,created) VALUES (?,?,?,?,?,?,?)",
                               (candidate, self.project, "strategy", parent, status, "{}", time.time()))
        self.store.execute("INSERT INTO skills VALUES (?,?,?,?,?,?,?,?,?)",
                           (uid(), self.project, None, "verified", '["add"]', "lesson", '{"candidate":"b"}', time.time()+100, time.time()))
        self.runtime.rollback_strategy("b")
        self.assertEqual(self.runtime.active_strategies(self.project)[0]["id"], "a")
        self.assertEqual(self.runtime.memories(self.project, "add"), [])

    def test_manual_promotion_requires_ready_and_writes_verified_skill(self):
        content = {"guidance": "Reproduce arithmetic boundary cases before editing", "triggers": ["add"]}
        evidence = {"reason": "Repeated paired improvement", "trials": [{"case": "case-a"}]}
        for candidate, parent, status in [("old", None, "stable"), ("ready", "old", "ready"),
                                          ("evaluating", None, "evaluating")]:
            self.store.execute("INSERT INTO candidates(id,project,kind,parent,status,content,evidence,created) "
                               "VALUES (?,?,?,?,?,?,?,?)",
                               (candidate, self.project, "strategy", parent, status, encode(content),
                                encode(evidence), time.time()))
        result = self.runtime.promote_strategy("ready")
        self.assertEqual(result, {"candidate": "ready", "status": "stable"})
        promoted = self.store.one("SELECT * FROM candidates WHERE id='ready'")
        self.assertEqual(promoted["status"], "stable")
        self.assertIsNotNone(promoted["promoted"])
        self.assertEqual(json.loads(promoted["evidence"]), evidence, "manual promotion preserves evaluation evidence")
        self.assertEqual(self.store.one("SELECT status FROM candidates WHERE id='old'")["status"], "superseded")
        skill = self.store.one("SELECT * FROM skills")
        config = self.runtime.config(self.project)
        # 自动晋升与手动晋升使用同一种技能行（verified、30 天过期、含候选与配置指纹）。
        expected = Evolution.skill_values(self.project, "ready", content, config, skill["created"])
        self.assertEqual((skill["project"], skill["task"], skill["status"], skill["triggers"],
                          skill["content"], skill["evidence"], skill["expires"], skill["created"]),
                         expected[1:])
        self.assertAlmostEqual(skill["expires"] - skill["created"], 30 * 86400)
        self.assertEqual(json.loads(skill["evidence"]),
                         {"candidate": "ready", "config_hash": fingerprint(config)})
        self.assertEqual(promoted["parent"], "old", "promotion rebinds to the stable it replaced")
        self.assertEqual([item["id"] for item in self.runtime.active_strategies(self.project)], ["ready"])
        event = self.store.one("SELECT * FROM events WHERE kind='promotion' ORDER BY seq DESC")
        self.assertEqual(json.loads(event["data"]), {"candidate": "ready"})
        with self.assertRaisesRegex(ValueError, "Only a verified ready candidate can be promoted"):
            self.runtime.promote_strategy("ready")
        with self.assertRaisesRegex(ValueError, "Only a verified ready candidate can be promoted"):
            self.runtime.promote_strategy("evaluating")
        with self.assertRaisesRegex(ValueError, "Candidate not found"):
            self.runtime.promote_strategy("missing")
        self.runtime.rollback_strategy("ready")
        self.assertEqual([item["id"] for item in self.runtime.active_strategies(self.project)], ["old"])
        self.assertEqual(self.store.one("SELECT status FROM skills")["status"], "invalidated")
        self.assertEqual(len(self.store.query("SELECT * FROM skills")), 1)
        self.assertEqual(len(self.store.query("SELECT * FROM events WHERE kind='promotion'")), 1)

    def test_strategy_compatibility_excludes_proposer_but_includes_check_detection(self):
        config = self.runtime.config(self.project)
        self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                           "VALUES ('s',?,'strategy','stable','{}',?,?)",
                           (self.project, encode({'compatibility': compatibility(config)}), time.time()))
        self.runtime.configure({'models': {'evolution': {'model': 'new-proposer'}}}, self.project)
        changed = self.runtime.config(self.project)
        self.assertEqual(compatibility(config), compatibility(changed))
        self.assertEqual([item['id'] for item in self.runtime.active_strategies(self.project)], ['s'])
        self.assertNotEqual(Evolution(self.runtime).input_signature(self.project, config),
                            Evolution(self.runtime).input_signature(self.project, changed))
        self.runtime.configure({'detected_checks': False}, self.project)
        self.assertNotEqual(compatibility(config), compatibility(self.runtime.config(self.project)))
        self.assertEqual(self.runtime.active_strategies(self.project), [])

    def test_pending_and_policy_authorized_candidates_are_not_user_adoptions(self):
        created = time.time()
        self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                           "VALUES ('s',?,'strategy','stable','{}','{}',?)", (self.project, created))
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, 'Adoption')
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.execute("UPDATE runs SET strategy=? WHERE id=?",
                           (encode([{'id': 's', '_candidate_created': created}]), run['id']))
        self.runtime.queue_postprocess(run)
        result = {'evaluation': {'decision': 'pass'}, 'review': {'decision': 'pass'}, 'patch_hash': 'fixture'}
        self.store.transition(run['id'], 'awaiting_approval', result, True)
        self.runtime.drain_postprocess()
        def evidence():
            return json.loads(self.store.one("SELECT evidence FROM candidates WHERE id='s'")['evidence'])
        saved = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run['id'],))['result'])
        self.assertTrue(saved['pipeline_passed'])
        self.assertNotIn('user_adopted', saved)
        self.assertEqual(evidence(), {})
        self.runtime.deliver(run['id'], automatic=True)
        self.assertEqual(evidence(), {})
        self.runtime.deliver(run['id'])
        self.runtime.deliver(run['id'])
        self.assertEqual(evidence()['monitor']['passed'], 1)
        self.assertEqual(evidence()['observation_window']['runs'], [run['id']])
        approval = self.store.one("SELECT data FROM events WHERE run=? AND kind='delivery_approved'", (run['id'],))
        self.assertTrue(json.loads(approval['data'])['user_adopted'])

    def test_manual_promotion_rejects_incompatible_evidence_without_side_effects(self):
        content = {"guidance": "Check arithmetic boundaries", "triggers": ["add"]}
        previous = self.runtime.config(self.project)
        self.runtime.configure({"review": {"block_on": "high"}}, self.project)
        current = self.runtime.config(self.project)
        self.assertNotEqual(compatibility(previous), compatibility(current))
        for kind in ("strategy", "meta_strategy", "adapter"):
            for suffix, status, config in [("old", "stable", current), ("ready", "ready", previous)]:
                candidate = kind + "-" + suffix
                self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                                   "VALUES (?,?,?,?,?,?,?)",
                                   (candidate, self.project, kind, status, encode(content),
                                    encode({"compatibility": compatibility(config)}), time.time()))
            self.store.execute("INSERT INTO skills VALUES (?,?,?,?,?,?,?,?,?)",
                               Evolution.skill_values(self.project, kind + "-old", content, current, time.time()))
        before = {table: self.store.query("SELECT * FROM " + table) for table in ("candidates", "skills", "events")}
        active = self.runtime.active_strategies(self.project)
        memories = self.runtime.memories(self.project, "add")
        self.assertEqual(len(active), 3)
        self.assertTrue(memories)
        for kind in ("strategy", "meta_strategy", "adapter"):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(ValueError, "^Candidate evidence is incompatible with current configuration$"):
                    self.runtime.promote_strategy(kind + "-ready")
                for table, rows in before.items():
                    self.assertEqual(self.store.query("SELECT * FROM " + table), rows, table)
                self.assertEqual(self.runtime.active_strategies(self.project), active)
                self.assertEqual(self.runtime.memories(self.project, "add"), memories)

    def test_manual_promotion_uses_active_strategy_compatibility_rules(self):
        previous = self.runtime.config(self.project)
        self.runtime.configure({"schedule": {"light_minutes": 600}}, self.project)
        current = self.runtime.config(self.project)
        self.assertNotEqual(fingerprint(previous), fingerprint(current))
        self.assertEqual(compatibility(previous), compatibility(current))
        for candidate, evidence in [("matching", {"compatibility": compatibility(previous)}),
                                    ("legacy", {}), ("null", {"compatibility": None}),
                                    ("empty", {"compatibility": ""})]:
            with self.subTest(candidate=candidate):
                evidence["config_hash"] = fingerprint(previous)
                self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                                   "VALUES (?,?,?,?,?,?,?)",
                                   (candidate, self.project, "strategy", "ready",
                                    encode({"guidance": "Check arithmetic boundaries", "triggers": ["add"]}),
                                    encode(evidence), time.time()))
                self.assertEqual(self.runtime.promote_strategy(candidate),
                                 {"candidate": candidate, "status": "stable"})
                self.assertEqual([item["id"] for item in self.runtime.active_strategies(self.project)], [candidate])
                self.assertEqual(json.loads(self.store.one("SELECT evidence FROM candidates WHERE id=?",
                                                          (candidate,))["evidence"]), evidence)

    def test_auto_activation_rebinds_parent_and_persists_evidence(self):
        content = {"guidance": "Check arithmetic boundaries", "triggers": ["add"]}
        for candidate, status, created in [("a", "stable", 1), ("auto", "evaluating", 2)]:
            self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                               "VALUES (?,?,?,?,?,?,?)",
                               (candidate, self.project, "strategy", status, encode(content), "{}", created))
        evidence = {"decision": "pass", "trials": [{"case": "case-a"}]}
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            parent = Evolution.activate(db, "auto", now, evidence)
        self.assertEqual(parent, "a")
        row = self.store.one("SELECT * FROM candidates WHERE id='auto'")
        self.assertEqual((row["status"], row["parent"], row["promoted"]), ("stable", "a", now))
        self.assertEqual(json.loads(row["evidence"]), evidence)
        self.assertEqual(self.store.one("SELECT status FROM candidates WHERE id='a'")["status"], "superseded")

    def test_consecutive_manual_promotions_roll_back_through_previous_stables(self):
        content = {"guidance": "Check arithmetic boundaries", "triggers": ["add"]}
        for candidate, status, created in [("a", "stable", 1), ("r1", "ready", 2), ("r2", "ready", 3)]:
            self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                               "VALUES (?,?,?,?,?,?,?)",
                               (candidate, self.project, "strategy", status, encode(content), "{}", created))
        self.runtime.promote_strategy("r1")
        self.assertEqual(self.store.one("SELECT parent FROM candidates WHERE id='r1'")["parent"], "a")
        self.runtime.promote_strategy("r2")
        self.assertEqual(self.store.one("SELECT parent FROM candidates WHERE id='r2'")["parent"], "r1")
        self.assertEqual([item["id"] for item in self.runtime.active_strategies(self.project)], ["r2"])
        self.runtime.rollback_strategy("r2")
        self.assertEqual([item["id"] for item in self.runtime.active_strategies(self.project)], ["r1"])
        self.runtime.rollback_strategy("r1")
        self.assertEqual([item["id"] for item in self.runtime.active_strategies(self.project)], ["a"])

    def test_two_manual_promotions_without_prior_stable_roll_back_to_the_first(self):
        content = {"guidance": "Check arithmetic boundaries", "triggers": ["add"]}
        for candidate, created in [("r1", 1), ("r2", 2)]:
            self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                               "VALUES (?,?,?,?,?,?,?)",
                               (candidate, self.project, "strategy", "ready", encode(content), "{}", created))
        self.runtime.promote_strategy("r1")
        self.assertIsNone(self.store.one("SELECT parent FROM candidates WHERE id='r1'")["parent"])
        self.runtime.promote_strategy("r2")
        self.assertEqual(self.store.one("SELECT parent FROM candidates WHERE id='r2'")["parent"], "r1")
        self.runtime.rollback_strategy("r2")
        self.assertEqual([item["id"] for item in self.runtime.active_strategies(self.project)], ["r1"])
        self.assertEqual(self.store.one("SELECT status FROM candidates WHERE id='r1'")["status"], "stable")

    def test_manual_promotion_rejects_invalid_project_kind_and_content(self):
        self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                           "VALUES ('missing-project','absent','strategy','ready',?,?,?)",
                           (encode({"guidance": "g", "triggers": []}), '{}', time.time()))
        with self.assertRaisesRegex(ValueError, "Project not found"):
            self.runtime.promote_strategy("missing-project")
        self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                           "VALUES ('bad-kind',?,'other','ready',?,?,?)",
                           (self.project, encode({"guidance": "g", "triggers": []}), '{}', time.time()))
        with self.assertRaisesRegex(ValueError, "Unknown candidate kind"):
            self.runtime.promote_strategy("bad-kind")
        self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                           "VALUES ('bad-content',?,'strategy','ready',?,?,?)",
                           (self.project, encode({"guidance": " ", "triggers": []}), '{}', time.time()))
        with self.assertRaisesRegex(ValueError, "Candidate content is incomplete"):
            self.runtime.promote_strategy("bad-content")
        self.assertEqual(self.store.query("SELECT * FROM skills"), [])
        self.assertEqual(self.store.query("SELECT * FROM events WHERE kind='promotion'"), [])

    def test_manual_promotion_is_idempotent_under_concurrent_clicks(self):
        content = {"guidance": "Reproduce arithmetic boundary cases before editing", "triggers": ["add"]}
        self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                           "VALUES ('race',?,'strategy','ready',?,?,?)",
                           (self.project, encode(content), encode({"reason": "verified"}), time.time()))
        barrier = threading.Barrier(4)
        def click():
            barrier.wait()
            try:
                return self.runtime.promote_strategy("race")
            except ValueError as exc:
                return str(exc)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: click(), range(4)))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1, results)
        self.assertEqual([result for result in results if isinstance(result, str)],
                         ["Only a verified ready candidate can be promoted"] * 3)
        self.assertEqual(self.store.one("SELECT status FROM candidates WHERE id='race'")["status"], "stable")
        self.assertIsNone(self.store.one("SELECT parent FROM candidates WHERE id='race'")["parent"])
        self.assertEqual(len(self.store.query("SELECT * FROM skills")), 1)
        self.assertEqual(len(self.store.query("SELECT * FROM events WHERE kind='promotion'")), 1)

    def test_github_sync_uses_incremental_cursor_dedupes_and_closes(self):
        config = merge(self.runtime.config(self.project), {"github": {"repository": "owner/repo"}})
        issue = {"number": 1, "title": "Fix addition", "body": "task data", "labels": [], "state": "OPEN", "updated_at": "2099-10-19", "html_url": "https://github.com/owner/repo/issues/1"}
        calls = []
        def gh(args, **kwargs):
            calls.append(args)
            return json.dumps([issue]) if args[1] == "api" else "[]"
        with patch("adaptive_rsi.runtime.checked", side_effect=gh):
            self.runtime.sync_issues(self.runtime.project(self.project), config)
            self.runtime.sync_issues(self.runtime.project(self.project), config)
            self.assertEqual(len(self.store.query("SELECT * FROM tasks WHERE source='issue'")), 1)
            self.assertIn("page=1", [args for args in calls if args[1] == "api"][1])
            self.assertTrue(self.store.setting("issue-sync:" + self.project)["since"])
            self.store.execute("UPDATE tasks SET state='deferred' WHERE source='issue'")
            issue["state"] = "CLOSED"
            self.runtime.sync_issues(self.runtime.project(self.project), config)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE source='issue'")["state"], "obsolete")

    def test_pr_metadata_failure_keeps_cache_and_does_not_fail_issue_sync(self):
        config = merge(self.runtime.config(self.project), {"github": {"repository": "owner/repo"}})
        self.store.put_setting("prs:" + self.project, [{"number": 7, "title": "cached"}])
        def gh(args, **kwargs):
            if args[:3] == ["gh", "pr", "list"]:
                raise RuntimeError("gh: rate limited")
            return "[]"
        with patch("adaptive_rsi.runtime.checked", side_effect=gh):
            self.runtime.sync_issues(self.runtime.project(self.project), config)
        # Issue 同步已成功落库；PR 缓存保留旧值并记录不可用事件，run 不被判失败。
        self.assertTrue(self.store.setting("issue-sync:" + self.project)["since"])
        self.assertEqual(self.store.setting("prs:" + self.project), [{"number": 7, "title": "cached"}])
        events = self.store.query("SELECT message FROM events WHERE kind='prs_unavailable'")
        self.assertEqual(len(events), 1)
        self.assertIn("rate limited", events[0]["message"])

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_paired_evolution_promotes_retrieves_and_rolls_back_verified_guidance(self):
        second = fixture(self.root / "multiply")
        (second / "calculator.py").write_text("def multiply(a, b):\n    return a / b\n")
        (second / "tests/test_calculator.py").write_text("import unittest\nfrom calculator import multiply\nclass Regression(unittest.TestCase):\n    def test_multiply(self):\n        self.assertEqual(multiply(2, 3), 6)\n")
        git(second, "add", ".")
        git(second, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--quiet", "-m", "independent multiply defect")
        cases = [("addition", "validation", self.repo, "Correct addition"),
                 ("multiply", "holdout", second, "Protected multiply acceptance task")]
        for index, (name, expression, expected) in enumerate([
                ("subtract", "a + b", "-1"), ("divide", "a * b", "2 / 3"),
                ("maximum", "min(a, b)", "3"), ("minimum", "max(a, b)", "2")]):
            repo = fixture(self.root / name)
            (repo / "calculator.py").write_text("def " + name + "(a, b):\n    return " + expression + "\n")
            (repo / "tests/test_calculator.py").write_text("import unittest\nfrom calculator import " + name +
                "\nclass Regression(unittest.TestCase):\n    def test_operation(self):\n        self.assertEqual(" + name + "(2, 3), " + expected + ")\n")
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", name)
            cases.append((name, "validation" if index % 2 else "holdout", repo, "Correct " + name))
        for family, split, repo, text in cases:
            Evolution(self.runtime).import_case(self.project, {"family": family, "split": split,
                "repository": str(repo), "base": "HEAD", "task": text, "checks": CHECKS, "source": "synthetic"})
        store = self.store
        proposal_prompts = []
        class GuidedProvider(FakeAgent):
            reject_reviews = False
            def invoke(self, role, prompt, workspace, project, run, config, cancel=None, protected=()):
                call = store.reserve_call(project, run, role, config["models"][role], config)
                store.execute("UPDATE calls SET state='completed',tokens=100 WHERE id=?", (call,))
                if role == "evolution":
                    proposal_prompts.append(prompt)
                    return super().invoke(role, prompt, workspace, project, run, config, cancel, protected)
                if role == "implementation":
                    if "Reproduce arithmetic boundary cases before editing" in prompt:
                        path = workspace / "calculator.py"
                        function = path.read_text().split("(")[0].split()[1]
                        expression = {"add": "a + b", "multiply": "a * b", "subtract": "a - b", "divide": "a / b",
                                      "maximum": "max(a, b)", "minimum": "min(a, b)"}[function]
                        path.write_text("def " + function + "(a, b):\n    return " + expression + "\n")
                    (workspace / "tests/test_strategy_regression.py").write_text(
                        (workspace / "tests/test_calculator.py").read_text())
                    return {"summary": "Applied supplied strategy"}
                result = super().invoke(role, prompt, workspace, project, run, config, cancel, protected)
                if role == "acceptance":
                    function = (workspace / "calculator.py").read_text().split("(")[0].split()[1]
                    expected = {"add": "5", "multiply": "6", "subtract": "-1", "divide": "2 / 3", "maximum": "3", "minimum": "2"}[function]
                    result["files"][0]["content"] = "from calculator import " + function + "\nassert " + function + "(2, 3) == " + expected + "\n"
                if role == "review" and self.reject_reviews:
                    result["assessments"][2]["decision"] = "fail"
                return result
        self.runtime.agent = GuidedProvider()
        self.runtime.configure({"limits": {"daily_calls": 400, "run_seconds": 1800},
                                "evolution": {"enabled": True, "min_cases_per_split": 3, "max_calls": 200,
                                              "allow_synthetic_promotion": True,
                                              "repeats": 2, "max_cost_ratio": 10}}, self.project)
        self.runtime.pause(self.project, False)
        self.runtime.request(self.project, "evolve")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(run)
        candidates = self.store.query("SELECT * FROM candidates")
        self.assertEqual(candidates[0]["status"], "stable", candidates)
        self.assertNotIn("Protected multiply acceptance task", proposal_prompts[0])
        self.assertEqual(len(json.loads(candidates[0]["evidence"])["trials"]), 12)
        self.assertEqual(len(self.runtime.memories(self.project, "add")), 1)
        # Promotion requires previously unused holdout cases; importing fresh ones
        # re-arms a second experiment without weakening the freshness contract.
        for name, expression, expected in [("subtract", "a - b", "-1"), ("divide", "a / b", "2 / 3"),
                                           ("maximum", "max(a, b)", "3")]:
            repo = fixture(self.root / ("fresh-" + name))
            (repo / "calculator.py").write_text("def " + name + "(a, b):\n    return " + expression + "\n")
            (repo / "tests/test_calculator.py").write_text("import unittest\nfrom calculator import " + name +
                "\nclass Regression(unittest.TestCase):\n    def test_operation(self):\n        self.assertEqual(" +
                name + "(2, 3), " + expected + ")\n")
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "fresh " + name)
            Evolution(self.runtime).import_case(self.project, {"family": "fresh-" + name, "split": "holdout",
                "repository": str(repo), "base": "HEAD", "task": "Fresh " + name,
                "checks": CHECKS, "source": "synthetic"})
        self.runtime.agent.reject_reviews = True
        self.runtime.request(self.project, "evolve")
        rejected_run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(rejected_run)
        rejected = self.store.one("SELECT * FROM candidates WHERE id<>?", (candidates[0]["id"],))
        self.assertNotEqual(rejected["status"], "stable")
        evidence = json.loads(rejected["evidence"])
        self.assertTrue(evidence["trials"])
        self.assertTrue(all(not trial["candidate"]["pass"] and trial["candidate"]["review"]["decision"] == "fail" for trial in evidence["trials"]))
        self.runtime.configure({"models": {"implementation": {"model": "another-model"}}}, self.project)
        self.assertEqual(self.runtime.active_strategies(self.project), [])
        self.assertEqual(self.runtime.memories(self.project, "add"), [])
        self.runtime.configure({"models": {"implementation": {"model": "gpt-6-luna"}}}, self.project)
        self.assertEqual(len(self.runtime.active_strategies(self.project)), 1)
        self.store.execute("UPDATE runs SET strategy=? WHERE id=?", (encode([{"id": candidates[0]["id"]}]), run["id"]))
        # Monitoring is tied to the actual run's strategy and execution compatibility.
        self.store.execute("UPDATE runs SET config=? WHERE id=?", (encode(self.runtime.config(self.project)), run["id"]))
        self.runtime.monitor_strategy(self.project, False, run, attributable=True)
        self.assertEqual(self.runtime.active_strategies(self.project), [])
        self.assertEqual(self.runtime.memories(self.project, "add"), [])

    def test_failure_monitor_recovers_after_restart(self):
        config = self.runtime.config(self.project)
        self.store.execute('INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,?,?,?,?)',
                           ('recovery-candidate', self.project, 'strategy', 'stable', '{}',
                            encode({'monitor': {'passed': 0, 'failed': 0, 'runs': []}}), time.time()))
        task_id, run = self.claim('failure monitor restart')
        self.store.execute('UPDATE runs SET strategy=? WHERE id=?',
                           (encode([{'id': 'recovery-candidate'}]), run['id']))
        task = self.store.one('SELECT * FROM tasks WHERE id=?', (task_id,))
        check = {'name': 'regression', 'argv': ['true'], 'cwd': '.'}
        result = {'decision': 'fail', 'evaluation': {'checks': {
            'baseline': [{**check, 'passed': True}], 'candidate': [{**check, 'passed': False}]}}}
        with patch.object(self.runtime, 'monitor_strategy', side_effect=RuntimeError('injected monitor failure')):
            with self.assertRaisesRegex(RuntimeError, 'injected monitor failure'):
                self.runtime.finish_failure(run, task, result, config)
        self.assertEqual(self.store.one('SELECT state FROM runs WHERE id=?', (run['id'],))['state'], 'failed')
        self.runtime.close()
        self.store = Store(self.root / 'controller')
        self.runtime = Runtime(self.store, self.agent)
        updater = patch.object(self.runtime.updates, 'tick')
        updater.start()
        self.addCleanup(updater.stop)
        self.runtime.start(paused=True)
        deadline = time.monotonic() + 7
        while time.monotonic() < deadline:
            row = self.store.one("SELECT status,evidence FROM candidates WHERE id='recovery-candidate'")
            if row['status'] == 'rolled_back':
                break
            time.sleep(0.05)
        self.assertEqual(row['status'], 'rolled_back')
        self.assertEqual(json.loads(row['evidence'])['monitor']['failed'], 1)
        self.assertEqual(len(self.store.query("SELECT seq FROM events WHERE kind='rollback'")), 1)

    def test_failure_outbox_and_terminal_transition_are_atomic(self):
        import sqlite3
        config = self.runtime.config(self.project)
        task_id, run = self.claim('outbox insert failure')
        task = self.store.one('SELECT * FROM tasks WHERE id=?', (task_id,))
        self.store.execute("CREATE TRIGGER reject_monitor_outbox BEFORE INSERT ON failure_monitor_outbox "
                           "BEGIN SELECT RAISE(ABORT,'outbox unavailable'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'outbox unavailable'):
            self.runtime.finish_failure(run, task, {'decision': 'fail'}, config)
        self.assertIsNone(self.store.one('SELECT ended FROM runs WHERE id=?', (run['id'],))['ended'])
        self.assertEqual(self.store.query('SELECT * FROM failure_monitor_outbox'), [])
        self.store.execute('DROP TRIGGER reject_monitor_outbox')
        self.runtime.finish_failure(run, task, {'decision': 'fail'}, config)
        self.assertEqual(self.store.one('SELECT state FROM runs WHERE id=?', (run['id'],))['state'], 'failed')

    def test_cancelled_failure_does_not_create_monitor_outbox(self):
        config = self.runtime.config(self.project)
        task_id, run = self.claim('cancelled failure')
        self.store.execute("UPDATE tasks SET state='cancelled' WHERE id=?", (task_id,))
        task = self.store.one('SELECT * FROM tasks WHERE id=?', (task_id,))
        self.runtime.finish_failure(run, task, {'decision': 'fail'}, config)
        self.assertEqual(self.store.one('SELECT state FROM runs WHERE id=?', (run['id'],))['state'], 'cancelled')
        self.assertEqual(self.store.query('SELECT * FROM failure_monitor_outbox'), [])

    def test_failure_outbox_retry_rolls_back_all_effects_and_deduplicates(self):
        import sqlite3
        config = self.runtime.config(self.project)
        evidence = {'monitor': {'passed': 0, 'failed': 0, 'runs': []}}
        self.store.execute('INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,?,?,?,?)',
                           ('outbox-candidate', self.project, 'strategy', 'stable', '{}', encode(evidence), time.time()))
        task_id, run = self.claim('outbox retry')
        self.store.execute('UPDATE runs SET strategy=? WHERE id=?', (encode([{'id': 'outbox-candidate'}]), run['id']))
        task = self.store.one('SELECT * FROM tasks WHERE id=?', (task_id,))
        check = {'name': 'regression', 'argv': ['true'], 'cwd': '.'}
        result = {'decision': 'fail', 'evaluation': {'checks': {
            'baseline': [{**check, 'passed': True}], 'candidate': [{**check, 'passed': False}]}}}
        self.store.execute("CREATE TRIGGER reject_outbox_ack BEFORE DELETE ON failure_monitor_outbox "
                           "BEGIN SELECT RAISE(ABORT,'ack unavailable'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'ack unavailable'):
            self.runtime.finish_failure(run, task, result, config)
        row = self.store.one("SELECT status,evidence FROM candidates WHERE id='outbox-candidate'")
        self.assertEqual(row['status'], 'stable')
        self.assertEqual(json.loads(row['evidence']), evidence)
        self.assertEqual(len(self.store.query('SELECT * FROM failure_monitor_outbox')), 1)
        self.assertEqual(self.store.query("SELECT seq FROM events WHERE kind='rollback'"), [])
        self.store.execute('DROP TRIGGER reject_outbox_ack')
        self.runtime.drain_failure_monitors()
        self.runtime.drain_failure_monitors()
        self.runtime.monitor_strategy(self.project, False, run, attributable=True)
        row = self.store.one("SELECT status,evidence FROM candidates WHERE id='outbox-candidate'")
        self.assertEqual(row['status'], 'rolled_back')
        self.assertEqual(json.loads(row['evidence'])['monitor']['failed'], 1)
        self.assertEqual(len(self.store.query("SELECT seq FROM events WHERE kind='rollback'")), 1)
        self.assertEqual(self.store.query('SELECT * FROM failure_monitor_outbox'), [])

    def test_shared_failure_outbox_retries_all_candidates_together(self):
        config = self.runtime.config(self.project)
        evidence = {'monitor': {'passed': 0, 'failed': 0, 'runs': []}}
        for candidate in ('outbox-a', 'outbox-b'):
            self.store.execute('INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,?,?,?,?)',
                               (candidate, self.project, 'strategy', 'stable', '{}', encode(evidence), time.time()))
        task_id, run = self.claim('shared outbox retry')
        self.store.execute('UPDATE runs SET strategy=? WHERE id=?',
                           (encode([{'id': 'outbox-a'}, {'id': 'outbox-b'}]), run['id']))
        task = self.store.one('SELECT * FROM tasks WHERE id=?', (task_id,))
        check = {'name': 'regression', 'argv': ['true'], 'cwd': '.'}
        result = {'decision': 'fail', 'evaluation': {'checks': {
            'baseline': [{**check, 'passed': True}], 'candidate': [{**check, 'passed': False}]}}}
        with patch.object(self.runtime, 'monitor_strategy', side_effect=RuntimeError('crash')):
            with self.assertRaisesRegex(RuntimeError, 'crash'):
                self.runtime.finish_failure(run, task, result, config)
        self.store.execute("CREATE TRIGGER reject_second BEFORE UPDATE OF evidence ON candidates "
                           "WHEN NEW.id='outbox-b' BEGIN SELECT RAISE(ABORT,'second candidate'); END")
        self.runtime.drain_failure_monitors()
        for candidate in ('outbox-a', 'outbox-b'):
            row = self.store.one('SELECT evidence,status FROM candidates WHERE id=?', (candidate,))
            self.assertEqual(json.loads(row['evidence']), evidence)
            self.assertEqual(row['status'], 'stable')
        self.assertEqual(self.store.query("SELECT seq FROM events WHERE kind='strategy_inconclusive'"), [])
        self.assertEqual(len(self.store.query('SELECT run FROM failure_monitor_outbox')), 1)
        self.store.execute('DROP TRIGGER reject_second')
        self.runtime.drain_failure_monitors()
        self.runtime.drain_failure_monitors()
        for candidate in ('outbox-a', 'outbox-b'):
            row = self.store.one('SELECT evidence,status FROM candidates WHERE id=?', (candidate,))
            self.assertEqual(json.loads(row['evidence'])['monitor']['failed'], 1)
            self.assertEqual(row['status'], 'stable')
        self.assertEqual(len(self.store.query("SELECT seq FROM events WHERE kind='strategy_inconclusive'")), 1)
        self.assertEqual(self.store.query('SELECT run FROM failure_monitor_outbox'), [])

    def test_process_failure_kinds_reach_failure_monitor_through_evaluator(self):
        class HighRisk(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                result = super().invoke(role, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                return result

        self.runtime.agent = HighRisk()
        config = self.runtime.config(self.project)
        environment = {"backend": "stub", "image": None}
        cases = [
            ("timeout", -9, "Command timed out", "", "timeout"),
            ("execution_error", 2, "Runner exited unexpectedly", "RuntimeError: child process failed", "exit"),
            ("assertion", 1, None, "AssertionError: expected 5, received -1", "exit"),
        ]
        for kind, exit_code, error, stderr, error_kind in cases:
            with self.subTest(kind=kind):
                candidate_id = "failure-" + kind
                self.store.execute(
                    "INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,?,?,?,?)",
                    (candidate_id, self.project, "strategy", "stable", "{}",
                     encode({"monitor": {"passed": 0, "failed": 0, "runs": []}}), time.time()),
                )

                def check(_sandbox, spec, workspace, *args, **kwargs):
                    failed = (Path(workspace).name in {"candidate", "candidate_full"} and
                              spec["name"] == "real unittest regression")
                    return {"name": spec["name"], "argv": spec["argv"],
                            "exit_code": exit_code if failed else 0, "stdout": "",
                            "stderr": stderr if failed else "Ran 1 test\nOK\n",
                            "seconds": 0.01, "error": error if failed else None,
                            "error_kind": error_kind if failed else None}

                baseline = {"decision": "pass", "rows": [], "execution_environment": environment}
                with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}), \
                     patch.object(self.runtime.evaluator, "_execution_environment",
                                  return_value=(config, environment)), \
                     patch.object(self.runtime.evaluator, "execution_identity", return_value=environment), \
                     patch.object(self.runtime.evaluator, "evaluate_acceptance_baseline", return_value=baseline), \
                     patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=check):
                    task_id, run = self.claim("Production failure evidence: " + kind)
                    self.runtime.process(run)

                row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
                result = json.loads(row["result"])
                evaluation = result["evaluation"]
                failed_row = next(item for item in evaluation["checks"]["candidate_full"]
                                  if item["name"] == "real unittest regression")
                self.assertEqual(row["state"], "failed", row["result"])
                self.assertFalse(failed_row["passed"])
                self.assertEqual(failed_row["error"], error)
                self.assertEqual(failed_row["error_kind"], error_kind)
                self.assertEqual(result["decision"], "fail")
                candidate = self.store.one("SELECT status,evidence FROM candidates WHERE id=?", (candidate_id,))
                self.assertEqual(candidate["status"], "rolled_back")
                monitor = json.loads(candidate["evidence"])["monitor"]
                self.assertEqual(monitor["failed"], 1)
                self.assertEqual(monitor["runs"], [run["id"]])
                self.assertEqual(self.store.query(
                    "SELECT * FROM failure_monitor_outbox WHERE run=?", (run["id"],)), [])

    def test_duplicate_check_identity_does_not_hide_regression(self):
        config = self.runtime.config(self.project)
        candidate = "duplicate-check-identity"
        evidence = {"monitor": {"passed": 0, "failed": 0, "runs": []}}
        self.store.execute(
            "INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,?,?,?,?)",
            (candidate, self.project, "strategy", "stable", "{}", encode(evidence), time.time()),
        )
        task_id, run = self.claim("duplicate check identity")
        self.store.execute("UPDATE runs SET strategy=?,config=? WHERE id=?",
                           (encode([{"id": candidate}]), encode(config), run["id"]))
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        duplicate = {"name": "same", "argv": ["true"], "cwd": "."}
        result = {"decision": "fail", "evaluation": {"checks": {
            "baseline": [{**duplicate, "passed": True}],
            "candidate": [{**duplicate, "passed": False}, {**duplicate, "passed": True}],
        }}}
        self.runtime.finish_failure(run, task, result, config)

        row = self.store.one("SELECT status,evidence FROM candidates WHERE id=?", (candidate,))
        self.assertEqual(row["status"], "rolled_back")
        self.assertEqual(json.loads(row["evidence"])["monitor"]["failed"], 1)
        self.assertEqual(len(self.store.query("SELECT seq FROM events WHERE kind='rollback'")), 1)

    def test_unattributable_shared_failure_is_recorded_before_outbox_ack(self):
        evidence = {'monitor': {'passed': 0, 'failed': 0, 'runs': []}}
        for candidate in ('shared-a', 'shared-b', 'not-in-run'):
            self.store.execute('INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,?,?,?,?)',
                               (candidate, self.project, 'strategy', 'stable', '{}', encode(evidence), time.time()))
        task_id, run = self.claim('unattributable shared failure')
        self.store.execute('UPDATE runs SET strategy=? WHERE id=?',
                           (encode([{'id': 'shared-b'}, {'id': 'shared-a'}]), run['id']))
        task = self.store.one('SELECT * FROM tasks WHERE id=?', (task_id,))

        self.runtime.finish_failure(run, task, {'decision': 'fail', 'reason': 'execution error'},
                                    self.runtime.config(self.project))

        self.assertEqual(self.store.query('SELECT * FROM failure_monitor_outbox'), [])
        for candidate in ('shared-a', 'shared-b'):
            row = self.store.one('SELECT status,evidence FROM candidates WHERE id=?', (candidate,))
            monitor = json.loads(row['evidence'])['monitor']
            self.assertEqual(row['status'], 'stable')
            self.assertEqual(monitor['failed'], 1)
            self.assertEqual(monitor['shared_failed'], 1)
            self.assertEqual(monitor['attribution'], 'shared')
            self.assertEqual(monitor['runs'], [run['id']])
        unrelated = json.loads(self.store.one("SELECT evidence FROM candidates WHERE id='not-in-run'")['evidence'])
        self.assertEqual(unrelated, evidence)
        inconclusive = self.store.query("SELECT data FROM events WHERE kind='strategy_inconclusive' AND run=?",
                                        (run['id'],))
        self.assertEqual(len(inconclusive), 1)
        self.assertEqual(json.loads(inconclusive[0]['data'])['attribution'], 'shared')

    def test_failure_outbox_batches_do_not_starve_later_entries(self):
        with self.store.connect() as db:
            for number in range(101):
                run_id = 'pending-%03d' % number
                db.execute("INSERT INTO runs(id,project,state,ended) VALUES (?,?,'failed',1)",
                           (run_id, self.project))
                db.execute('INSERT INTO failure_monitor_outbox(run,project,attributable,created) VALUES (?,?,1,?)',
                           (run_id, self.project, number))
        # A failed consumer leaves rows in place; the next batch still reaches later work.
        with patch.object(self.runtime, '_consume_failure_monitor', side_effect=RuntimeError('unavailable')) as consume, \
                patch.object(self.store, 'event'):
            self.runtime.drain_failure_monitors()
            self.assertEqual(consume.call_count, 100)
            self.runtime.drain_failure_monitors()
            self.assertEqual(consume.call_args.args[0], 'pending-100')
            self.runtime.drain_failure_monitors()
            self.assertEqual(consume.call_args.args[0], 'pending-099')
    def test_failure_monitor_ignores_candidate_promoted_after_run_started(self):
        config = self.runtime.config(self.project)
        evidence = {"monitor": {"passed": 0, "failed": 0, "runs": []}}
        for candidate, status, content in (("run-strategy", "stable", "{}"),
                                           ("promoted-during-run", "ready",
                                            encode({"guidance": "new", "triggers": []}))):
            self.store.execute(
                "INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,?,?,?,?)",
                (candidate, self.project, "strategy", status, content, encode(evidence), time.time()),
            )
        task_id, run = self.claim("strategy promoted during run")
        strategies, generations = self.runtime._active_strategy_snapshot(self.project, config)
        recorded = [{**strategy, "_candidate_created": generations[strategy["id"]]}
                    for strategy in strategies]
        self.store.execute("UPDATE runs SET strategy=?,config=? WHERE id=?",
                           (encode(recorded), encode(config), run["id"]))
        self.runtime.promote_strategy("promoted-during-run")
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        check = {"name": "same", "argv": ["true"], "cwd": "."}
        result = {"decision": "fail", "evaluation": {"checks": {
            "baseline": [{**check, "passed": True}],
            "candidate": [{**check, "passed": False}],
        }}}

        self.runtime.finish_failure(run, task, result, config)

        promoted = self.store.one("SELECT status,evidence FROM candidates WHERE id='promoted-during-run'")
        self.assertEqual(promoted["status"], "stable")
        self.assertEqual(json.loads(promoted["evidence"])["monitor"]["failed"], 0)
        self.assertEqual(self.store.query("SELECT seq FROM events WHERE kind='rollback'"), [])

    def test_failure_monitor_ignores_reused_candidate_id_created_after_run_started(self):
        config = self.runtime.config(self.project)
        candidate = "reused-after-run-start"
        evidence = {"monitor": {"passed": 0, "failed": 0, "runs": []}}
        self.store.execute(
            "INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,?,?,?,?)",
            (candidate, self.project, "strategy", "stable", "{}", encode(evidence), time.time()),
        )
        task_id, run = self.claim("candidate id reused before terminal persistence")
        strategies, generations = self.runtime._active_strategy_snapshot(self.project, config)
        recorded = [{**strategy, "_candidate_created": generations[strategy["id"]]}
                    for strategy in strategies]
        self.store.execute("UPDATE runs SET strategy=?,config=? WHERE id=?",
                           (encode(recorded), encode(config), run["id"]))
        self.store.execute("DELETE FROM candidates WHERE id=?", (candidate,))
        self.store.execute(
            "INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,?,?,?,?)",
            (candidate, self.project, "strategy", "stable", "{}", encode(evidence), time.time()),
        )
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        check = {"name": "same", "argv": ["true"], "cwd": "."}
        result = {"decision": "fail", "evaluation": {"checks": {
            "baseline": [{**check, "passed": True}],
            "candidate": [{**check, "passed": False}],
        }}}

        self.runtime.finish_failure(run, task, result, config)

        reused = self.store.one("SELECT status,evidence FROM candidates WHERE id=?", (candidate,))
        self.assertEqual(reused["status"], "stable")
        self.assertEqual(json.loads(reused["evidence"])["monitor"]["failed"], 0)
        self.assertEqual(self.store.query("SELECT seq FROM events WHERE kind='rollback'"), [])

    def test_finish_failure_aligns_regression_attribution_by_check_identity(self):
        config = self.runtime.config(self.project)
        check_a = {"name": "check_a", "argv": ["python3", "-c", "print(1)"], "cwd": "."}
        check_b = {"name": "check_b", "argv": ["python3", "-c", "print(2)"], "cwd": "."}

        # 1. 延迟到 candidate_full 的检查失败，必须正确归因为回归（attributable=True）
        task_id, run = self.claim("regression deferred to candidate_full")
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        with patch.object(self.runtime, "monitor_strategy") as mock_monitor:
            result = {
                "decision": "fail",
                "reason": "Candidate full check failed",
                "evaluation": {
                    "checks": {
                        "baseline": [{**check_a, "passed": True}, {**check_b, "passed": True}],
                        "candidate": [{**check_a, "passed": True}],
                        "candidate_full": [{**check_a, "passed": True}, {**check_b, "passed": False}],
                    }
                }
            }
            self.runtime.finish_failure(run, task, result, config)
            mock_monitor.assert_called_once()
            self.assertIs(mock_monitor.call_args.kwargs["attributable"], True)

        # 2. baseline 顺序打乱与 candidate 行重排：按身份对齐，不把失败比到错误的 baseline 行
        task_id2, run2 = self.claim("reordered checks without false positive")
        task2 = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id2,))
        with patch.object(self.runtime, "monitor_strategy") as mock_monitor2:
            result2 = {
                "decision": "fail",
                "reason": "Existing failure continues",
                "evaluation": {
                    "checks": {
                        "baseline": [{**check_b, "passed": False}, {**check_a, "passed": True}],
                        "candidate": [{**check_a, "passed": True}, {**check_b, "passed": False}],
                    }
                }
            }
            self.runtime.finish_failure(run2, task2, result2, config)
            mock_monitor2.assert_called_once()
            self.assertIs(mock_monitor2.call_args.kwargs["attributable"], False)

        # 3. 选后面的检查（candidate 只有 check_b）：不与 baseline 较早的行错位对齐
        task_id3, run3 = self.claim("later check subset does not misalign")
        task3 = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id3,))
        with patch.object(self.runtime, "monitor_strategy") as mock_monitor3:
            result3 = {
                "decision": "fail",
                "reason": "Selected later check failed",
                "evaluation": {
                    "checks": {
                        "baseline": [{**check_a, "passed": True}, {**check_b, "passed": False}],
                        "candidate": [{**check_b, "passed": False}],
                    }
                }
            }
            self.runtime.finish_failure(run3, task3, result3, config)
            mock_monitor3.assert_called_once()
            self.assertIs(mock_monitor3.call_args.kwargs["attributable"], False)

        # 4. 顺序打乱时发现真实回归
        task_id4, run4 = self.claim("reordered checks detects real regression")
        task4 = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id4,))
        with patch.object(self.runtime, "monitor_strategy") as mock_monitor4:
            result4 = {
                "decision": "fail",
                "reason": "check_a regressed",
                "evaluation": {
                    "checks": {
                        "baseline": [{**check_b, "passed": False}, {**check_a, "passed": True}],
                        "candidate": [{**check_a, "passed": False, "exit_code": 0},
                                      {**check_b, "passed": True}],
                    }
                }
            }
            self.runtime.finish_failure(run4, task4, result4, config)
            mock_monitor4.assert_called_once()
            self.assertIs(mock_monitor4.call_args.kwargs["attributable"], True)


class ConfigurationAndAdapterTest(unittest.TestCase):
    def test_existing_call_history_migrates_without_losing_usage(self):
        with tempfile.TemporaryDirectory() as temp:
            with sqlite3.connect(str(Path(temp) / "state.sqlite3")) as db:
                db.execute("CREATE TABLE calls (id TEXT PRIMARY KEY, project TEXT, run TEXT, role TEXT, model TEXT, effort TEXT, state TEXT, tokens INTEGER, seconds REAL, created REAL)")
                db.execute("INSERT INTO calls VALUES ('old','p','r','review','model','high','completed',100,1,0)")
            store = Store(temp)
            self.assertEqual(store.one("SELECT provider,tokens FROM calls WHERE id='old'"), {"provider": "openai", "tokens": 100})
            Store(temp)
            self.assertEqual(len(store.query("SELECT * FROM calls")), 1)

    def test_review_requires_every_area_and_preserves_nonblocking_findings(self):
        review = FakeAgent().invoke("review", "", None, None, None, DEFAULTS)
        review["assessments"][0]["decision"] = "insufficient_evidence"
        self.assertEqual(enforce_review(review, DEFAULTS)["decision"], "insufficient_evidence")
        review["assessments"][0]["decision"] = "pass"
        review["findings"] = [{"severity": "low", "area": "maintainability", "path": "source.py",
            "line": 1, "title": "Naming", "reason": "Name obscures units", "suggestion": "Include unit in name"}]
        self.assertEqual(enforce_review(review, DEFAULTS)["decision"], "pass")
        self.assertEqual(enforce_review(review, merge(DEFAULTS, {"review": {"block_on": "low"}}))["decision"], "fail")
        review["assessments"].pop()
        with self.assertRaisesRegex(RuntimeError, "every review area"):
            enforce_review(review, DEFAULTS)

    def test_risk_review_is_limited_to_sensitive_changes_or_missing_evidence(self):
        review = FakeAgent().invoke("review", "", None, None, None, DEFAULTS)
        plan = {"risk": "high"}
        self.assertFalse(risk_review_required(plan, review, ["calculator.py"], "+def add(a, b):"))
        self.assertTrue(risk_review_required(plan, review, ["auth/session.py"], ""))
        self.assertTrue(risk_review_required(plan, review, ["adaptive_rsi/auth_sessions.py"], ""))
        self.assertTrue(risk_review_required(plan, review, ["adaptive_rsi/updates.py"], ""))
        self.assertTrue(risk_review_required(plan, review, ["adaptive_rsi/delivery.py"], ""))
        self.assertTrue(risk_review_required(plan, review, ["adaptive_rsi/process.py"], "- --network=none"))
        self.assertTrue(risk_review_required(plan, review, ["adaptive_rsi/server.py"], "- origin check"))
        self.assertFalse(risk_review_required(plan, review, ["docs/authors.py"], ""))
        self.assertTrue(risk_review_required(plan, review, ["calculator.py"], "+permissions = ['admin']"))
        review["assessments"][0]["decision"] = "insufficient_evidence"
        self.assertTrue(risk_review_required(plan, review, ["calculator.py"], ""))
        review["assessments"][0]["decision"] = "pass"
        review["decision"] = "insufficient_evidence"
        self.assertTrue(risk_review_required(plan, review, ["calculator.py"], ""))
        self.assertFalse(risk_review_required({"risk": "low"}, review, ["auth/session.py"], ""))

    def test_docker_backend_and_image_probes_use_a_short_lived_cache(self):
        calls = []
        def probe(argv, **kwargs):
            calls.append(argv)
            return {"exit_code": 0, "error": None, "stdout": "ok", "stderr": ""}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            state = root / "state"
            config = validate({"sandbox": {"backend": "docker", "image": "worker:one"}})
            _PROBE_CACHE.clear()
            try:
                with patch("adaptive_rsi.process.platform.system", return_value="Linux"), \
                        patch("adaptive_rsi.process.shutil.which", return_value="/usr/bin/docker"), \
                        patch("adaptive_rsi.process.run_process", side_effect=probe):
                    sandbox = Sandbox(state, config)
                    self.assertEqual([sandbox.backend(), sandbox.backend()], ["docker", "docker"])
                    sandbox.command(["true"], workspace)
                    sandbox.command(["true"], workspace)
                    changed = validate({"sandbox": {"backend": "docker", "image": "worker:two"}})
                    Sandbox(state, changed).command(["true"], workspace)
            finally:
                _PROBE_CACHE.clear()
        self.assertEqual(sum(call[:2] == ["docker", "info"] for call in calls), 1)
        self.assertEqual(sum(call[:3] == ["docker", "image", "inspect"] for call in calls), 2)

    def test_concurrent_probes_wait_for_the_first_result_instead_of_duplicating_it(self):
        calls = []
        def probe():
            calls.append("probe")
            time.sleep(0.2)
            return {"exit_code": 0, "error": None, "stdout": "ok", "stderr": ""}
        key = ("backend", "auto", "Linux", "/usr/bin/docker")
        _PROBE_CACHE.clear()
        try:
            barrier = threading.Barrier(4)
            results, errors = [], []
            def call():
                try:
                    barrier.wait(5)
                    results.append(_cached_probe(key, probe))
                except Exception as exc:  # 收集任意线程失败后在主线程统一断言
                    errors.append(exc)
            threads = [threading.Thread(target=call) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            self.assertFalse(any(thread.is_alive() for thread in threads))
        finally:
            _PROBE_CACHE.clear()
            _PROBE_INFLIGHT.clear()
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual([result["exit_code"] for result in results], [0, 0, 0, 0])

    def test_concurrent_probe_failures_share_the_first_error_without_recaching_it(self):
        calls = []
        def probe():
            calls.append("probe")
            time.sleep(0.1)
            raise RuntimeError("docker daemon unreachable")
        key = ("backend", "auto", "Linux", "/usr/bin/docker")
        _PROBE_CACHE.clear()
        try:
            barrier = threading.Barrier(4)
            errors = []
            def call():
                barrier.wait(5)
                try:
                    _cached_probe(key, probe)
                except RuntimeError as exc:
                    errors.append(exc)
            threads = [threading.Thread(target=call) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            self.assertFalse(any(thread.is_alive() for thread in threads))
        finally:
            _PROBE_CACHE.clear()
            _PROBE_INFLIGHT.clear()
        # 失败结果传播给等待者且不写缓存：之后的调用方仍会重新探测。
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(errors), 4)
        self.assertEqual(_PROBE_CACHE.get(key), None)

    def test_provider_validation_and_strategy_compatibility(self):
        provider = {"id": "gateway", "name": "Gateway", "base_url": "https://models.example/v1", "env_key": "RSI_MODEL_KEY"}
        config = validate({"providers": [provider], "models": {"implementation": {
            "provider": "gateway", "model": "qwen/coder:latest", "effort": "default"}}})
        self.assertNotEqual(compatibility(config), compatibility(DEFAULTS))
        self.assertNotEqual(compatibility(DEFAULTS), compatibility(merge(DEFAULTS, {"review": {"block_on": "high"}})))
        for bad in [{**provider, "api_key": "secret"}, {**provider, "env_key": "sk-secret"},
                    {**provider, "base_url": "https://key@models.example/v1"},
                    {**provider, "base_url": "https://models.example/v1?key=secret"},
                    {**provider, "base_url": "http://models.example/v1"}, {**provider, "id": "openai"}]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate({"providers": [bad]})
        with self.assertRaises(ValueError):
            validate({"models": {"review": {"provider": "missing"}}})
        with self.assertRaisesRegex(RuntimeError, "environment variable"):
            with patch.dict(os.environ, {}, clear=True):
                provider_arguments(config["models"]["implementation"], config)

    def test_rust_integration_tests_are_not_rejected_for_empty_doc_tests(self):
        self.assertFalse(empty_test_run("running 0 tests\nrunning 3 tests\n3 passed; 0 failed\nrunning 0 tests"))
        self.assertTrue(empty_test_run("running 0 tests\n0 passed; 0 failed"))
        self.assertTrue(empty_test_run("No examples found.\n0 examples, 0 failures"))
        self.assertTrue(empty_test_run("# tests 0\n# pass 0"))
        self.assertTrue(empty_test_run("\u2139 tests 0\n\u2139 pass 0"))
        self.assertTrue(empty_test_run("0 passing (5ms)"))
        self.assertFalse(empty_test_run("\u2139 tests 2\n\u2139 pass 2"))
    def test_configuration_rejects_typos_escapes_and_invalid_model_effort(self):
        for override in [{"scheduel": {}}, {"models": {"implementation": {"effort": "ultra"}}},
                         {"checks": [{"name": "escape", "cwd": "../", "argv": ["true"]}]},
                         {"schedule": {"light_minutes": 0}}, {"delivery": {"auto_merge": True}},
                         {"limits": {"daily_calls": True}}]:
            with self.assertRaises(ValueError, msg=str(override)):
                validate(override)

    def test_command_seconds_is_a_safety_timeout_not_a_retired_quota(self):
        self.assertEqual(validate({})["limits"]["command_seconds"], 3600)
        # 旧版本把它当作额度字段清零；升级后 0 或缺省必须回到安全超时，避免被测命令永不超时。
        self.assertEqual(validate({"limits": {"command_seconds": 0}})["limits"]["command_seconds"], 3600)
        self.assertEqual(validate({"limits": {"command_seconds": 7200}})["limits"]["command_seconds"], 7200)
        with self.assertRaises(ValueError):
            validate({"limits": {"command_seconds": -1}})

    def test_polyglot_manifest_detection_and_honest_environment_status(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = {"java/pom.xml": "", "kotlin/build.gradle.kts": "", "js/package.json": '{"scripts":{"test":"node --test"}}',
                     "py/pyproject.toml": "", "go/go.mod": "module example", "rs/Cargo.toml": "", "cpp/CMakeLists.txt": "",
                     "cs/sample.csproj": "", "php/composer.json": "{}", "ruby/Gemfile": "", "swift/Package.swift": "",
                     "flutter/pubspec.yaml": "flutter:\n", "sql/example.sql": "", "shell/example.sh": "", "html/index.html": ""}
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            with patch("adaptive_rsi.adapters.shutil.which", return_value=None):
                data = detect(root)
            self.assertEqual(len(data["modules"]), 12)
            self.assertTrue(all(m["status"] == "environment_blocked" for m in data["modules"]))
            self.assertIn("SQL", data["auxiliary"])

    def test_promotion_requires_quality_and_known_cost_on_both_splits(self):
        def trial(split, before, after, tokens=100):
            return {"split": split, "stable": {"pass": before, "tokens": 100, "seconds": 10},
                    "candidate": {"pass": after, "tokens": tokens, "seconds": 10}}
        self.assertEqual(Evolution.decide([trial("validation", False, True), trial("holdout", False, True)], DEFAULTS)["decision"], "insufficient_evidence")
        self.assertEqual(Evolution.decide([trial("validation", False, True), trial("holdout", True, False)], DEFAULTS)["decision"], "fail")
        self.assertEqual(Evolution.decide([trial("validation", False, True), trial("holdout", True, True)], DEFAULTS)["decision"], "insufficient_evidence")
        self.assertEqual(Evolution.decide([trial("validation", False, True, 0), trial("holdout", False, True, 0)], DEFAULTS)["decision"], "insufficient_evidence")

    def test_subprocess_timeout_and_output_cap(self):
        result = run_process(["python3", "-c", "import time; time.sleep(5)"], timeout=0.1)
        self.assertEqual(result["error"], "Command timed out")

    @patch("adaptive_rsi.cli_worker.platform.system", new=lambda: "Darwin")
    def test_custom_and_local_models_route_without_forced_reasoning_or_secret_arguments(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / "controller")
            workspace = Path(temp) / "workspace"
            workspace.mkdir()
            commands = []
            def provider(argv, *args, **kwargs):
                commands.append(argv)
                Path(argv[argv.index("--output-last-message") + 1]).write_text('{"summary":"done"}')
                return {"exit_code": 0, "error": None, "stderr": "", "stdout": ""}
            config = validate({"providers": [{"id": "gateway", "name": "Gateway", "base_url": "https://models.example/v1", "env_key": "RSI_MODEL_KEY"}],
                "models": {"implementation": {"provider": "gateway", "model": "qwen/coder:latest", "effort": "default"}}})
            with patch.dict(os.environ, {"RSI_MODEL_KEY": "test-secret-never-in-arguments"}), \
                 patch("adaptive_rsi.agent.shutil.which", return_value="/usr/bin/codex"), \
                 patch("adaptive_rsi.agent.Sandbox.codex_permissions", return_value=["-c", 'default_permissions="rsi"']), \
                 patch("adaptive_rsi.agent.run_process", side_effect=provider), \
                 patch("adaptive_rsi.native.post_json", return_value={"message": {"tool_calls": [{"function": {"name": "finish", "arguments": {"summary": "done"}}}]}}):
                agent = CodexAgent(store)
                agent.invoke("implementation", "task", workspace, "project", "run", config)
                local = merge(config, {"models": {"implementation": {"provider": "ollama"}}})
                agent.invoke("implementation", "task", workspace, "project", "run", local)
            self.assertIn('model_provider="gateway"', commands[0])
            self.assertIn('model_providers.gateway.wire_api="responses"', commands[0])
            self.assertIn('model_providers.gateway.env_key="RSI_MODEL_KEY"', commands[0])
            self.assertFalse(any("model_reasoning_effort" in arg for arg in commands[0]))
            self.assertNotIn("test-secret-never-in-arguments", json.dumps(commands))
            self.assertEqual(len(commands), 1)
            self.assertEqual([c["provider"] for c in store.query("SELECT provider FROM calls ORDER BY rowid")], ["gateway", "ollama"])

    @patch("adaptive_rsi.cli_worker.platform.system", new=lambda: "Darwin")
    def test_provider_fallback_and_failed_setup_are_accounted_for(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / "controller")
            workspace = Path(temp) / "workspace"
            workspace.mkdir()
            commands = []
            def provider(argv, *args, **kwargs):
                commands.append(argv)
                if len(commands) == 1:
                    return {"exit_code": 1, "error": None, "stderr": "model not found", "stdout": ""}
                Path(argv[argv.index("--output-last-message") + 1]).write_text('{"summary":"done"}')
                return {"exit_code": 0, "error": None, "stderr": "", "stdout": ""}
            config = validate({"models": {"implementation": {"fallback": {"provider": "lmstudio", "model": "other-coder", "effort": "default"}}}})
            with patch("adaptive_rsi.agent.shutil.which", return_value="/usr/bin/codex"), \
                 patch("adaptive_rsi.agent.Sandbox.codex_permissions", return_value=["-c", 'default_permissions="rsi"']), \
                 patch("adaptive_rsi.agent.run_process", side_effect=provider), \
                 patch("adaptive_rsi.native.post_json", return_value={"choices": [{"message": {"tool_calls": [{"id": "done", "function": {"name": "finish", "arguments": '{"summary":"done"}'}}]}}]}):
                CodexAgent(store).invoke("implementation", "task", workspace, "project", "run", config)
            self.assertEqual([c["state"] for c in store.query("SELECT state FROM calls ORDER BY rowid")], ["failed", "completed"])
            self.assertEqual(len(commands), 1)
            with patch("adaptive_rsi.agent.shutil.which", return_value="/usr/bin/codex"), \
                 patch("adaptive_rsi.agent.Sandbox.codex_permissions", side_effect=RuntimeError("sandbox unavailable")):
                with self.assertRaisesRegex(RuntimeError, "sandbox unavailable"):
                    CodexAgent(store).invoke("implementation", "task", workspace, "project", "run", DEFAULTS)
            self.assertEqual(store.query("SELECT state FROM calls ORDER BY rowid")[-1]["state"], "failed")
            def malformed_output(argv, *args, **kwargs):
                Path(argv[argv.index("--output-last-message") + 1]).write_text('{"summary":42}')
                return {"exit_code": 0, "error": None, "stderr": "", "stdout": ""}
            with patch("adaptive_rsi.agent.shutil.which", return_value="/usr/bin/codex"), \
                 patch("adaptive_rsi.agent.Sandbox.codex_permissions", return_value=["-c", 'default_permissions="rsi"']), \
                 patch("adaptive_rsi.agent.run_process", side_effect=malformed_output):
                with self.assertRaisesRegex(RuntimeError, "invalid structured output"):
                    CodexAgent(store).invoke("implementation", "task", workspace, "project", "run", DEFAULTS)
            self.assertEqual(store.query("SELECT state FROM calls ORDER BY rowid")[-1]["state"], "failed")

    @patch("adaptive_rsi.cli_worker.platform.system", new=lambda: "Darwin")
    def test_codex_command_really_routes_model_and_effort_and_records_usage(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / "controller")
            workspace = Path(temp) / "workspace"
            workspace.mkdir()
            commands = []
            def provider(argv, *args, **kwargs):
                commands.append(argv)
                output = Path(argv[argv.index("--output-last-message") + 1])
                output.write_text('{"summary":"done"}')
                return {"exit_code": 0, "error": None, "stderr": "", "stdout": '{"type":"turn.completed","usage":{"input_tokens":50,"output_tokens":10}}\n'}
            with patch("adaptive_rsi.agent.shutil.which", return_value="/usr/bin/codex"), \
                 patch("adaptive_rsi.agent.Sandbox.codex_permissions", return_value=["-c", 'default_permissions="rsi"']), \
                 patch("adaptive_rsi.agent.run_process", side_effect=provider):
                result = CodexAgent(store).invoke("implementation", "task", workspace, "project", "run", DEFAULTS)
            self.assertEqual(result, {"summary": "done"})
            args = commands[0]
            self.assertEqual(args[args.index("--model") + 1], "gpt-6-luna")
            self.assertIn('model_reasoning_effort="max"', args)
            self.assertIn('default_permissions="rsi"', args)
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)
            self.assertIn("--ignore-user-config", args)
            self.assertEqual(store.one("SELECT tokens FROM calls")["tokens"], 60)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(Store(self.tmp.name), FakeAgent())
        self.server = Server(self.runtime)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.runtime.close()
        self.tmp.cleanup()

    def headers(self):
        return {"Cookie": self.server.cookie + "=" + self.server.token}

    def post(self, path, body):
        request = urllib.request.Request(
            self.server.origin + path, json.dumps(body).encode(),
            {**self.headers(), "Origin": self.server.origin, "X-RSI-CSRF": self.server.csrf,
             "Content-Type": "application/json"})
        with urllib.request.urlopen(request) as response:
            return json.load(response)

    def test_analytics_counts_fresh_holdout_by_case_and_availability(self):
        with tempfile.TemporaryDirectory() as directory:
            project = self.runtime.add_project(fixture(Path(directory) / 'repo'))
            spec = dict(task='fix', repository=directory, base='HEAD')
            for index, extra in enumerate(({}, {}, {}, {'active': False}, {'available': False},
                                           {'overlay': directory + '/missing'})):
                self.runtime.store.execute('INSERT INTO cases VALUES (?,?,?,?,?,?,?)',
                    (str(index), project, str(index), 'holdout', encode({**spec, **extra}), int(index < 3), index))
            def count():
                req = urllib.request.Request(self.server.origin + '/api/state?sections=analytics&project=' + project,
                                             headers=self.headers())
                with urllib.request.urlopen(req) as response:
                    row, = json.load(response)['cases']
                    return row['uses'], row['fresh']
            self.assertEqual(count(), (3, 0))
            self.runtime.store.execute("UPDATE cases SET uses=CASE id WHEN '0' THEN 0 WHEN '1' THEN 2 ELSE uses END")
            self.assertEqual(count(), (3, 1))

    def test_revision_request_id_http_contract(self):
        repo = tempfile.TemporaryDirectory()
        self.addCleanup(repo.cleanup)
        project = self.runtime.add_project(fixture(Path(repo.name) / 'repo'))
        task = self.runtime.goal(project, 'Original')
        body = {'task': task, 'supplement': 'extra', 'request_id': '  key  '}
        self.assertEqual(self.post('/api/task/revise', body), {'saved': True, 'pending': False})
        self.assertEqual(self.post('/api/task/revise', body), {'saved': True, 'pending': False})
        with self.assertRaises(urllib.error.HTTPError) as conflict:
            self.post('/api/task/revise', {**body, 'supplement': 'different'})
        self.assertEqual(conflict.exception.code, 400)
        conflict.exception.close()
        for invalid in (None, 1, {}, '', '   ', 'x' * 101):
            with self.subTest(invalid=invalid), self.assertRaises(urllib.error.HTTPError) as error:
                self.post('/api/task/revise', {**body, 'request_id': invalid})
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
        self.post('/api/task/revise', {'task': task, 'supplement': 'legacy'})
        self.assertEqual(len(self.runtime.store.query('SELECT * FROM task_revisions WHERE task=?', (task,))), 2)

    def test_project_api_reports_duplicate_path_and_normalizes_blank_names(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = fixture(Path(temp) / "repo")
            created = self.post("/api/projects", {"path": str(repo), "name": "  Named project  ", "enabled": False})
            self.assertFalse(created["existing"])
            self.assertEqual(created["name"], "Named project")
            self.assertTrue(created["paused"])
            duplicate = self.post("/api/projects", {"path": str(repo), "name": "Different", "enabled": True})
            self.assertTrue(duplicate["existing"])
            self.assertEqual(duplicate["id"], created["id"])
            self.assertEqual(duplicate["name"], "Named project")
            self.assertTrue(duplicate["paused"])
            project = self.runtime.project(created["id"])
            self.assertEqual((project["name"], project["paused"]), ("Named project", 1))
            # 旧状态记录中的空白名称也回退到目录名，不显示空白选项。
            self.runtime.store.execute("UPDATE projects SET name='   ' WHERE id=?", (created["id"],))
            with urllib.request.urlopen(urllib.request.Request(
                    self.server.origin + "/api/state", headers=self.headers())) as response:
                state = json.load(response)
            shown = next(item for item in state["projects"] if item["id"] == created["id"])
            self.assertEqual(shown["name"], "repo")
            self.assertEqual(shown["path"], str(repo.resolve()))

    def test_aborted_response_does_not_escape_as_server_error(self):
        class ClosedConnection:
            close_connection = False
            wfile = None

            def send_response(self, code):
                self.code = code

            def headers_common(self):
                pass

            def send_header(self, name, value):
                pass

            def end_headers(self):
                raise BrokenPipeError("browser cancelled request")

        handler = ClosedConnection()
        Handler.respond(handler, {"ok": True})
        self.assertTrue(handler.close_connection)

    def test_missing_browser_session_has_safe_recovery_page_but_api_stays_private(self):
        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(self.server.origin + "/")
        self.assertEqual(denied.exception.code, 401)
        page = denied.exception.read().decode()
        self.assertIn("需要重新登录", page)
        self.assertIn("python3 scripts/rsi open", page)
        self.assertNotIn(self.server.token, page)
        self.assertNotIn(self.server.csrf, page)
        self.assertIn("default-src 'self'", denied.exception.headers["Content-Security-Policy"])
        with urllib.request.urlopen(self.server.origin + "/login.css") as response:
            self.assertIn("text/css", response.headers["Content-Type"])
        for path in ["/api/state", "/app.js", "/style.css", "/workspace.css"]:
            with self.assertRaises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(self.server.origin + path)
            self.assertEqual(denied.exception.code, 401)
            self.assertEqual(json.load(denied.exception)["error_code"], "session_required")

    def test_stale_token_link_falls_back_to_a_valid_session(self):
        # 收藏的旧启动地址携带已轮换 token；已登录的浏览器应直接回到控制台而不是 403。
        request = urllib.request.Request(self.server.origin + "/?token=stale-token", headers=self.headers())
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.status, 200)

    def test_session_rotation_invalidates_the_old_token_and_returns_the_new_link(self):
        old_token = self.server.token
        request = urllib.request.Request(self.server.origin + "/api/session/rotate",
                                         data=json.dumps({"confirm": True}).encode(),
                                         headers={"Content-Type": "application/json",
                                                  "Origin": self.server.local_origin,
                                                  "Cookie": self.server.cookie + "=" + self.server.token,
                                                  "X-RSI-CSRF": self.server.csrf})
        with urllib.request.urlopen(request) as response:
            result = json.load(response)
        self.assertNotEqual(self.server.token, old_token)
        self.assertIn("?token=" + self.server.token, result["url"])
        self.assertEqual(result["csrf"], self.server.csrf)
        # 旧 token 的链接和旧会话立即失效。
        for credentials in ["?token=" + old_token, None]:
            headers = {} if credentials else {"Cookie": self.server.cookie + "=" + old_token}
            url = self.server.origin + "/" + (credentials or "")
            with self.assertRaises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(urllib.request.Request(url, headers=headers))
            self.assertEqual(denied.exception.code, 401)
        # 新链接可登录（303 并下发新会话 cookie），轮换持久化到 server.json。
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        try:
            opener.open(self.server.origin + "/?token=" + self.server.token)
            self.fail("expected the token link to redirect")
        except urllib.error.HTTPError as redirect:
            self.assertEqual(redirect.code, 303)
            self.assertIn(self.server.cookie + "=" + self.server.token, redirect.headers.get("Set-Cookie", ""))
        with urllib.request.urlopen(urllib.request.Request(self.server.origin + "/",
                headers={"Cookie": self.server.cookie + "=" + self.server.token})) as response:
            self.assertEqual(response.status, 200)
        session = json.loads((Path(self.tmp.name) / "server.json").read_text())
        self.assertEqual(session["token"], self.server.token)
        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(self.server.origin + "/?token=stale-token")
        self.assertEqual(denied.exception.code, 401)

    def test_non_ascii_tokens_are_rejected_without_raising(self):
        # compare_digest 对非 ASCII str 抛 TypeError；必须按不匹配处理而不是让连接炸成 traceback。
        # HTTP 头无法直接携带非 ASCII（latin-1 限制），因此直接验证比较辅助方法。
        self.assertFalse(Handler._token_matches("非ASCII令牌", self.server.token))
        self.assertFalse(Handler._token_matches(None, self.server.token))
        self.assertTrue(Handler._token_matches(self.server.token, self.server.token))

    def test_update_gate_rejects_before_mutation_with_a_retryable_code(self):
        self.runtime.updates.installing = True
        headers = {**self.headers(), "Origin": self.server.origin, "X-RSI-CSRF": self.server.csrf,
                   "Content-Type": "application/json"}
        before = self.runtime.config()["schedule"]["light_minutes"]
        for path, body in [("config", {"values": {"schedule": {"light_minutes": 240}}}),
                           ("projects/import", {"url": "https://github.com/example/project"}),
                           ("model-center/provider", {})]:
            with self.subTest(path=path), patch("adaptive_rsi.runtime.checked") as clone:
                request = urllib.request.Request(self.server.origin + "/api/" + path, json.dumps(body).encode(), headers)
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request)
                self.assertEqual(caught.exception.code, 503)
                self.assertEqual(json.load(caught.exception)["error_code"], "update_in_progress")
                caught.exception.close()
                clone.assert_not_called()
        self.assertEqual(self.runtime.config()["schedule"]["light_minutes"], before)
        self.assertEqual(self.runtime.store.query("SELECT * FROM projects"), [])

    def test_restored_session_imports_project_and_saves_settings_on_the_same_server(self):
        self.runtime.updates.restore_startup()
        headers = {**self.headers(), "Origin": self.server.origin, "X-RSI-CSRF": self.server.csrf,
                   "Content-Type": "application/json"}
        with tempfile.TemporaryDirectory() as temp:
            source = fixture(Path(temp) / "source")
            def clone(argv, **kwargs):
                destination = argv[4]
                checked(["git", "clone", "--quiet", str(source), destination])
                git(destination, "remote", "set-url", "origin", "https://github.com/example/project.git")
                return ""
            with patch("adaptive_rsi.runtime.checked", side_effect=clone):
                request = urllib.request.Request(self.server.origin + "/api/projects/import",
                    json.dumps({"url": "https://github.com/example/project", "directory": str(Path(temp) / "managed")}).encode(), headers)
                with urllib.request.urlopen(request) as response:
                    project = json.load(response)["id"]
            request = urllib.request.Request(self.server.origin + "/api/config",
                json.dumps({"project": project, "values": {"schedule": {"light_minutes": 240, "weight": 3}}}).encode(), headers)
            with urllib.request.urlopen(request) as response:
                result = json.load(response)
                self.assertTrue(result["saved"])
                self.assertEqual(result["config"]["schedule"]["weight"], 3)
            with urllib.request.urlopen(urllib.request.Request(self.server.origin + "/api/health", headers=self.headers())) as response:
                self.assertEqual(json.load(response)["pid"], os.getpid())
            self.assertEqual(self.runtime.config(project)["schedule"]["weight"], 3)
            self.assertEqual(self.runtime.config(project)["schedule"]["light_minutes"], 240)
            self.assertTrue(self.runtime.project(project)["paused"])

    def test_loopback_startup_does_not_depend_on_reverse_dns(self):
        with patch("socket.getfqdn", side_effect=OSError("reverse DNS unavailable")):
            server = Server(self.runtime)
        try:
            self.assertEqual(server.server_name, "localhost")
            self.assertGreater(server.server_port, 0)
            self.assertEqual(server.origin, "http://127.0.0.1:" + str(server.server_port))
        finally:
            server.server_close()

    def test_local_api_requires_authentication_origin_and_csrf(self):
        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(self.server.origin + "/api/state")
        self.assertEqual(denied.exception.code, 401)
        headers = self.headers()
        with urllib.request.urlopen(urllib.request.Request(self.server.origin + "/api/state", headers=headers)) as response:
            data = json.load(response)
            self.assertEqual(data["csrf"], self.server.csrf)
        headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.server.origin + "/api/config", b'{"values":{}}', headers)
        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(request)
        self.assertEqual(denied.exception.code, 403)
        headers.update({"Origin": self.server.origin, "X-RSI-CSRF": self.server.csrf})
        request = urllib.request.Request(self.server.origin + "/api/config", b'{"values":{"schedule":{"light_minutes":240}}}', headers)
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.runtime.config()["schedule"]["light_minutes"], 240)


if __name__ == "__main__":
    unittest.main()
