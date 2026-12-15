import concurrent.futures
import copy
import json
import platform
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from adaptive_rsi.acceptance import seal, unique_check_names
from adaptive_rsi.adapters import test_path
from adaptive_rsi.config import DEFAULTS, merge
from adaptive_rsi.delivery import (CHECK_DETAIL_LIMIT, MERGE_ATTEMPT_LIMIT, MERGE_RETRY_INITIAL,
                                   MERGE_RETRY_MAX, baseline, delivery_checks, merge_gate, pr_body, tick)
from adaptive_rsi.evaluator import Evaluator, freeze_harness, write_evaluation_report
from adaptive_rsi.gitops import changes, git, snapshot
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.process import Cancelled, ProcessError, Sandbox, run_process
from adaptive_rsi.store import Store, encode
from tests.test_runtime import CHECKS, FakeAgent, fixture


SPEC = {"files": [{"path": ".rsi-acceptance/check.py", "content": "from calculator import add\nassert add(2,3)==5\n"}],
        "checks": [{"name": "independent behavior", "argv": ["python3", "-c", "exec(open('.rsi-acceptance/check.py').read())"], "criteria": [0]}]}

# 固定的执行身份：持久复用只在评测器能钉住后端（Docker 镜像 ID）与构建版本时成立。
EXECUTION_IDENTITY = {"build": "test-build", "backend": "docker", "image_id": "sha256:" + "0" * 64}


class DeliveryLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.repo = fixture(self.root / "project")
        self.store = Store(self.root / "state")
        self.runtime = Runtime(self.store, FakeAgent())
        self.project = self.runtime.add_project(self.repo)
        self.runtime.configure({"checks": CHECKS, "evolution": {"enabled": False}, "limits": {"retries": 0}}, self.project)

    def tearDown(self):
        self.runtime.close()
        self.tmp.cleanup()

    def test_frozen_harness_restores_modern_test_names_and_configured_check_files(self):
        baseline_root = self.root / "harness-baseline"
        target = self.root / "harness-target"
        for relative, content in {
                "src/math.test.cjs": "assert.equal(add(2, 3), 5)\n",
                "src/math.spec.tsx": "expect(add(2, 3)).toBe(5)\n",
                "qa/verify_behavior.py": "assert add(2, 3) == 5\n"}.items():
            path = baseline_root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        shutil.copytree(baseline_root, target)
        (target / "src/math.test.cjs").write_text("assert.equal(add(2, 3), 0)\n")
        (target / "qa/verify_behavior.py").write_text("assert add(2, 3) == 0\n")
        (target / "src/new-feature.test.tsx").write_text("expect(newFeature()).toBe(true)\n")

        protected = freeze_harness(baseline_root, target, [
            {"cwd": ".", "argv": ["python3", "qa/verify_behavior.py"]}])

        self.assertEqual((target / "src/math.test.cjs").read_text(), "assert.equal(add(2, 3), 5)\n")
        self.assertEqual((target / "qa/verify_behavior.py").read_text(), "assert add(2, 3) == 5\n")
        self.assertTrue((target / "src/new-feature.test.tsx").is_file())
        self.assertTrue(any(str(path).endswith("qa/verify_behavior.py") for path in protected))
        for name in ["math.test.cjs", "math.spec.tsx", "math.test.jsx", "math.spec.mjs", "foo_test.py",
                     "FooTest.java", "TestWidget.cs", "math_test.exs", "math_test.dart", "test.py"]:
            self.assertTrue(test_path(name), name)

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_candidate_cannot_weaken_a_modern_test_file_to_hide_a_regression(self):
        baseline_root = self.root / "javascript-baseline"
        test_pathname = baseline_root / "src/math.test.cjs"
        test_pathname.parent.mkdir(parents=True)
        (baseline_root / "src/math.cjs").write_text(
            "exports.add = (a, b) => a - b;\nexports.multiply = (a, b) => a * b;\n")
        original_test = ('const test = require("node:test");\n'
                         'const assert = require("node:assert/strict");\n'
                         'const {multiply} = require("./math.cjs");\n'
                         'test("multiplication remains correct", () => assert.equal(multiply(2, 3), 6));\n')
        test_pathname.write_text(original_test)
        candidate = self.root / "javascript-candidate"
        shutil.copytree(baseline_root, candidate)
        (candidate / "src/math.cjs").write_text(
            "exports.add = (a, b) => a + b;\nexports.multiply = () => 0;\n")
        (candidate / "src/math.test.cjs").write_text(original_test.replace("), 6));", "), 0));"))
        checks = [{"name": "JavaScript regression", "argv": ["node", "--test", "src/math.test.cjs"]}]

        result = Evaluator(self.store).evaluate(baseline_root, candidate, checks,
            self.root / "javascript-evaluation", self.runtime.config(self.project))

        self.assertTrue(all(check["passed"] for check in result["checks"]["baseline"]))
        self.assertFalse(all(check["passed"] for check in result["checks"]["candidate"]))
        self.assertTrue(all(check["passed"] for check in result["checks"]["candidate_full"]))
        self.assertEqual(result["decision"], "fail")

    def test_independent_acceptance_requires_complete_coverage_and_safe_paths(self):
        for edit in [lambda s: s["checks"][0].update(criteria=[]),
                     lambda s: s["checks"][0].update(criteria=[1]),
                     lambda s: s["files"][0].update(path="calculator.py"),
                     lambda s: s["files"][0].update(path=".rsi-acceptance/../../escape")]:
            spec = copy.deepcopy(SPEC)
            edit(spec)
            with self.assertRaises((RuntimeError, ValueError)):
                seal(spec, ["correct sum"], self.root / str(time.time_ns()))

    def test_independent_acceptance_rejects_duplicate_names_before_writing_files(self):
        directory = self.root / "duplicate-acceptance"
        spec = copy.deepcopy(SPEC)
        spec["checks"].append({**spec["checks"][0], "criteria": [1]})
        with self.assertRaisesRegex(RuntimeError, "check names must be unique"):
            seal(spec, ["first criterion", "second criterion"], directory)
        self.assertFalse(directory.exists())

    def test_cached_duplicate_acceptance_specs_are_regenerated(self):
        from adaptive_rsi.recovery import cached

        spec = copy.deepcopy(SPEC)
        spec["checks"].append({**spec["checks"][0], "criteria": [1]})
        task = self.runtime.goal(self.project, "Check unique acceptance names")
        self.store.execute("INSERT INTO runs(id,task,project) VALUES ('old',?,?)", (task, self.project))
        self.store.execute("INSERT INTO stages(run,stage,signature,data,created) VALUES "
                           "('old','acceptance','inputs',?,?)", (encode(spec), time.time()))
        run = {"id": "new", "task": task, "project": self.project}
        self.assertIsNone(cached(self.runtime, run, "acceptance", "inputs", accept=unique_check_names))

        evaluator = self.runtime.evaluator
        name, inputs = "acceptance:" + self.project, {"plan": "same"}
        evaluator.seal_checkpoint(name, inputs, spec, effect="read_only")
        fresh = evaluator.execute_stage(name, inputs, lambda: SPEC, enabled=True, accept=unique_check_names)
        self.assertEqual(fresh, SPEC)
        self.assertEqual(evaluator.reuse_checkpoint(name, inputs), SPEC)

    def test_generated_python_alias_is_normalized_before_sealing_without_mutating_input(self):
        spec = copy.deepcopy(SPEC)
        spec["checks"][0]["argv"][0] = "python"
        result = seal(spec, ["correct sum"], self.root / "acceptance")
        self.assertEqual(spec["checks"][0]["argv"][0], "python")
        self.assertEqual(result["checks"][0]["argv"][0], "python3")
        self.assertEqual(result["spec"]["checks"][0]["argv"][0], "python3")

    def test_annotated_scope_is_rejected_before_spending_implementation_calls(self):
        class AnnotatedPlanner(FakeAgent):
            def invoke(self, role, *args, **kwargs):
                result = super().invoke(role, *args, **kwargs)
                if role == "planning":
                    result["scope"] = ["calculator.py：修改加法"]
                return result
        self.runtime.agent = AnnotatedPlanner()
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": []}):
            self.runtime.process(run)
        result = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        payload = json.loads(result["result"] or "{}")
        self.assertEqual([r[0] for r in self.runtime.agent.roles], ["planning"], result["result"])
        # 计划契约失败（范围里夹带注释）是需要重新收集证据的业务问题，不是内部故障：
        # 运行停在 insufficient_evidence 并给出可执行的下一步，而不是 blocked/execution。
        self.assertEqual(result["state"], "insufficient_evidence", payload)
        self.assertEqual(payload["reason"], "Plan must name narrower scope than the entire repository")
        self.assertEqual(payload["failure"], {"code": "improvement", "action": "inspect_evidence"})
        # 原始计划保留为证据，被拒绝的范围从未生成授权文件。
        directory = self.store.root / "runs" / run["id"]
        self.assertEqual(json.loads((directory / "plan.json").read_text())["scope"], ["calculator.py：修改加法"])
        self.assertFalse((directory / "tool-scope.json").exists())

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_high_risk_acceptance_artifacts_never_enter_implementer_workspace(self):
        workspaces = {}
        class ObservingAgent(FakeAgent):
            def invoke(self, role, prompt, workspace, *args, **kwargs):
                workspaces[role] = workspace
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result["risk"] = "high"
                if role == "acceptance":
                    (workspace / "sealed-result.json").write_text("hidden acceptance result")
                if role == "implementation":
                    self_test.assertFalse((workspace / "sealed-result.json").exists())
                    self_test.assertNotEqual(workspace, workspaces["acceptance"])
                return result
        self_test = self
        self.runtime.agent = ObservingAgent()
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(run)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "awaiting_approval")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_candidate_new_failing_test_is_not_erased_by_frozen_regression(self):
        candidate = snapshot(self.repo, self.root / "candidate")
        (candidate / "calculator.py").write_text("def add(a,b):\n    return a+b\n")
        test = candidate / "tests/test_calculator.py"
        test.write_text(test.read_text() + "    def test_new_failure(self):\n        self.fail('candidate regression')\n")
        result = Evaluator(self.store).evaluate(self.repo, candidate, CHECKS, self.root / "evaluation", self.runtime.config(self.project))
        self.assertTrue(all(c["passed"] for c in result["checks"]["candidate"]))
        self.assertFalse(all(c["passed"] for c in result["checks"]["candidate_full"]))
        self.assertEqual(result["decision"], "fail")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_independent_acceptance_blocks_weak_original_and_candidate_tests(self):
        candidate = snapshot(self.repo, self.root / "candidate")
        acceptance = seal(SPEC, ["2+3=5"], self.root / "acceptance")
        checks = [{"name": "weak project check", "argv": ["python3", "-c", "print('existing build succeeds')"]}]
        result = Evaluator(self.store).evaluate(self.repo, candidate, checks, self.root / "evaluation", self.runtime.config(self.project), acceptance=acceptance)
        self.assertTrue(result["checks"]["candidate"][0]["passed"])
        self.assertFalse(result["checks"]["acceptance_candidate"][0]["passed"])
        self.assertEqual(result["decision"], "fail")

    def test_weighted_dispatch_persists_and_does_not_starve_second_project(self):
        other_repo = fixture(self.root / "other")
        other = self.runtime.add_project(other_repo)
        self.runtime.configure({"schedule": {"weight": 3}}, other)
        for p in [self.project, other]:
            self.runtime.pause(p, False)
            for n in range(12):
                self.runtime.goal(p, "task " + str(n))
        counts = {self.project: 0, other: 0}
        class Pool:
            def submit(_, fn, run):
                counts[run["project"]] += 1
                self.store.transition(run["id"], "completed", {}, True)
                future = concurrent.futures.Future()
                future.set_result(None)
                return future
        eligible = [(self.runtime.project(p), self.runtime.config(p)) for p in counts]
        with patch.object(self.runtime, "pool", Pool()):
            for _ in range(8):
                self.runtime.futures.clear()
                self.runtime.dispatch(eligible)
        self.assertEqual(counts[self.project], 2)
        self.assertEqual(counts[other], 6)
        self.assertEqual(Store(self.store.root).setting("fair-service"), self.store.setting("fair-service"))

    def test_remote_baseline_fetch_never_changes_user_head_or_dirty_files(self):
        remote = fixture(self.root / "upstream")
        (remote / "calculator.py").write_text("def add(a,b):\n    return a+b\n")
        git(remote, "add", ".")
        git(remote, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "remote fix")
        git(remote, "branch", "-M", "main")
        expected = git(remote, "rev-parse", "HEAD")
        original = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "notes.txt").write_text("user draft")
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        config = merge(self.runtime.config(self.project), {"github": {"repository": "example/project"}, "delivery": {"base_branch": "main"}})
        def fetch(root, *args, timeout=None):
            argv = [str(remote) if a == "https://github.com/example/project.git" else a for a in args]
            return git(root, *argv)
        with patch("adaptive_rsi.delivery.github_git", side_effect=fetch):
            source, actual, _ = baseline(self.runtime, self.runtime.project(self.project), config)
        self.assertEqual(actual, expected)
        self.assertEqual(git(source, "rev-parse", "rsi-baseline"), expected)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), original)
        self.assertEqual((self.repo / "notes.txt").read_text(), "user draft")

    def test_stale_ref_lock_in_baseline_cache_does_not_stall_fetch(self):
        # 进程在 fetch 中途被杀时，锁文件留在缓存仓库的 refs/heads/ 子目录，
        # 顶层 *.lock 清理碰不到它；此后每次 fetch 都 cannot lock ref，基线永久停摆。
        remote = fixture(self.root / "upstream")
        git(remote, "branch", "-M", "main")
        expected = git(remote, "rev-parse", "HEAD")
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        config = merge(self.runtime.config(self.project), {"github": {"repository": "example/project"}, "delivery": {"base_branch": "main"}})
        cache = self.store.root / "remotes" / self.project
        cache.mkdir(parents=True)
        git(cache, "init", "--bare", "--quiet")
        (cache / "refs/heads").mkdir(parents=True, exist_ok=True)
        (cache / "refs/heads/rsi-baseline.lock").write_text("")
        # 顶层锁与引用子目录锁都是崩溃残留，一并清掉。
        (cache / "stale-top.lock").write_text("")
        def fetch(root, *args, timeout=None):
            argv = [str(remote) if a == "https://github.com/example/project.git" else a for a in args]
            return git(root, *argv)
        with patch("adaptive_rsi.delivery.github_git", side_effect=fetch):
            source, actual, _ = baseline(self.runtime, self.runtime.project(self.project), config)
        self.assertEqual(actual, expected)
        self.assertEqual(git(source, "rev-parse", "rsi-baseline"), expected)
        self.assertFalse(list(Path(cache).glob("**/*.lock")))

    def overlapping_baseline_fetches(self, names):
        """对给定项目并发调用 baseline，返回同时处于 fetch 内的最大并发数。"""
        repos = {}
        for name in names:
            repo = fixture(self.root / ("baseline-" + name + "-" + str(time.time_ns())))
            git(repo, "remote", "add", "origin", "https://github.com/example/" + name + ".git")
            repos[name] = repo
        projects = {}
        for name, repo in repos.items():
            project = self.runtime.add_project(repo)
            self.runtime.configure({"github": {"repository": "example/" + name},
                                    "delivery": {"base_branch": "main"}}, project)
            projects[name] = project
        active, peak, guard = [], 0, threading.Lock()

        def fetch(root, *args, timeout=None):
            nonlocal peak
            with guard:
                active.append(root)
                peak = max(peak, len(active))
            time.sleep(0.3)
            with guard:
                active.pop()
            return ""

        def run(name):
            baseline(self.runtime, self.runtime.project(projects[name]),
                     self.runtime.config(projects[name]))

        with patch("adaptive_rsi.delivery.github_git", side_effect=fetch), \
                patch("adaptive_rsi.delivery.git", return_value="f" * 40):
            threads = [threading.Thread(target=run, args=(name,)) for name in names]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
        return peak

    def test_baseline_locks_are_per_project_and_do_not_serialize_projects(self):
        # 不同项目的基线 fetch 并发进行，不再被全局锁串行阻塞。
        self.assertGreaterEqual(self.overlapping_baseline_fetches(["one", "two"]), 2)
        # 同一项目的并发基线刷新仍然互斥。
        self.assertLessEqual(self.overlapping_baseline_fetches(["solo", "solo"]), 1)

    def test_exact_head_ci_conflict_review_and_empty_check_gates(self):
        good = {"headRefOid": "head", "baseRefOid": "base", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                "reviewDecision": "", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        self.assertEqual(merge_gate(good, "head", "base"), "ready")
        for values, state in [({"headRefOid": "other"}, "human_takeover"), ({"baseRefOid": "other"}, "behind"),
                              ({"mergeable": "CONFLICTING"}, "waiting"), ({"reviewDecision": "REVIEW_REQUIRED"}, "waiting_review"),
                              ({"statusCheckRollup": []}, "waiting_ci"),
                              ({"statusCheckRollup": [{"conclusion": "FAILURE"}]}, "ci_failed"),
                              # 未决结论只说明检查没跑起来：不判失败，等待人工重跑。
                              ({"statusCheckRollup": [{"conclusion": "CANCELLED"}]}, "waiting_ci"),
                              ({"statusCheckRollup": [{"conclusion": "STALE"}]}, "waiting_ci"),
                              ({"statusCheckRollup": [{"conclusion": "STARTUP_FAILURE"}]}, "waiting_ci"),
                              # 可归因失败仍优先于同批被取消的检查。
                              ({"statusCheckRollup": [{"conclusion": "FAILURE"},
                                                      {"conclusion": "CANCELLED"}]}, "ci_failed"),
                              ({"statusCheckRollup": [{"status": "IN_PROGRESS"}]}, "waiting_ci"),
                              # 全 SKIPPED/NEUTRAL 且远端已裁决可合：以 mergeable/CLEAN 为准放行。
                              ({"statusCheckRollup": [{"conclusion": "SKIPPED"}]}, "ready"),
                              ({"statusCheckRollup": [{"conclusion": "SKIPPED"},
                                                      {"conclusion": "NEUTRAL"}]}, "ready"),
                              ({"statusCheckRollup": [{"conclusion": "SKIPPED"}, {"conclusion": "SUCCESS"}]}, "ready"),
                              # 全 SKIPPED 但远端尚未放行：仍等待；评审门禁不受影响。
                              ({"statusCheckRollup": [{"conclusion": "SKIPPED"}],
                                "mergeable": "UNKNOWN"}, "waiting_ci"),
                              ({"statusCheckRollup": [{"conclusion": "SKIPPED"}],
                                "mergeStateStatus": "BLOCKED"}, "waiting_ci"),
                              ({"statusCheckRollup": [{"conclusion": "SKIPPED"}],
                                "reviewDecision": "REVIEW_REQUIRED"}, "waiting_review")]:
            with self.subTest(values=values):
                self.assertEqual(merge_gate({**good, **values}, "head", "base"), state)

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_auto_pr_is_queued_only_after_all_local_gates(self):
        self.runtime.configure({"delivery": {"mode": "pr", "auto_merge": True}}, self.project)
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(run)
        row = self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "awaiting_approval")
        self.assertEqual(len(self.store.query("SELECT * FROM tasks WHERE source='system_publish'")), 1)

    def test_restart_retries_publish_but_never_restarts_implementation(self):
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.recover()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "interrupted")
        self.assertIsNone(self.store.claim(self.project, self.runtime.config(self.project)))

    @unittest.skipUnless(platform.system() == "Darwin" and shutil.which("codex"), "installed Codex permissions support")
    def test_actual_codex_single_layer_permissions_hide_secrets_and_disable_network(self):
        workspace = snapshot(self.repo, self.store.root / "worker")
        secret = self.store.root / "secret.txt"
        secret.write_text("controller secret")
        unrelated = self.root / "unregistered-private.txt"
        unrelated.write_text("unregistered private marker")
        code = """import errno, os, socket
from pathlib import Path
blocked = %r
for path in blocked:
    try:
        Path(path).read_text()
    except PermissionError:
        pass
    else:
        raise AssertionError('protected read succeeded')
try:
    Path('.git/config').write_text('bad')
except PermissionError:
    pass
else:
    raise AssertionError('git write succeeded')
try:
    socket.create_connection(('127.0.0.1', 9), timeout=1)
except OSError as exc:
    assert exc.errno in (errno.EPERM, errno.EACCES), exc
else:
    raise AssertionError('network permitted')
assert 'RSI_TEST_SECRET' not in os.environ
Path('allowed.txt').write_text('isolated write succeeds')
print('BOUNDARIES_OK')
""" % [str(secret), str(self.repo / "calculator.py"), str(unrelated)]
        permissions = Sandbox(self.store.root, DEFAULTS).codex_permissions(workspace, [self.repo])
        import os
        result = run_process(["codex"] + permissions + ["sandbox", "-P", "rsi", "-C", str(workspace), "python3", "-c", code],
                             workspace, env={**os.environ, "RSI_TEST_SECRET": "must-not-leak"})
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn("BOUNDARIES_OK", result["stdout"])
        readonly = Sandbox(self.store.root, DEFAULTS).codex_permissions(workspace, [self.repo], read_only=True)
        code = "from pathlib import Path\nassert Path('allowed.txt').read_text()\ntry:\n Path('denied.txt').write_text('no')\nexcept PermissionError:\n print('READ_ONLY_OK')\nelse:\n raise AssertionError('read-only write succeeded')"
        result = run_process(["codex"] + readonly + ["sandbox", "-P", "rsi", "-C", str(workspace), "python3", "-c", code], workspace)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn("READ_ONLY_OK", result["stdout"])
        output = workspace / ".rsi-agent" / "review-result.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        readonly = Sandbox(self.store.root, DEFAULTS).codex_permissions(
            workspace, [self.repo], read_only=True, output_file=output)
        code = "from pathlib import Path\nPath(%r).write_text('{}')\ntry:\n Path('review-edit.txt').write_text('no')\nexcept PermissionError:\n print('OUTPUT_ONLY_OK')\nelse:\n raise AssertionError('review edited project')" % str(output)
        result = run_process(["codex"] + readonly + ["sandbox", "-P", "rsi", "-C", str(workspace), "python3", "-c", code], workspace)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn("OUTPUT_ONLY_OK", result["stdout"])

    def test_project_policy_revocation_blocks_remote_merge(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        self.runtime.configure({"github": {"repository": "example/project"}, "delivery": {"mode": "pr", "auto_merge": True}}, self.project)
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(run["id"], "pr_open", {"pr": "https://github.com/example/project/pull/1"}, True)
        self.store.put_setting("delivery:" + run["id"], {"head": "h", "base": "b", "branch": "main"})
        self.runtime.configure({"delivery": {"auto_merge": False}}, self.project)
        pr = {"state": "OPEN", "headRefOid": "h", "baseRefOid": "b", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime)
        command.assert_not_called()

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_native_command_cannot_install_host_git_execution_hooks(self):
        from adaptive_rsi.native import WorkspaceTools
        workspace = snapshot(self.repo, self.store.root / "native-worker")
        tools = WorkspaceTools(workspace, "implementation", self.store.root, DEFAULTS, None, [])
        result = tools.execute("run_command", {"cwd": ".", "argv": ["git", "config", "core.fsmonitor", "./malicious-monitor"]})
        self.assertNotEqual(result["exit_code"], 0)
        self.assertNotIn("malicious-monitor", (workspace / ".git/config").read_text())

    def test_host_git_does_not_execute_filters_from_global_configuration(self):
        marker = self.root / "host-execution-marker"
        config = self.root / "global-git-config"
        config.write_text('[filter "evil"]\n    clean = touch ' + str(marker) + '; cat\n')
        (self.repo / ".gitattributes").write_text("*.txt filter=evil\n")
        (self.repo / "payload.txt").write_text("candidate data")
        with patch.dict("os.environ", {"GIT_CONFIG_GLOBAL": str(config)}):
            changes(self.repo)
        self.assertFalse(marker.exists())

    def test_deferred_reassessment_uses_remote_execution_baseline_without_extra_model_calls(self):
        self.runtime.pause(self.project, False)
        task = self.runtime.goal(self.project, "Deferred work")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        from adaptive_rsi.config import fingerprint
        row = self.store.one("SELECT * FROM tasks WHERE id=?", (task,))
        signature = fingerprint({"body": row["body"], "evidence": row["evidence"], "policy": self.runtime.config(self.project)["triage"]["policy"]})
        self.store.transition(run["id"], "deferred", {"base": "remote-sha", "triage_input": signature}, True)
        for head, expected in [("remote-sha", "deferred"), ("new-remote-sha", "queued")]:
            self.runtime.request(self.project, "reassess")
            check = self.store.claim(self.project, self.runtime.config(self.project))
            with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")):
                self.runtime.process(check)
            self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], expected)
        self.assertEqual(self.runtime.agent.roles, [])

    def test_legacy_deferred_without_triage_input_is_retained_until_inputs_change(self):
        self.runtime.pause(self.project, False)
        task = self.runtime.goal(self.project, "Deferred legacy work")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(run["id"], "deferred", {"base": "old-sha", "reason": "Waiting for dependency"}, True)
        # 模拟升级前数据：没有迁移 decision，只有缺少 triage_input 的历史 run 结果。
        self.store.execute("DELETE FROM task_decisions")
        from adaptive_rsi.config import fingerprint

        def reassess(head):
            self.runtime.request(self.project, "reassess")
            check = self.store.claim(self.project, self.runtime.config(self.project))
            with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")):
                self.runtime.process(check)

        reassess("new-sha")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "deferred")
        row = self.store.one("SELECT * FROM tasks WHERE id=?", (task,))
        decision = json.loads(self.store.one("SELECT data FROM task_decisions WHERE task=?", (task,))["data"])
        self.assertEqual(decision["decision_source"], "legacy_triage")
        self.assertEqual(decision["base"], "new-sha")
        self.assertEqual(decision["triage_input"],
                         fingerprint({"body": row["body"], "evidence": row["evidence"],
                                      "policy": self.runtime.config(self.project)["triage"]["policy"]}))
        # 输入与基线均未变化：保持暂缓，不重新入队。
        reassess("new-sha")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "deferred")
        # 输入真正变化后才唤醒。
        self.store.execute("UPDATE tasks SET body=? WHERE id=?", (row["body"] + " with updated dependency", task))
        reassess("new-sha")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "queued")

    def test_tick_accepts_run_mapping_as_active_run(self):
        run = self.tracked_pr()
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "mergeable": "MERGEABLE",
              "mergeStateStatus": "CLEAN", "reviewDecision": "REVIEW_REQUIRED",
              "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr):
            tick(self.runtime, active_run={"id": run["id"]})
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")
        self.assertEqual(json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])["delivery_status"],
                         "waiting_review")

    def test_delivery_status_keeps_bounded_failing_check_details(self):
        run = self.tracked_pr()
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "mergeable": "MERGEABLE",
              "mergeStateStatus": "CLEAN", "reviewDecision": "",
              "statusCheckRollup": [
                  {"name": "verify", "conclusion": "FAILURE", "detailsUrl": "https://example.test/verify"},
                  {"name": "linux", "conclusion": "SUCCESS", "detailsUrl": "https://example.test/linux"},
                  {"name": "browser", "conclusion": "SUCCESS", "detailsUrl": "https://example.test/browser"}]}
        # 失败检查的反馈已在先前尝试记录：本轮不重排，交付状态停在 ci_failed 并携带明细。
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.record_pr_feedback", return_value=[]):
            tick(self.runtime, 1000)
        saved = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertEqual(saved["delivery_status"], "ci_failed")
        self.assertEqual(saved["delivery_checks"],
                         [{"name": "verify", "state": "FAILURE", "url": "https://example.test/verify"}])

        green = {**pr, "reviewDecision": "REVIEW_REQUIRED", "statusCheckRollup": pr["statusCheckRollup"][1:]}
        with patch("adaptive_rsi.delivery.pr_view", return_value=green):
            tick(self.runtime, 1061)
        saved = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertEqual(saved["delivery_status"], "waiting_review")
        self.assertNotIn("delivery_checks", saved)

    def test_delivery_check_details_are_bounded_and_failures_come_first(self):
        rows = [{"name": "pending-%d" % index, "status": "IN_PROGRESS"} for index in range(20)]
        rows += [{"name": "failed-%d" % index, "conclusion": "FAILURE", "detailsUrl": "u"} for index in range(3)]
        details = delivery_checks({"statusCheckRollup": rows})
        self.assertEqual(len(details), CHECK_DETAIL_LIMIT)
        self.assertEqual([item["name"] for item in details[:3]], ["failed-0", "failed-1", "failed-2"])
        self.assertEqual(details[3], {"name": "pending-0", "state": "IN_PROGRESS", "url": None})

    def assert_inconclusive_check_waits(self, conclusion):
        """取消/作废/启动失败只让 PR 停在 waiting_ci，不关 PR 也不重排任务。"""
        run = self.tracked_pr()
        self.runtime.configure({"limits": {"retries": 3}}, self.project)
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "main",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "",
              "statusCheckRollup": [
                  {"name": "verify", "conclusion": conclusion, "detailsUrl": "https://example.test/verify"},
                  {"name": "linux", "conclusion": "SUCCESS"}]}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", return_value="") as remote:
            tick(self.runtime, 1000)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        saved = json.loads(row["result"])
        self.assertEqual(row["state"], "pr_open")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "pr_open")
        self.assertEqual(saved["delivery_status"], "waiting_ci")
        self.assertIn("verify", [detail["name"] for detail in saved["delivery_checks"]])
        self.assertFalse([call for call in remote.call_args_list
                          if call.args and call.args[0][:3] == ["gh", "pr", "close"]])

    def test_cancelled_check_is_not_candidate_evidence(self):
        self.assert_inconclusive_check_waits("CANCELLED")

    def test_stale_check_is_not_candidate_evidence(self):
        self.assert_inconclusive_check_waits("STALE")

    def test_startup_failure_is_not_candidate_evidence(self):
        # 修复前 STARTUP_FAILURE 会让 PR 永久停在 ci_failed，且没有重排出口。
        self.assert_inconclusive_check_waits("STARTUP_FAILURE")

    def test_attributable_check_failure_still_replans_once(self):
        run = self.tracked_pr()
        self.runtime.configure({"limits": {"retries": 3}}, self.project)
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "main",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "",
              "statusCheckRollup": [{"name": "verify", "conclusion": "FAILURE"}]}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", return_value="") as remote:
            tick(self.runtime, 1000)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "superseded")
        self.assertEqual(json.loads(row["result"])["delivery_status"], "feedback_replan")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "queued")
        self.assertEqual(len([call for call in remote.call_args_list
                              if call.args and call.args[0][:3] == ["gh", "pr", "close"]]), 1)

    def test_stuck_inconclusive_checks_report_once_without_closing(self):
        run = self.tracked_pr()
        self.runtime.configure({"limits": {"retries": 3}}, self.project)
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "main",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "",
              "statusCheckRollup": [{"name": "verify", "conclusion": "CANCELLED"}]}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", return_value="") as remote:
            for step in range(11):
                tick(self.runtime, 1000 + step * 61)
        self.assertEqual(self.store.one(
            "SELECT COUNT(*) AS n FROM events WHERE kind='delivery_ci_inconclusive'")["n"], 1)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        saved = json.loads(row["result"])
        self.assertEqual(row["state"], "pr_open")
        self.assertEqual(saved["delivery_ci_inconclusive"], {
            "head": "head", "started_at": 1000, "reasons": ["CANCELLED"],
            "checks": [{"name": "verify", "state": "CANCELLED", "url": None}],
            "observations": 10, "needs_attention": True,
        })
        event = self.store.one("SELECT data FROM events WHERE kind='delivery_ci_inconclusive'")
        self.assertEqual(json.loads(event["data"]), saved["delivery_ci_inconclusive"])
        self.assertFalse([call for call in remote.call_args_list
                          if call.args and call.args[0][:3] in (["gh", "pr", "close"], ["gh", "pr", "merge"],
                                                               ["gh", "run", "rerun"])])

    def test_inconclusive_observation_restarts_only_when_evidence_changes_scope(self):
        run = self.tracked_pr()
        pr = self.pr_row("https://github.com/example/project/pull/1", "head")
        check_url = "https://github.com/example/project/actions/runs/123/job/456"
        pr["statusCheckRollup"] = [{"context": "verify", "state": "STALE", "targetUrl": check_url}]

        def result():
            return json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])

        legacy = {**result(), "delivery_status": "waiting_ci", "ci_inconclusive_ticks": 10,
                  "ci_inconclusive_reported": True}
        self.store.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(legacy), run["id"]))
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr) as view:
            tick(self.runtime, 1000)
            saved = result()
            self.assertNotIn("ci_inconclusive_reported", saved)
            observation = saved["delivery_ci_inconclusive"]
            self.assertEqual(observation["observations"], 1)
            self.assertFalse(observation["needs_attention"])
            self.assertEqual(observation["checks"], [{"name": "verify", "state": "STALE", "url": check_url}])
            view.side_effect = RuntimeError("GitHub temporarily unavailable")
            tick(self.runtime, 1061)
            self.assertEqual(result()["delivery_ci_inconclusive"], observation)
            view.side_effect = None
            pr["statusCheckRollup"] = [{"name": "verify", "conclusion": "STARTUP_FAILURE",
                                         "detailsUrl": check_url}]
            tick(self.runtime, 1122)
            observation = result()["delivery_ci_inconclusive"]
            self.assertEqual((observation["started_at"], observation["observations"]), (1000, 2))
            self.assertEqual(observation["reasons"], ["STARTUP_FAILURE"])

            # A newly sealed head has independent observations even if its conclusion is identical.
            self.store.put_setting("delivery:" + run["id"], {"head": "next", "base": "base", "branch": "main"})
            pr["headRefOid"] = "next"
            tick(self.runtime, 1183)
            next_head = result()["delivery_ci_inconclusive"]
            self.assertEqual((next_head["head"], next_head["started_at"], next_head["observations"]),
                             ("next", 1183, 1))

            pr["statusCheckRollup"] = [{"name": "verify", "status": "IN_PROGRESS"}]
            tick(self.runtime, 1244)
            self.assertNotIn("delivery_ci_inconclusive", result())
            self.assertEqual(result()["delivery_status"], "waiting_ci")
            pr["statusCheckRollup"] = [{"name": "verify", "conclusion": "CANCELLED"}]
            tick(self.runtime, 1305)
            self.assertEqual(result()["delivery_ci_inconclusive"]["started_at"], 1305)
            pr["statusCheckRollup"] = [{"name": "verify", "conclusion": "SUCCESS"}]
            tick(self.runtime, 1366)
            self.assertNotIn("delivery_ci_inconclusive", result())
            self.assertEqual(result()["delivery_status"], "waiting_review")

    def test_inconclusive_check_conclusions_are_context_not_replan_evidence(self):
        from adaptive_rsi.delivery import pr_feedback_context, record_pr_feedback
        run = self.tracked_pr()
        for conclusion in ("CANCELLED", "STALE", "STARTUP_FAILURE"):
            self.assertEqual(record_pr_feedback(self.store, run, "pr", {
                "statusCheckRollup": [{"name": "verify-" + conclusion.lower(), "conclusion": conclusion}]}), [])
        context = pr_feedback_context(self.store, self.project, run["task"])
        self.assertEqual(sorted(item["state"] for item in context),
                         ["CANCELLED", "STALE", "STARTUP_FAILURE"])
        self.assertTrue(all(item["kind"] == "ci" for item in context))

    def test_merged_tasks_still_trigger_strategy_evolution_and_reverts_reach_planning(self):
        self.runtime.pause(self.project, False)
        self.runtime.configure({"evolution": {"enabled": True, "every_completed": 2}}, self.project)
        runs = []
        for _ in range(2):
            self.runtime.goal(self.project, "Completed improvement")
            run = self.store.claim(self.project, self.runtime.config(self.project))
            self.store.transition(run["id"], "merged", {"feedback": {"state": "verified"}}, True)
            runs.append(run)
        self.runtime.maybe_evolve(self.project, self.runtime.config(self.project))
        self.assertTrue(self.store.one("SELECT 1 FROM tasks WHERE source='system_evolve' AND state='queued'"))
        self.store.execute("UPDATE runs SET state='reverted',result=? WHERE id=?", (encode({"feedback": {"state": "reverted"}}), runs[0]["id"]))
        self.assertIn("reverted", [item["feedback"]["state"] for item in self.runtime.outcomes(self.project)])

    def tracked_pr(self, url="https://github.com/example/project/pull/1", head="head"):
        if "origin" not in git(self.repo, "remote").split():
            git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        self.runtime.configure({"github": {"repository": "example/project"}, "delivery": {"mode": "pr", "auto_merge": True}}, self.project)
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(run["id"], "pr_open", {"pr": url}, True)
        self.store.put_setting("delivery:" + run["id"], {"head": head, "base": "base", "branch": "main"})
        self.store.put_setting("run-baseline:" + run["id"], {"repository": "example/project", "branch": "main", "sha": "base"})
        return run

    @staticmethod
    def pr_row(url, head):
        return {"url": url, "state": "OPEN", "headRefOid": head, "baseRefOid": "base",
                "baseRefName": "main", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                "reviewDecision": "REVIEW_REQUIRED", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}

    def tracked_prs(self, count=3):
        urls = ["https://github.com/example/project/pull/%d" % number for number in range(1, count + 1)]
        runs = [self.tracked_pr(url, "head%d" % number) for number, url in enumerate(urls, 1)]
        return urls, runs, [self.pr_row(url, "head%d" % number) for number, url in enumerate(urls, 1)]

    def tick_with_remote(self, view):
        """Run one tick with a stubbed gh; any bulk listing is a failure."""
        commands = []

        def remote(argv, **kwargs):
            commands.append(list(argv))
            if argv[:3] == ["gh", "pr", "view"]:
                return json.dumps(view(argv[3]))
            raise AssertionError("unexpected remote read: " + " ".join(argv))
        with patch("adaptive_rsi.delivery.checked", side_effect=remote):
            tick(self.runtime, 1000)
        return commands

    def assert_tracked_status(self, runs, status="waiting_review"):
        for run in runs:
            saved = json.loads(self.store.one("SELECT result FROM runs WHERE id=?",
                                              (run["id"],))["result"])
            self.assertEqual(saved["delivery_status"], status)

    def assert_no_bulk_list_events(self):
        # 批量列表读已移除：无论成功、满页还是超时，都不该再出现这两类事件。
        self.assertEqual(self.store.one(
            "SELECT COUNT(*) AS n FROM events WHERE kind IN "
            "('delivery_pr_list_error','delivery_pr_page_full')")["n"], 0)

    def test_tick_reads_each_tracked_pr_exactly_once_without_bulk_listing(self):
        urls, runs, rows = self.tracked_prs()
        with patch("adaptive_rsi.delivery.origin_repository", return_value="example/project") as probe:
            commands = self.tick_with_remote(lambda url: rows[urls.index(url)])
        # 批量 gh pr list 在 PR 较多的仓库稳定 502/504；每个受跟踪 PR 恰好精确读一次。
        self.assertEqual([call[:3] for call in commands], [["gh", "pr", "view"]] * len(urls))
        self.assertEqual([call[3] for call in commands], urls)
        # 同一 tick 内 origin 探测也只做一次，逐 run 重复探测不随 PR 数增长。
        probe.assert_called_once_with(str(self.repo))
        self.assert_no_bulk_list_events()
        self.assert_tracked_status(runs)

    def test_cancelled_read_propagates_instead_of_logging_a_delivery_error(self):
        # 暂停/取消是正常控制流：Cancelled 必须交给运行器收尾为 interrupted，
        # 既不能写 delivery_error，也不能被当成一次失败的远端读继续跟踪。
        self.tracked_pr()
        with patch("adaptive_rsi.delivery.pr_view",
                   side_effect=Cancelled("Project paused or run cancelled")):
            with self.assertRaises(Cancelled):
                tick(self.runtime, 1000)
        self.assertEqual(self.store.query("SELECT * FROM events WHERE kind='delivery_error'"), [])
        self.assertEqual(self.store.one("SELECT COUNT(*) AS n FROM runs WHERE state='pr_open'")["n"], 1)

    def test_failed_exact_read_does_not_affect_other_tracked_prs(self):
        urls, runs, rows = self.tracked_prs()

        def view(url):
            if url == urls[2]:
                raise ProcessError({"stderr": "Authorization: Bearer credential-fixture"})
            return rows[urls.index(url)]
        commands = self.tick_with_remote(view)
        self.assertEqual([call[3] for call in commands], urls)
        self.assert_tracked_status(runs[:2])
        # 单条读失败只把该 run 记成 delivery_error，其它 run 的状态照常推进。
        self.assertEqual(self.store.query("SELECT message FROM events WHERE kind='delivery_error'"),
                         [{"message": "GitHub PR snapshot unavailable"}])
        self.assert_no_bulk_list_events()
        failed = self.store.one("SELECT result FROM runs WHERE id=?", (runs[2]["id"],))["result"]
        self.assertNotIn("delivery_status", json.loads(failed))

    def test_many_tracked_prs_never_list_the_whole_repository_or_drop_a_page(self):
        urls, runs, rows = self.tracked_prs(25)
        commands = self.tick_with_remote(lambda url: rows[urls.index(url)])
        # 不再预读整页，也就不存在「满页丢弃」：每个 URL 各读一次，数量再多也一样。
        self.assertEqual(sorted(call[3] for call in commands), sorted(urls))
        self.assertFalse([call for call in commands if call[:3] == ["gh", "pr", "list"]])
        self.assert_no_bulk_list_events()
        self.assert_tracked_status(runs)

    def test_tracking_feedback_requeues_once_and_preserves_evidence(self):
        from adaptive_rsi.delivery import pr_feedback_context
        run = self.tracked_pr()
        self.runtime.configure({"limits": {"retries": 3}}, self.project)
        before = self.store.one("SELECT evidence FROM tasks WHERE id=?", (run["task"],))["evidence"]
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base",
              "comments": [{"id": "c1", "body": "Please add a test"}],
              "reviews": [{"id": "r1", "body": "Fix edge case", "state": "CHANGES_REQUESTED"}],
              "statusCheckRollup": [{"name": "verify", "conclusion": "FAILURE"}]}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), patch("adaptive_rsi.delivery.checked", return_value="") as remote:
            tick(self.runtime, 1000)
            tick(self.runtime, 1061)
        self.assertEqual(len(pr_feedback_context(self.store, self.project, run["task"])), 3)
        task = self.store.one("SELECT state,evidence FROM tasks WHERE id=?", (run["task"],))
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["evidence"], before)
        saved = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(saved["state"], "superseded")
        self.assertEqual(json.loads(saved["result"])["delivery_status"], "feedback_replan")
        self.assertEqual(remote.call_count, 1)
        fresh = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(fresh["task"], run["task"])
        self.assertEqual(len(pr_feedback_context(self.store, self.project, fresh["task"])), 3)

    def inline_review_fixture(self):
        url, head = "https://github.com/example/project/pull/1", "a" * 40
        run = self.tracked_pr(url, head)
        review = {"id": "PRR_kwDOExact", "body": "", "state": "CHANGES_REQUESTED",
                  "author": {"login": "reviewer"}, "submittedAt": "2026-12-07T10:00:00Z"}
        pr = {**self.pr_row(url, head), "reviews": [review], "reviewDecision": "CHANGES_REQUESTED"}
        node = {"id": review["id"], "url": url + "#pullrequestreview-3456789012",
                "state": review["state"], "commit": {"oid": head},
                "author": {"__typename": "User", "login": "reviewer"},
                "pullRequest": {key: pr[key] for key in ("url", "state", "headRefOid", "reviewDecision")}}
        comment = {"id": 101, "pull_request_review_id": 3456789012, "original_commit_id": head,
                   "pull_request_url": "https://api.github.com/repos/example/project/pulls/1",
                   "user": {"login": "reviewer", "type": "User"}, "path": "calculator.py",
                   "line": 12, "original_line": 11, "body": "Handle empty input here."}
        return run, pr, node, comment

    def test_inline_review_exact_paginated_evidence_precedes_close_and_is_deduplicated(self):
        from adaptive_rsi.delivery import pr_feedback_context
        run, pr, node, comment = self.inline_review_fixture()
        commands = []
        file_comment = dict(comment, id=102, line=None, original_line=None,
                            body="Check this file. GH_TOKEN=credential-fixture")

        def remote(argv, **kwargs):
            commands.append(argv)
            if argv[1:4] == ["pr", "close", pr["url"]]:
                context = pr_feedback_context(self.store, self.project, run["task"])
                evidence = context[-1]["inline_review"]
                self.assertEqual(evidence["status"], "filtered_or_limited")
                self.assertEqual(evidence["head"], pr["headRefOid"])
                self.assertEqual([row["id"] for row in evidence["comments"]], [101, 102])
                self.assertEqual(evidence["comments"][0], {"id": 101, "path": "calculator.py", "line": 12,
                                                           "original_line": 11, "body": comment["body"]})
                self.assertNotIn("line", evidence["comments"][1])
                self.assertNotIn("credential-fixture", encode(context))
                return ""
            self.assertLessEqual(kwargs["timeout"], 4)
            self.assertEqual(argv[:4], ["gh", "api", "--hostname", "github.com"])
            if argv[4] == "graphql":
                self.assertIn("id=" + node["id"], argv)
                return encode({"data": {"node": node}})
            self.assertEqual(argv[4:8], ["--include", "--method", "GET",
                                        "repos/example/project/pulls/1/reviews/3456789012/comments"])
            if "page=1" in argv:
                return ('HTTP/2.0 200 OK\nLink: <https://other.invalid/untrusted>; rel="next"\n\n' +
                        encode([comment, dict(comment, id=103, pull_request_review_id=123, body="other review")]))
            self.assertIn("page=2", argv)
            return "HTTP/2.0 200 OK\n\n" + encode([comment, file_comment,
                dict(comment, id=104, original_commit_id="b" * 40, body="other commit"),
                dict(comment, id=105, user={"login": "reviewer", "type": "Bot"}, body="bot reply")])

        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", side_effect=remote):
            tick(self.runtime, 1000)
            tick(self.runtime, 1061)
        self.assertEqual(len(commands), 4)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "superseded")

    def test_inline_review_failure_holds_close_and_retries_without_exposing_command_output(self):
        from adaptive_rsi.delivery import pr_feedback_context
        run, pr, node, comment = self.inline_review_fixture()
        pr["statusCheckRollup"] = [{"name": "verify", "conclusion": "FAILURE"}]
        other_url = "https://github.com/example/project/pull/2"
        other = self.tracked_pr(other_url)
        commands = []

        def remote(argv, **kwargs):
            commands.append(argv)
            if argv[1:3] == ["pr", "close"]:
                return ""
            if argv[4] == "graphql":
                return encode({"data": {"node": node}})
            if "page=1" in argv:
                return ('HTTP/2.0 200 OK\nLink: <unused>; rel="next"\n\n' + encode([comment]))
            raise ProcessError({"stderr": "Authorization: Bearer credential-fixture"})

        with patch("adaptive_rsi.delivery.pr_view", side_effect=lambda repo, url:
                   pr if url == pr["url"] else self.pr_row(other_url, "head")), \
                patch("adaptive_rsi.delivery.checked", side_effect=remote):
            tick(self.runtime, 1000)
        self.assertEqual([argv[1] for argv in commands], ["api", "api", "api"])
        self.assert_tracked_status([other])
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")
        context = pr_feedback_context(self.store, self.project, run["task"])
        self.assertEqual(context[-1]["inline_review"], {"status": "unavailable"})
        self.assertFalse(self.store.query("SELECT key FROM settings WHERE key LIKE 'handled:%'"))
        self.assertNotIn("credential-fixture", encode(context) + encode(self.store.query(
            "SELECT message, data FROM events WHERE run=?", (run["id"],))))

        with patch("adaptive_rsi.delivery.pr_view", side_effect=lambda repo, url:
                   pr if url == pr["url"] else self.pr_row(other_url, "head")), \
                patch("adaptive_rsi.delivery.checked", side_effect=[encode({"data": {"node": node}}),
                                                                   "HTTP/2.0 200 OK\n\n" + encode([comment]), ""]) as gh:
            tick(self.runtime, 1061)
        self.assertEqual(gh.call_count, 3)
        self.assertEqual(gh.call_args.args[0][1:3], ["pr", "close"])
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "superseded")
        context = pr_feedback_context(self.store, self.project, run["task"])
        self.assertEqual([row["inline_review"]["status"] for row in context if "inline_review" in row], ["complete"])

    def test_inline_review_skips_four_newer_stale_reviews_before_reading_current_review(self):
        from adaptive_rsi.delivery import pr_feedback_context
        run, pr, node, comment = self.inline_review_fixture()
        current = dict(pr["reviews"][0], commit={"oid": pr["headRefOid"]})
        pr["reviews"] = [current] + [dict(current, id=f"PRR_Stale{index}", commit={"oid": "b" * 40},
                                         submittedAt=f"2026-12-07T10:0{index + 1}:00Z") for index in range(4)]
        pr["statusCheckRollup"] = [{"name": "verify", "conclusion": "FAILURE"}]

        def remote(argv, **kwargs):
            if argv[1:3] == ["pr", "close"]:
                evidence = [row for row in pr_feedback_context(self.store, self.project, run["task"])
                            if "inline_review" in row]
                self.assertEqual([(row["id"], row["inline_review"]["comments"][0]["id"]) for row in evidence],
                                 [(current["id"], comment["id"])])
                self.assertEqual(len(self.store.query("SELECT key FROM settings WHERE key LIKE 'handled:%'")), 2)
                return ""
            if argv[4] == "graphql":
                self.assertIn("id=" + current["id"], argv)
                return encode({"data": {"node": node}})
            self.assertIn("page=1", argv)
            # GitHub returned exactly per_page rows without a next link.
            self.assertEqual(argv[7], "repos/example/project/pulls/1/reviews/3456789012/comments")
            return "HTTP/2.0 200 OK\r\n\r\n" + encode([dict(comment, id=comment["id"] + index) for index in range(20)])

        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", side_effect=remote) as gh:
            tick(self.runtime, 1000)
        self.assertEqual([call.args[0][1:3] for call in gh.call_args_list],
                         [["api", "--hostname"], ["api", "--hostname"], ["pr", "close"]])
        saved = self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(saved["state"], "superseded")

    def test_inline_review_missing_snapshot_commit_uses_graphql_and_preserves_metadata_fallback(self):
        run, pr, node, _comment = self.inline_review_fixture()
        # An authoritative old commit rules out a trigger even when the snapshot omits commit.
        old_node = dict(node, commit={"oid": "b" * 40})
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", return_value=encode({"data": {"node": old_node}})) as gh:
            tick(self.runtime, 1000)
            tick(self.runtime, 1061)
        gh.assert_called_once()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")
        self.assertFalse(self.store.query("SELECT key FROM settings WHERE key LIKE 'handled:%'"))

        # A different legacy review has no commit in either response, so its body remains actionable.
        legacy = dict(pr["reviews"][0], id="PRR_Legacy", body="Handle empty input here.")
        pr["reviews"].append(legacy)
        legacy_node = dict(node, id=legacy["id"], commit=None)
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", side_effect=[encode({"data": {"node": legacy_node}}), ""]) as gh:
            tick(self.runtime, 1122)
        self.assertEqual(gh.call_count, 2)
        self.assertIn("id=" + legacy["id"], gh.call_args_list[0].args[0])
        self.assertEqual(gh.call_args.args[0][1:3], ["pr", "close"])
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "superseded")

    def test_inline_review_limit_waits_and_retries_without_starving_remaining_reviews(self):
        from adaptive_rsi.delivery import pr_feedback_context
        run, pr, node, comment = self.inline_review_fixture()
        pr["reviews"] = [dict(pr["reviews"][0], id=f"PRR_Review{index}", commit={"oid": pr["headRefOid"]})
                         for index in range(6)]
        attempts, pages, closed = [], [], []
        unavailable = {2, 3, 4, 5}

        def remote(argv, **kwargs):
            if argv[1:3] == ["pr", "close"]:
                context = pr_feedback_context(self.store, self.project, run["task"])
                evidence = {row["id"]: row["inline_review"]["comments"][0]["id"] for row in context
                            if row.get("inline_review", {}).get("status") == "complete"}
                self.assertEqual(evidence, {f"PRR_Review{index}": 101 + index for index in range(6)})
                closed.append(argv[3])
                return ""
            if argv[4] == "graphql":
                index = int(argv[-1][-1])
                attempts.append(index)
                observed = dict(node, id=f"PRR_Review{index}",
                                url=f'{pr["url"]}#pullrequestreview-{3456789012 + index}')
                if index in unavailable:
                    if index % 2:
                        raise ProcessError({"stderr": "temporary network failure"})
                    observed["pullRequest"] = dict(node["pullRequest"], url=pr["url"] + "0")
                return encode({"data": {"node": observed}})
            index = int(argv[7].split("/")[-2]) - 3456789012
            pages.append(index)
            return "HTTP/2.0 200 OK\n\n" + encode([dict(comment, id=101 + index,
                                                          pull_request_review_id=3456789012 + index)])

        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", side_effect=remote):
            tick(self.runtime, 1000)
            self.assertEqual(attempts, [5, 4, 3, 2])
            self.assertFalse(closed)
            tick(self.runtime, 1061)
            self.assertEqual(attempts[4:6], [1, 0])
            self.assertEqual(pages, [1, 0])
            self.assertFalse(closed)
            self.assertFalse(self.store.query("SELECT key FROM settings WHERE key LIKE 'handled:%'"))
            unavailable.clear()
            tick(self.runtime, 1122)
        self.assertEqual(sorted(pages), list(range(6)))
        self.assertEqual(closed, [pr["url"]])
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "superseded")

    def test_inline_review_skips_approved_automated_and_untracked_feedback(self):
        run, pr, node, _comment = self.inline_review_fixture()
        review = pr["reviews"][0]
        approved = dict(review, id="PRR_Approved", state="APPROVED", submittedAt="2026-12-07T10:01:00Z")
        bot = dict(review, id="PRR_Bot", author={"login": "example[bot]"})
        for now, snapshot in enumerate((dict(pr, reviewDecision="APPROVED"),
                                        dict(pr, reviews=[review, approved, bot])), start=1):
            with patch("adaptive_rsi.delivery.pr_view", return_value=snapshot), \
                    patch("adaptive_rsi.delivery.checked") as gh, patch("adaptive_rsi.delivery.merge_gate", return_value="waiting_review"):
                tick(self.runtime, 1000 + now * 61)
            gh.assert_not_called()
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", return_value=encode({"data": {"node": {
                    **node, "pullRequest": {**node["pullRequest"], "url": pr["url"] + "0"}}}})) as gh:
            tick(self.runtime, 1200)
        self.assertEqual(gh.call_count, 1)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")

    def test_feedback_types_and_deduplication_across_observations(self):
        from adaptive_rsi.delivery import record_pr_feedback, _supersede_pr
        run = self.tracked_pr()
        # 普通评论只作为上下文，赞许或说明不能关掉本可合并的 PR。
        self.assertFalse(record_pr_feedback(self.store, run, "pr", {
            "comments": [{"id": "c", "body": "LGTM, thanks!"}]}))
        for feedback in (
            {"reviews": [{"id": "r", "body": "", "state": "CHANGES_REQUESTED"}]},
            {"statusCheckRollup": [{"name": "tests", "conclusion": "FAILURE"}]},
        ):
            self.assertTrue(record_pr_feedback(self.store, run, "pr", feedback))
        self.assertFalse(record_pr_feedback(self.store, run, "pr", {
            "reviews": [{"id": "approved", "body": "Looks good", "state": "APPROVED"}]}))
        keys = record_pr_feedback(self.store, run, "pr", {
            "reviews": [{"id": "r", "body": "", "state": "CHANGES_REQUESTED"}]})
        self.assertTrue(keys)
        self.assertTrue(_supersede_pr(self.store, run, {"pr": "pr"}, "queued", 1000, keys))
        # The same observation from another run is still already handled.
        other = dict(run, id="another-run")
        self.assertEqual(keys, record_pr_feedback(self.store, other, "pr", {
            "reviews": [{"id": "r", "body": "", "state": "CHANGES_REQUESTED"}]}))
        self.assertIsNotNone(self.store.one("SELECT 1 FROM settings WHERE key=?", ("handled:" + keys[0],)))

    def test_new_attempt_with_the_same_failing_check_still_replans_once(self):
        from adaptive_rsi.delivery import record_pr_feedback, _supersede_pr
        run = self.tracked_pr()
        failure = {"statusCheckRollup": [{"name": "verify", "conclusion": "FAILURE"}]}
        first = record_pr_feedback(self.store, run, "pr-1", failure)
        self.assertTrue(_supersede_pr(self.store, run, {"pr": "pr-1"}, "queued", 1000, first))
        retry = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertIsNotNone(retry)
        self.store.execute("UPDATE runs SET state='pr_open' WHERE id=?", (retry["id"],))
        second = record_pr_feedback(self.store, dict(retry), "pr-2", failure)
        self.assertTrue(second)
        self.assertNotEqual(first, second)

    def test_edited_review_keeps_identity_and_does_not_replan_again(self):
        from adaptive_rsi.delivery import record_pr_feedback, _supersede_pr
        run = self.tracked_pr()
        review = {"id": "r1", "body": "Fix edge case", "state": "CHANGES_REQUESTED",
                  "author": {"login": "reviewer"}, "submittedAt": "2026-11-03T00:00:00Z"}
        first = record_pr_feedback(self.store, run, "pr", {"reviews": [review]})
        self.assertTrue(first)
        self.assertTrue(_supersede_pr(self.store, run, {"pr": "pr"}, "queued", 1000, first))
        retry = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertIsNotNone(retry)
        self.store.execute("UPDATE runs SET state='pr_open' WHERE id=?", (retry["id"],))
        self.store.execute("UPDATE tasks SET state='pr_open' WHERE id=?", (retry["task"],))
        # 同一条评审被编辑（id 不变，body/updatedAt 变化）不产生新身份；
        # handled 已核销，eligible 满足时 unseen 仍为空，不再重排。
        edited = dict(review, body="Fix edge case.", updatedAt="2026-11-03T01:00:00Z")
        second = record_pr_feedback(self.store, dict(retry), "pr", {"reviews": [edited]})
        self.assertEqual(first, second)
        self.assertFalse(_supersede_pr(self.store, dict(retry), {"pr": "pr"}, "queued", 1060, second))

    def test_new_review_id_still_triggers_one_replan(self):
        from adaptive_rsi.delivery import record_pr_feedback, _supersede_pr
        run = self.tracked_pr()
        review = {"id": "r1", "body": "Fix edge case", "state": "CHANGES_REQUESTED",
                  "author": {"login": "reviewer"}, "submittedAt": "2026-11-03T00:00:00Z"}
        first = record_pr_feedback(self.store, run, "pr", {"reviews": [review]})
        self.assertTrue(_supersede_pr(self.store, run, {"pr": "pr"}, "queued", 1000, first))
        retry = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertIsNotNone(retry)
        self.store.execute("UPDATE runs SET state='pr_open' WHERE id=?", (retry["id"],))
        self.store.execute("UPDATE tasks SET state='pr_open' WHERE id=?", (retry["task"],))
        # 旧评审的编辑版本（r1）已被核销，但新评审 id 仍是未见过的新信号，照常重排一次。
        edited = dict(review, body="Fix edge case.", updatedAt="2026-11-03T01:00:00Z")
        fresh = {"id": "r2", "body": "Also handle empty input", "state": "CHANGES_REQUESTED",
                 "author": {"login": "reviewer"}, "submittedAt": "2026-11-03T02:00:00Z"}
        keys = record_pr_feedback(self.store, dict(retry), "pr", {"reviews": [edited, fresh]})
        self.assertEqual(len(keys), 2)
        self.assertIn(first[0], keys)
        self.assertTrue(_supersede_pr(self.store, dict(retry), {"pr": "pr"}, "queued", 1060, keys))

    def test_feedback_replan_transaction_rolls_back_on_task_failure(self):
        from adaptive_rsi.delivery import record_pr_feedback, _supersede_pr
        run = self.tracked_pr()
        keys = record_pr_feedback(self.store, run, "pr", {
            "statusCheckRollup": [{"name": "verify", "conclusion": "FAILURE"}]})
        self.assertTrue(keys)
        self.store.execute("CREATE TRIGGER reject_feedback BEFORE UPDATE OF state ON tasks "
                           "BEGIN SELECT RAISE(ABORT, 'failure'); END")
        with self.assertRaises(Exception):
            _supersede_pr(self.store, run, {"pr": "pr"}, "queued", 1000, keys)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")
        self.assertIsNone(self.store.one("SELECT 1 FROM settings WHERE key=?", ("handled:" + keys[0],)))

    def test_record_failure_does_not_prevent_merged_reconciliation(self):
        run = self.tracked_pr()
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base", "mergeCommit": {"oid": "merged-sha"}}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.record_pr_feedback", side_effect=RuntimeError("record failure")), \
                patch("adaptive_rsi.delivery.feedback"):
            tick(self.runtime, time.time())
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "merged")
        self.assertEqual(json.loads(row["result"])["merged_sha"], "merged-sha")

    def test_feedback_failure_preserves_merge_metadata_for_retry(self):
        run = self.tracked_pr()
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base", "mergeCommit": {"oid": "merged-sha"}}
        now = time.time()
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), patch("adaptive_rsi.delivery.feedback", side_effect=RuntimeError("temporary fetch failure")):
            tick(self.runtime, now)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "merged")
        self.assertEqual(json.loads(row["result"])["merged_sha"], "merged-sha")
        with patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime, now + 61)
        feedback.assert_called_once()

    def test_retargeted_pr_cannot_merge_into_another_branch_at_the_same_sha(self):
        self.tracked_pr()
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "other",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), patch("adaptive_rsi.delivery.checked", return_value="") as command:
            tick(self.runtime)
        self.assertEqual(command.call_count, 1)
        self.assertIn("close", command.call_args.args[0])

    def test_stale_close_failure_survives_restart_without_overwriting_fresh_task(self):
        run = self.tracked_pr()
        self.runtime.configure({"limits": {"retries": 3}}, self.project)
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "new-base",
              "baseRefName": "main", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        now = time.time()
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", side_effect=RuntimeError("close response lost")):
            tick(self.runtime, now)
        saved = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(saved["state"], "superseded")
        self.assertTrue(json.loads(saved["result"])["close_pending"])
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "queued")
        # Pending close intent must retain the target metadata even past retention.
        self.store.execute("UPDATE runs SET ended=? WHERE id=?", (now - 120 * 86400, run["id"]))
        self.runtime.maintenance()
        self.assertIsNotNone(self.store.setting("delivery:" + run["id"]))
        self.assertIsNotNone(self.store.setting("run-baseline:" + run["id"]))
        self.runtime.close()
        self.store = Store(self.root / "state")
        self.runtime = Runtime(self.store, FakeAgent())
        self.runtime.revise_task(run["task"], "Keep new requirements")
        fresh = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(fresh["task"], run["task"])
        self.store.transition(fresh["id"], "failed", {"reason": "new verification fails"}, True)
        pr["state"] = "CLOSED"
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr) as view, \
                patch("adaptive_rsi.delivery.checked") as remote:
            # 关闭失败后按退避重试：首次失败 5 分钟内不再触碰远端。
            tick(self.runtime, now + 400)
            tick(self.runtime, now + 461)
        remote.assert_not_called()
        view.assert_called_once()
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "failed")
        self.runtime.retry(run["task"])
        self.assertEqual(self.store.claim(self.project, self.runtime.config(self.project))["task"], run["task"])
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertFalse(result["close_pending"])
        self.assertEqual(result["close_status"], "closed")
        self.assertEqual(result["pr"], "https://github.com/example/project/pull/1")

    def test_close_intent_is_scheduled_and_retries_only_after_observing_open_pr(self):
        from adaptive_rsi.delivery import schedule
        run = self.tracked_pr()
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "new-base"}
        now = time.time()
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", side_effect=RuntimeError("close failed")):
            tick(self.runtime, now)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "blocked")
        schedule(self.runtime, now + 61)
        tracking = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(self.store.one("SELECT source FROM tasks WHERE id=?", (tracking["task"],))["source"], "system_delivery")
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr) as view, \
                patch("adaptive_rsi.delivery.checked", return_value="") as remote:
            # 关闭失败后要等退避到期才重试，仍先观察远端状态再关闭。
            tick(self.runtime, now + 400, project_id=self.project, active_run=tracking["id"])
            view.assert_called_once()
            remote.assert_called_once_with(["gh", "pr", "close", "https://github.com/example/project/pull/1",
                                            "--repo", "example/project"])
        self.store.transition(tracking["id"], "completed", {}, True)
        with patch("adaptive_rsi.delivery.pr_view") as view, patch("adaptive_rsi.delivery.checked") as remote:
            tick(self.runtime, now + 461)
        view.assert_not_called()
        remote.assert_not_called()

    def test_schedule_does_not_reset_a_running_delivery_task(self):
        from adaptive_rsi.delivery import schedule
        self.tracked_pr()
        self.store.add_task(self.project, "system_delivery", "system:delivery",
                            "PR tracking and post-merge verification", priority=110)
        row = self.store.one("SELECT id FROM tasks WHERE project=? AND fingerprint='system:delivery'", (self.project,))
        now = time.time()
        for index, state in enumerate(["executing", "evaluating"]):
            self.store.execute("UPDATE tasks SET state=? WHERE id=?", (state, row["id"]))
            schedule(self.runtime, now + 61 * index)
            self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (row["id"],))["state"], state)
        self.store.execute("UPDATE tasks SET state='queued',available=0 WHERE id=?", (row["id"],))
        schedule(self.runtime, now + 122)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (row["id"],))["state"], "queued")

    def test_pending_close_keeps_missing_merge_oid_retryable_instead_of_dropping_it(self):
        run = self.tracked_pr()
        outcome = {"pr": "https://github.com/example/project/pull/1", "replanned": True, "close_pending": True}
        self.store.execute("UPDATE runs SET state='superseded',result=? WHERE id=?", (encode(outcome), run["id"]))
        self.store.execute("UPDATE tasks SET state='queued' WHERE id=?", (run["task"],))
        now = time.time()
        with patch("adaptive_rsi.delivery.pr_view", side_effect=RuntimeError("remote unavailable")), \
                patch("adaptive_rsi.delivery.checked") as remote:
            tick(self.runtime, now)
        remote.assert_not_called()
        self.assertTrue(json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])["close_pending"])
        with patch("adaptive_rsi.delivery.pr_view", return_value={"state": "MERGED"}), \
                patch("adaptive_rsi.delivery.checked") as remote, patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime, now + 61)
        remote.assert_not_called()
        feedback.assert_not_called()
        # 合并事实已确认但拿不到 mergeCommit.oid：保留关闭意图等下一 tick 复查补齐，
        # 不能落成「已合并却没有 merged_sha」后从扫描中消失。
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "superseded")
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertEqual(result["close_status"], "merged")
        self.assertEqual(result["delivery_status"], "merge_sha_pending")
        self.assertTrue(result["close_pending"])
        self.assertIsNone(result.get("merged_sha"))
        # 已合入的改动不再被重新实现：任务保留重排意图但进入 blocked。
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "blocked")
        events = "SELECT count(*) AS n FROM events WHERE run=? AND kind='delivery_merged_after_supersede'"
        self.assertEqual(self.store.one(events, (run["id"],))["n"], 1)

        # oid 补齐后 run 推进到 merged，反馈接管；重复观察不应再刷一条事件。
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base",
              "mergeCommit": {"oid": "merged-sha"}}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime, now + 122)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "merged")
        self.assertEqual(json.loads(row["result"])["merged_sha"], "merged-sha")
        feedback.assert_called_once()
        self.assertEqual(self.store.one(events, (run["id"],))["n"], 1)

    def test_superseded_merge_records_evidence_and_blocks_the_replanned_task(self):
        run = self.tracked_pr()
        outcome = {"pr": "https://github.com/example/project/pull/1", "replanned": True, "close_pending": True}
        self.store.execute("UPDATE runs SET state='superseded',result=? WHERE id=?", (encode(outcome), run["id"]))
        self.store.execute("UPDATE tasks SET state='queued' WHERE id=?", (run["task"],))
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base", "mergeCommit": {"oid": "merged-sha"},
              "mergedAt": "2026-12-07T10:00:00.125Z"}
        now = 1796637720
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked") as remote, \
                patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime, now)
        # 已合入的 PR 不需要任何远端写；合并证据要能被合并后验证与发布推进接手。
        remote.assert_not_called()
        feedback.assert_called_once()
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "merged")
        result = json.loads(row["result"])
        self.assertEqual(result["merged_sha"], "merged-sha")
        self.assertEqual(result["github_merged_at"], 1796637600.125)
        self.assertEqual(result["merged_at"], now)
        self.assertEqual(result["delivery_status"], "merged")
        self.assertEqual(result["close_status"], "merged")
        self.assertFalse(result["close_pending"])
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "blocked")
        self.assertEqual(self.store.one(
            "SELECT count(*) AS n FROM events WHERE run=? AND kind='delivery_merged_after_supersede'",
            (run["id"],))["n"], 1)

    def test_superseded_merge_keeps_newer_attempt_and_its_task_state(self):
        run = self.tracked_pr()
        self.store.execute("UPDATE tasks SET state='queued' WHERE id=?", (run["task"],))
        newer = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertEqual(newer["task"], run["task"])
        self.store.execute("UPDATE runs SET started=? WHERE id=?", (run["started"] + 1, newer["id"]))
        task_state = self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"]
        outcome = {"pr": "https://github.com/example/project/pull/1", "replanned": True, "close_pending": True}
        self.store.execute("UPDATE runs SET state='superseded',result=? WHERE id=?", (encode(outcome), run["id"]))
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base", "mergeCommit": {"oid": "merged-sha"}}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime, time.time(), project_id=self.project, active_run=newer["id"])
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "merged")
        self.assertEqual(json.loads(row["result"])["merged_sha"], "merged-sha")
        # 旧 run 仍需合并后验证，但不得代替新 run 收尾。
        feedback.assert_called_once()
        self.assertEqual(self.store.one(
            "SELECT count(*) AS n FROM events WHERE run=? AND kind='delivery_merged_after_supersede'",
            (run["id"],))["n"], 1)
        # 新 run 仍持有该任务：绝不改写它的任务状态，也不替它收尾。
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], task_state)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (newer["id"],))["state"], newer["state"])

    def test_merge_intent_reconciliation_distinguishes_local_from_manual_merge(self):
        run = self.tracked_pr()
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base", "mergeCommit": {"oid": "merged-sha"}}
        # 崩溃前已记录 merge-intent：重启后对账应识别「本进程发起的合并」并收尾。
        self.store.put_setting("merge-intent:" + run["id"], {"head": "head", "at": 1})
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime, 120)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "merged")
        self.assertTrue(json.loads(row["result"])["merged_by_local"])
        self.assertIsNone(self.store.setting("merge-intent:" + run["id"]))
        feedback.assert_called_once()
        # 新一轮自动合并重新记录意图：合并提交后键保留，等待下次对账消费。
        self.runtime.goal(self.project, "Fix addition again")
        retried = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(retried["id"], "pr_open", {"pr": "https://github.com/example/project/pull/2"}, True)
        self.store.put_setting("delivery:" + retried["id"], {"head": "head", "base": "base", "branch": "main"})
        self.store.put_setting("run-baseline:" + retried["id"], {"repository": "example/project", "branch": "main", "sha": "base"})
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "main",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), "base", "main")), \
                patch("adaptive_rsi.delivery.checked", return_value="") as command:
            tick(self.runtime, 220)
        command.assert_called_once()
        self.assertIsNotNone(self.store.setting("merge-intent:" + retried["id"]))

    def test_merge_intent_survives_crash_before_gh_and_mismatched_head_falls_back_to_pr_view(self):
        run = self.tracked_pr()
        # merge-intent 在 gh pr merge 之前写入：进程死在 checked 调用中时它仍在。
        self.store.put_setting("merge-intent:" + run["id"], {"head": "head", "at": 1})
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "other", "mergeCommit": {"oid": "external"}}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr):
            tick(self.runtime, 120)
        # sealed 目标不匹配（baseRefName 缺失）时维持既有 unverified_merge 结论；
        # 对账只澄清发起者，不推翻结构校验。
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "unverified_merge")
        self.assertIsNone(self.store.setting("merge-intent:" + run["id"]))

    def test_manual_merge_without_merge_intent_records_external_source(self):
        run = self.tracked_pr()
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base", "mergeCommit": {"oid": "merged-sha"},
              "mergedAt": "2026-12-07T10:00:00Z"}
        now = 1796637720
        # 人工合并：无 merge-intent，结构校验通过后正常收尾但不宣称本地发起。
        with patch("adaptive_rsi.delivery.checked", return_value=encode(pr)) as command, \
                patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime, now)
        command.assert_called_once()
        self.assertIn("mergedAt", command.call_args.args[0][-1].split(","))
        feedback.assert_called_once()
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "merged")
        result = json.loads(row["result"])
        self.assertFalse(result.get("merged_by_local", False))
        self.assertEqual(result["github_merged_at"], 1796637600)
        self.assertEqual(result["merged_at"], now)
        self.assertIsNone(self.store.setting("merge-intent:" + run["id"]))

    def test_github_merged_at_rejects_untrusted_values_without_touching_local_clock(self):
        from adaptive_rsi.delivery import _record_github_merge_time
        for value in (None, 1796637600, True, {}, "2026-12-07", "2026-12-07T10:00:00",
                      "2026-12-07 10:00:00Z", "2026-02-30T10:00:00Z", "2026-12-07T10:00:00Z\n"):
            with self.subTest(value=value):
                outcome = {"merged_at": 120}
                _record_github_merge_time(outcome, {"mergedAt": value})
                self.assertEqual(outcome, {"merged_at": 120})

    def test_merge_intent_preserved_if_reconciled_run_update_fails(self):
        run = self.tracked_pr()
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base", "mergeCommit": {"oid": "merged-sha"}}
        self.store.put_setting("merge-intent:" + run["id"], {"head": "head", "at": 1})
        # 注入 runs 更新失败：验证意图删除与终态落库原子绑定，失败时不丢失意图证据。
        self.store.execute("CREATE TRIGGER fail_reconcile_update BEFORE UPDATE OF state ON runs "
                           "WHEN NEW.id='" + run["id"] + "' "
                           "BEGIN SELECT RAISE(ABORT, 'Injected reconcile failure'); END")
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr):
            tick(self.runtime, 120)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")
        self.assertIsNotNone(self.store.setting("merge-intent:" + run["id"]))

        # 故障恢复：清理注入触发器后下一次 tick 重新执行对账，仍能识别本地发起合并。
        self.store.execute("DROP TRIGGER fail_reconcile_update")
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime, 240)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "merged")
        self.assertTrue(json.loads(row["result"])["merged_by_local"])
        self.assertIsNone(self.store.setting("merge-intent:" + run["id"]))
        feedback.assert_called_once()

    def test_merge_write_backs_off_then_succeeds_and_consumes_intent(self):
        run = self.tracked_pr()
        pr = {"url": "https://github.com/example/project/pull/1", "state": "OPEN", "headRefOid": "head",
              "baseRefOid": "base", "baseRefName": "main", "mergeable": "MERGEABLE",
              "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        merges = []

        def remote(argv, **kwargs):
            if argv[:3] == ["gh", "pr", "merge"]:
                merges.append(list(argv))
                if len(merges) == 1:
                    raise ProcessError({"exit_code": 1, "stderr": "Protected branch update failed"})
            return ""

        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), "base", "main")), \
                patch("adaptive_rsi.delivery.checked", side_effect=remote):
            tick(self.runtime, 1000)
            intent = self.store.setting("merge-intent:" + run["id"])
            self.assertEqual(intent["attempts"], 1)
            self.assertIsInstance(intent["retry_at"], (int, float))
            # 退避期内：不重发远端写，也不重复写事件。
            tick(self.runtime, 1061)
            self.assertEqual(len(merges), 1)
            self.assertEqual(self.store.one(
                "SELECT count(*) AS n FROM events WHERE run=? AND kind='merge_intent_retry'",
                (run["id"],))["n"], 1)
            # 到期后再试一次：计数递增而不是被覆盖，成功后键保留待对账消费。
            tick(self.runtime, 1000 + MERGE_RETRY_INITIAL)
            self.assertEqual(len(merges), 2)
            self.assertEqual(self.store.setting("merge-intent:" + run["id"])["attempts"], 2)
        merged = {**pr, "state": "MERGED", "mergeCommit": {"oid": "merged-sha"}}
        with patch("adaptive_rsi.delivery.pr_view", return_value=merged), \
                patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime, 1000 + MERGE_RETRY_INITIAL + 61)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "merged")
        self.assertTrue(json.loads(row["result"])["merged_by_local"])
        self.assertIsNone(self.store.setting("merge-intent:" + run["id"]))

    def test_merge_write_stops_at_limit_and_records_visible_terminal_state(self):
        run = self.tracked_pr()
        pr = {"url": "https://github.com/example/project/pull/1", "state": "OPEN", "headRefOid": "head",
              "baseRefOid": "base", "baseRefName": "main", "mergeable": "MERGEABLE",
              "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        merges = []

        def remote(argv, **kwargs):
            if argv[:3] == ["gh", "pr", "merge"]:
                merges.append(list(argv))
                raise ProcessError({"exit_code": 1, "stderr": "Squash merges are not allowed on this repository"})
            return ""

        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), "base", "main")), \
                patch("adaptive_rsi.delivery.checked", side_effect=remote):
            # 每次间隔都大于最大退避窗口，确保点数只受上限约束。
            for index in range(MERGE_ATTEMPT_LIMIT):
                tick(self.runtime, 1000 + index * (MERGE_RETRY_MAX + 1))
            self.assertEqual(len(merges), MERGE_ATTEMPT_LIMIT)
            outcome = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
            self.assertNotEqual(outcome["delivery_status"], "ready")
            self.assertIn({"name": "merge", "state": "BLOCKED", "url": None}, outcome["delivery_checks"])
            # 终态只记一条事件；之后任意 tick 都不再发起远端写，也不重复告警。
            tick(self.runtime, 1000 + MERGE_ATTEMPT_LIMIT * (MERGE_RETRY_MAX + 1))
            tick(self.runtime, 1000 + (MERGE_ATTEMPT_LIMIT + 1) * (MERGE_RETRY_MAX + 1))
            self.assertEqual(len(merges), MERGE_ATTEMPT_LIMIT)
            self.assertEqual(self.store.one(
                "SELECT count(*) AS n FROM events WHERE run=? AND kind='merge_abandoned'",
                (run["id"],))["n"], 1)
            self.assertEqual(self.store.one(
                "SELECT count(*) AS n FROM events WHERE run=? AND kind='merge_intent_retry'",
                (run["id"],))["n"], MERGE_ATTEMPT_LIMIT - 1)
            self.assertIsNotNone(self.store.setting("merge-intent:" + run["id"]))
            outcome = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
            self.assertNotEqual(outcome["delivery_status"], "ready")

    def test_merged_pr_without_merge_oid_keeps_task_open_for_oid_retry(self):
        # MERGED 但 mergeCommit.oid 缺失（merge-queue/GC）是有意保留 pr_open 的重试路径：
        # run 记 merge_sha_pending 等下一轮补齐 oid。回归前 bug：无论 target_state 一律把
        # task 置 merged，下一轮 tick 检测到 task!=pr_open 就把 run 置 superseded、关闭证据
        # 记 close_status=merged，已合并 PR 的反馈/监控永久丢失。
        run = self.tracked_pr()
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base", "mergeCommit": None}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr):
            tick(self.runtime, 120)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        outcome = json.loads(row["result"])
        self.assertEqual(row["state"], "pr_open")
        self.assertEqual(outcome["delivery_status"], "merge_sha_pending")
        # task 必须保持 pr_open，这样下一轮能重进 MERGED 分支重试 oid，而不是被判 superseded。
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "pr_open")

        # 下一轮 oid 补齐：task 与 run 一起进 merged，run 绝不能被 superseded。
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base",
              "mergeCommit": {"oid": "merged-sha"}}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime, 240)
        row = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(row["state"], "merged")
        self.assertEqual(json.loads(row["result"])["merged_sha"], "merged-sha")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "merged")
        feedback.assert_called_once()

    def test_stale_supersession_and_requeue_roll_back_together(self):
        run = self.tracked_pr()
        self.store.execute("CREATE TRIGGER reject_replan BEFORE UPDATE OF state ON tasks "
                           "WHEN NEW.id='" + run["task"] + "' "
                           "BEGIN SELECT RAISE(ABORT, 'Injected replan failure'); END")
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "new-base"}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), patch("adaptive_rsi.delivery.checked") as remote:
            tick(self.runtime)
        remote.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "pr_open")
        self.assertNotIn("close_pending", json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"]))

    def behind_fixture(self, conflict=False):
        base = git(self.repo, "rev-parse", "HEAD")
        run = self.tracked_pr()
        self.runtime.configure({"delivery": {"base_branch": "main"}}, self.project)
        for key, sealed in (("delivery:", {"head": "head", "base": base, "branch": "main",
                                          "repository": "example/project"}),
                            ("run-baseline:", {"repository": "example/project", "branch": "main", "sha": base})):
            self.store.put_setting(key + run["id"], sealed)
        workspace = snapshot(self.repo, self.store.root / "runs" / run["id"] / "candidate", base)
        commit = ("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--quiet", "-m")
        names = ("calculator.py", "calculator.py") if conflict else ("candidate.txt", "mainline.txt")
        mine, theirs = (("def add(a, b):\n    return a + b\n", "def add(a, b):\n    return a * b\n")
                        if conflict else ("candidate\n", "advanced\n"))
        for root, name, body, message in ((workspace, names[0], mine, "candidate"),
                                          (self.repo, names[1], theirs, "advance")):
            (root / name).write_text(body)
            git(root, "add", name)
            git(root, *commit, message)
        candidate_head = git(workspace, "rev-parse", "HEAD")
        self.store.put_setting("delivery:" + run["id"], {"head": candidate_head, "base": base, "branch": "main",
                                                       "repository": "example/project"})
        self.store.put_setting("delivery-push:" + run["id"], {"head": candidate_head, "base": base,
                                                            "branch": "fix/rsi-candidate", "repository": "example/project"})
        return run, workspace, git(self.repo, "rev-parse", "HEAD")

    def behind_remote(self, calls=None):
        def remote(root, *args, timeout=60):
            if args[0] == "fetch":
                branch = git(self.repo, "branch", "--show-current")
                return git(root, "fetch", "--no-tags", str(self.repo), "+refs/heads/" + branch + ":refs/remotes/origin/main")
            record = calls if calls is not None else []
            if "push" in args:
                self.assertEqual(args[-1], git(root, "rev-parse", "HEAD") + ":refs/heads/fix/rsi-candidate")
                record.append("push")
                return ""
            record.append("merge")
            return git(root, *args)
        return remote

    def test_update_rechecks_resolved_default_branch(self):
        run, workspace, new_base = self.behind_fixture()
        self.runtime.configure({"delivery": {"base_branch": ""}}, self.project)
        pr = {**self.pr_row("https://github.com/example/project/pull/1", git(workspace, "rev-parse", "HEAD")),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        calls = []
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=self.behind_remote(calls)), \
                patch("adaptive_rsi.delivery.checked", return_value="release"):
            tick(self.runtime, 1000)
        self.assertNotIn("push", calls)

    def test_update_push_retry_recovers_after_extended_failures(self):
        run, workspace, new_base = self.behind_fixture()
        self.runtime.configure({"delivery": {"base_branch": "main"}}, self.project)
        pr = {**self.pr_row("https://github.com/example/project/pull/1", git(workspace, "rev-parse", "HEAD")),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        calls = []
        remote = self.behind_remote(calls)
        def fail(root, *args, timeout=60):
            if "push" in args:
                calls.append("push")
                if calls.count("push") <= 12:
                    raise RuntimeError("unknown push outcome")
                pr["headRefOid"] = git(workspace, "rev-parse", "HEAD")
                return ""
            return remote(root, *args, timeout=timeout)
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=fail), \
                patch("adaptive_rsi.delivery.checked"):
            tick(self.runtime, 1000)
            tick(self.runtime, 1001)
            self.assertEqual(calls.count("push"), 1)
            for i in range(1, 12):
                tick(self.runtime, 1000 + 4000 * i)
            self.assertEqual(calls.count("push"), 12)
            self.assertIsNotNone(self.store.setting("delivery-update:" + run["id"]))
            tick(self.runtime, 1000 + 4000 * 12)
            self.assertEqual(calls.count("push"), 13)
        self.assertIsNone(self.store.setting("delivery-update:" + run["id"]))
        self.assertEqual(self.store.setting("delivery:" + run["id"])["head"], pr["headRefOid"])

    def test_behind_old_ci_failure_does_not_replan(self):
        run, workspace, new_base = self.behind_fixture()
        old = git(workspace, "rev-parse", "HEAD")
        pr = {**self.pr_row("https://github.com/example/project/pull/1", old),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"},
              "statusCheckRollup": [{"name": "verify", "conclusion": "FAILURE"}]}
        remote = self.behind_remote()
        def apply(root, *args, timeout=60):
            result = remote(root, *args, timeout=timeout)
            if "push" in args:
                pr["headRefOid"] = git(workspace, "rev-parse", "HEAD")
            return result
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=apply), \
                patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime, 1000)
        command.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")
        self.assertNotEqual(pr["headRefOid"], old)
        from adaptive_rsi.delivery import pr_feedback_context
        self.assertEqual(pr_feedback_context(self.store, self.project, run["task"])[0]["head"], old)
        self.assertEqual(self.store.setting("delivery-push:" + run["id"])["head"], pr["headRefOid"])
        event = self.store.one("SELECT data FROM events WHERE kind='delivery_update_reconciled' AND run=?", (run["id"],))
        self.assertEqual(json.loads(event["data"])["pr_state"], "OPEN")
        # A failure observed on the updated head is still actionable, even with
        # the same check name and conclusion as the obsolete failure.
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime, 1100)
        self.assertIn("close", command.call_args.args[0])

    def test_behind_human_change_request_still_replans(self):
        run, workspace, new_base = self.behind_fixture()
        pr = {**self.pr_row("https://github.com/example/project/pull/1", git(workspace, "rev-parse", "HEAD")),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "reviews": [{"id": "human-review", "body": "Please fix", "state": "CHANGES_REQUESTED"}],
              "reviewDecision": "CHANGES_REQUESTED"}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked") as command, \
                patch("adaptive_rsi.delivery.github_git") as remote:
            tick(self.runtime, 1000)
        self.assertIn("close", command.call_args.args[0])
        remote.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "superseded")

    def test_closed_after_lost_push_response_reconciles_and_audits(self):
        run, workspace, new_base = self.behind_fixture()
        old = git(workspace, "rev-parse", "HEAD")
        pr = {**self.pr_row("https://github.com/example/project/pull/1", old),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        remote = self.behind_remote()
        def uncertain(root, *args, timeout=60):
            if "push" in args:
                pr["headRefOid"] = git(workspace, "rev-parse", "HEAD")
                raise RuntimeError("response lost")
            return remote(root, *args, timeout=timeout)
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=uncertain):
            tick(self.runtime, 1000)
            pr["state"] = "CLOSED"
            tick(self.runtime, 1100)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_closed")
        self.assertEqual(self.store.setting("delivery:" + run["id"])["head"], pr["headRefOid"])
        self.assertEqual(self.store.setting("delivery-push:" + run["id"])["head"], pr["headRefOid"])
        self.assertIsNone(self.store.setting("delivery-update:" + run["id"]))
        event = self.store.one("SELECT data FROM events WHERE kind='delivery_update_reconciled' AND run=?", (run["id"],))
        data = json.loads(event["data"])
        self.assertEqual(data["old_policy"]["head"], old)
        self.assertEqual(data["new_policy"]["head"], pr["headRefOid"])
        self.assertEqual(data["pr_state"], "CLOSED")
        self.assertTrue(self.store.one("SELECT 1 FROM events WHERE kind='delivery_update_push_error' AND run=?", (run["id"],)))

    def test_update_audit_write_failure_rolls_back_all_records(self):
        from adaptive_rsi.delivery import _reconcile_branch_update
        run, workspace, new_base = self.behind_fixture()
        old = self.store.setting("delivery:" + run["id"])
        new = {**old, "head": "updated-head", "base": new_base}
        intent = {"old_policy": old, "new_policy": new, "head_branch": "fix/rsi-candidate"}
        self.store.put_setting("delivery-update:" + run["id"], intent)
        push = self.store.setting("delivery-push:" + run["id"])
        self.store.execute("CREATE TRIGGER reject_update_audit BEFORE INSERT ON events WHEN NEW.kind='delivery_update_reconciled' BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END")
        pr = {**self.pr_row("https://github.com/example/project/pull/1", new["head"]),
              "baseRefName": "main", "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        with self.assertRaises(Exception):
            _reconcile_branch_update(self.store, run, old, "example/project", pr)
        self.assertEqual(self.store.setting("delivery:" + run["id"]), old)
        self.assertEqual(self.store.setting("delivery-push:" + run["id"]), push)
        self.assertEqual(self.store.setting("delivery-update:" + run["id"]), intent)

    def test_base_advances_again_before_push(self):
        run, workspace, new_base = self.behind_fixture()
        self.runtime.configure({"delivery": {"base_branch": "main"}}, self.project)
        pr = {**self.pr_row("https://github.com/example/project/pull/1", git(workspace, "rev-parse", "HEAD")),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        calls = []
        remote = self.behind_remote(calls)
        def advancing(root, *args, timeout=60):
            result = remote(root, *args, timeout=timeout)
            if "merge" in args and pr["baseRefOid"] == new_base:
                (self.repo / "later.txt").write_text("later\n")
                git(self.repo, "add", "later.txt")
                git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                    "commit", "--quiet", "-m", "advance again")
                pr["baseRefOid"] = git(self.repo, "rev-parse", "HEAD")
            if "push" in args:
                pr["headRefOid"] = git(workspace, "rev-parse", "HEAD")
            return result
        def read_baseline(*args):
            return str(self.repo), git(self.repo, "rev-parse", "HEAD"), "main"
        with patch("adaptive_rsi.delivery.baseline", side_effect=read_baseline), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=advancing), \
                patch("adaptive_rsi.delivery.checked"):
            tick(self.runtime, 1000)
            self.assertEqual(self.store.setting("run-baseline:" + run["id"])["sha"], new_base)
            tick(self.runtime, 1400)
        self.assertEqual(calls.count("push"), 2)
        self.assertEqual(self.store.setting("run-baseline:" + run["id"])["sha"], pr["baseRefOid"])

    def check_real_remote_ref_race(self, race):
        run, workspace, new_base = self.behind_fixture()
        old = git(workspace, "rev-parse", "HEAD")
        base = self.store.setting("delivery:" + run["id"])["base"]
        bare = self.root / ("remote-" + race + ".git")
        git(self.repo, "clone", "--bare", str(self.repo), str(bare))
        ref = "refs/heads/fix/rsi-candidate"
        git(workspace, "push", str(bare), old + ":" + ref)
        pr = {**self.pr_row("https://github.com/example/project/pull/1", old),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        remote = self.behind_remote()
        attempted = []
        expected = {"delete": None, "rewind": base, "replace": new_base}[race]
        def racing(root, *args, timeout=60):
            if "push" not in args:
                return remote(root, *args, timeout=timeout)
            attempted.append(True)
            if expected is None:
                git(bare, "update-ref", "-d", ref, old)
            else:
                git(bare, "update-ref", ref, expected, old)
            forwarded = list(args)
            forwarded[-2] = str(bare)
            return git(root, *forwarded, timeout=timeout)
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=racing), \
                patch("adaptive_rsi.delivery.checked"):
            tick(self.runtime, 1000)
        self.assertTrue(attempted)
        self.assertEqual(git(bare, "for-each-ref", "--format=%(objectname)", ref) or None, expected)
        self.assertEqual(self.store.setting("delivery:" + run["id"])["head"], old)
        self.assertIsNotNone(self.store.setting("delivery-update:" + run["id"]))


    def test_real_remote_ref_deleted_during_push(self):
        self.check_real_remote_ref_race("delete")

    def test_real_remote_ref_rewound_during_push(self):
        self.check_real_remote_ref_race("rewind")

    def test_real_remote_ref_replaced_during_push(self):
        self.check_real_remote_ref_race("replace")

    def test_advanced_base_updates_the_same_pr_instead_of_replanning(self):
        run, workspace, new_base = self.behind_fixture()
        pr = {**self.pr_row("https://github.com/example/project/pull/1", git(workspace, "rev-parse", "HEAD")),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate", "headRepositoryOwner": {"login": "example"},
              "headRepository": {"nameWithOwner": "example/project"}}
        calls = []
        remote = self.behind_remote(calls)
        def apply_push(root, *args, timeout=60):
            result = remote(root, *args, timeout=timeout)
            if "push" in args:
                pr["headRefOid"] = git(workspace, "rev-parse", "HEAD")
            return result
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=apply_push), \
                patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime, 1000)
        self.assertEqual(calls, ["merge", "push"])
        self.assertEqual(git(workspace, "rev-parse", "HEAD^2"), new_base)
        command.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "pr_open")
        result = self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"]
        self.assertEqual(json.loads(result)["delivery_status"], "waiting_ci")
        self.assertEqual(self.store.setting("run-baseline:" + run["id"]),
                         {"repository": "example/project", "branch": "main", "sha": new_base})
        self.assertEqual(self.store.setting("delivery:" + run["id"])["head"], git(workspace, "rev-parse", "HEAD"))

    def test_interruption_after_local_merge_recovers_and_pushes(self):
        run, workspace, new_base = self.behind_fixture()
        old_head = git(workspace, "rev-parse", "HEAD")
        pr = {**self.pr_row("https://github.com/example/project/pull/1", old_head),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        calls = []
        remote = self.behind_remote(calls)
        def interrupt(root, *args, timeout=60):
            result = remote(root, *args, timeout=timeout)
            if "merge" in args:
                raise KeyboardInterrupt("interrupted after local merge")
            if "push" in args:
                pr["headRefOid"] = git(workspace, "rev-parse", "HEAD")
            return result
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=interrupt), \
                patch("adaptive_rsi.delivery.checked") as command:
            with self.assertRaises(KeyboardInterrupt):
                tick(self.runtime, 1000)
            tick(self.runtime, 1100)
        command.assert_not_called()
        self.assertEqual(calls, ["merge", "push"])
        self.assertEqual(self.store.setting("delivery:" + run["id"])["head"], pr["headRefOid"])
        self.assertEqual(self.store.setting("run-baseline:" + run["id"])["sha"], new_base)
        self.assertIsNone(self.store.setting("delivery-update:" + run["id"]))

    def test_interruption_before_local_merge_resumes(self):
        run, workspace, new_base = self.behind_fixture()
        pr = {**self.pr_row("https://github.com/example/project/pull/1", git(workspace, "rev-parse", "HEAD")),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        calls = []
        remote = self.behind_remote(calls)
        interrupted = [False]
        def interrupt_once(root, *args, timeout=60):
            if "merge" in args and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt("before merge")
            result = remote(root, *args, timeout=timeout)
            if "push" in args:
                pr["headRefOid"] = git(workspace, "rev-parse", "HEAD")
            return result
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=interrupt_once):
            with self.assertRaises(KeyboardInterrupt):
                tick(self.runtime, 1000)
            self.assertIsNotNone(self.store.setting("delivery-update:" + run["id"]))
            tick(self.runtime, 1100)
        self.assertEqual(calls, ["merge", "push"])
        self.assertEqual(self.store.setting("run-baseline:" + run["id"])["sha"], new_base)

    def test_interrupted_merge_rejects_altered_commit_tree(self):
        run, workspace, new_base = self.behind_fixture()
        old_head = git(workspace, "rev-parse", "HEAD")
        pr = {**self.pr_row("https://github.com/example/project/pull/1", old_head),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        calls = []
        remote = self.behind_remote(calls)
        def interrupt(root, *args, timeout=60):
            result = remote(root, *args, timeout=timeout)
            if "merge" in args:
                raise KeyboardInterrupt("after merge")
            return result
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                tick(self.runtime, 1000)
            (workspace / "unexpected.txt").write_text("unexpected\n")
            git(workspace, "add", "unexpected.txt")
            git(workspace, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--amend", "--no-edit")
            tick(self.runtime, 1100)
        self.assertEqual(calls, ["merge"])
        self.assertEqual(self.store.setting("delivery:" + run["id"])["head"], old_head)
        self.assertIsNotNone(self.store.setting("delivery-update:" + run["id"]))

    def test_ambiguous_push_is_reconciled_without_closing_pr(self):
        run, workspace, new_base = self.behind_fixture()
        old_head = git(workspace, "rev-parse", "HEAD")
        pr = {**self.pr_row("https://github.com/example/project/pull/1", old_head),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        remote = self.behind_remote()
        def uncertain(root, *args, timeout=60):
            if "push" in args:
                pr["headRefOid"] = git(workspace, "rev-parse", "HEAD")
                raise RuntimeError("response lost after remote accepted push")
            return remote(root, *args, timeout=timeout)
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=uncertain), \
                patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime, 1000)
            self.assertEqual(self.store.setting("delivery:" + run["id"])["head"], old_head)
            self.assertIsNotNone(self.store.setting("delivery-update:" + run["id"]))
            tick(self.runtime, 1100)
        command.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")
        self.assertEqual(self.store.setting("delivery:" + run["id"])["head"], pr["headRefOid"])
        self.assertEqual(self.store.setting("run-baseline:" + run["id"])["sha"], new_base)
        self.assertIsNone(self.store.setting("delivery-update:" + run["id"]))

    def test_missing_workspace_preserves_ambiguous_push_intent(self):
        run, workspace, new_base = self.behind_fixture()
        old_head = git(workspace, "rev-parse", "HEAD")
        pr = {**self.pr_row("https://github.com/example/project/pull/1", old_head),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        remote = self.behind_remote()
        def uncertain(root, *args, timeout=60):
            if "push" in args:
                raise RuntimeError("response lost")
            return remote(root, *args, timeout=timeout)
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=uncertain), \
                patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime, 1000)
            self.assertIsNotNone(self.store.setting("delivery-update:" + run["id"]))
            shutil.rmtree(workspace)
            tick(self.runtime, 1100)
        command.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")
        self.assertIsNotNone(self.store.setting("delivery-update:" + run["id"]))

    def test_merged_pr_reconciles_pending_push_before_recording_merge(self):
        run, workspace, new_base = self.behind_fixture()
        old_head = git(workspace, "rev-parse", "HEAD")
        pr = {**self.pr_row("https://github.com/example/project/pull/1", old_head),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        remote = self.behind_remote()
        def uncertain(root, *args, timeout=60):
            if "push" in args:
                pr["headRefOid"] = git(workspace, "rev-parse", "HEAD")
                raise RuntimeError("response lost")
            return remote(root, *args, timeout=timeout)
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=uncertain), \
                patch("adaptive_rsi.delivery.feedback"):
            tick(self.runtime, 1000)
            pr.update(state="MERGED", mergeCommit={"oid": "merged-sha"})
            tick(self.runtime, 1100)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "merged")
        self.assertEqual(self.store.setting("delivery:" + run["id"])["head"], pr["headRefOid"])
        self.assertIsNone(self.store.setting("delivery-update:" + run["id"]))
        receipt = self.saved_result(run)
        self.assertEqual(receipt["pr_versions"]["initial_candidate_sha"], old_head)
        self.assertEqual(receipt["pr_versions"]["agent_revised_sha"], pr["headRefOid"])
        self.assertIsNone(receipt["pr_versions"]["external_head_sha"])
        self.assertTrue(receipt["merged_verified_candidate"])
        self.assertFalse(receipt["merged_initial_candidate"])
        self.assertFalse(receipt["includes_external_changes"])

    def test_closed_pr_is_recorded_when_update_intent_is_pending(self):
        run, workspace, new_base = self.behind_fixture()
        old_head = git(workspace, "rev-parse", "HEAD")
        pr = {**self.pr_row("https://github.com/example/project/pull/1", old_head),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        remote = self.behind_remote()
        def uncertain(root, *args, timeout=60):
            if "push" in args:
                raise RuntimeError("response lost")
            return remote(root, *args, timeout=timeout)
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=uncertain), \
                patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime, 1000)
            pr["state"] = "CLOSED"
            tick(self.runtime, 1100)
        command.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_closed")

    def test_external_push_during_base_refresh_is_read_only_immediately(self):
        run, workspace, new_base = self.behind_fixture()
        pr = {**self.pr_row("https://github.com/example/project/pull/1", git(workspace, "rev-parse", "HEAD")),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        calls = []
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", side_effect=[pr, dict(pr, headRefOid="external")]), \
                patch("adaptive_rsi.delivery.github_git", side_effect=self.behind_remote(calls)), \
                patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime, 1000)
        self.assertNotIn("push", calls)
        command.assert_not_called()
        self.assertEqual(self.saved_result(run)["delivery_status"], "human_takeover")

    def test_revoked_authorization_during_fetch_prevents_push(self):
        run, workspace, new_base = self.behind_fixture()
        pr = {**self.pr_row("https://github.com/example/project/pull/1", git(workspace, "rev-parse", "HEAD")),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        calls = []
        remote = self.behind_remote(calls)
        def revoke(root, *args, timeout=60):
            result = remote(root, *args, timeout=timeout)
            if args[0] == "fetch":
                self.runtime.configure({"delivery": {"auto_merge": False}}, self.project)
            return result
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=revoke), \
                patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime, 1000)
        self.assertNotIn("push", calls)
        command.assert_not_called()
        self.assertIsNotNone(self.store.setting("delivery-update:" + run["id"]))

    def test_untrusted_pr_head_branch_never_pushes(self):
        run, workspace, new_base = self.behind_fixture()
        pr = {**self.pr_row("https://github.com/example/project/pull/1", git(workspace, "rev-parse", "HEAD")),
              "baseRefOid": new_base, "headRefName": "other-branch",
              "headRepositoryOwner": {"login": "example"}, "headRepository": {"nameWithOwner": "example/project"}}
        with patch("adaptive_rsi.delivery.baseline") as baseline_read, \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git") as remote, \
                patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime, 1000)
        baseline_read.assert_not_called()
        remote.assert_not_called()
        command.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")

    def test_conflicting_base_update_falls_back_to_close_and_replan(self):
        run, workspace, new_base = self.behind_fixture(conflict=True)
        self.runtime.configure({"limits": {"retries": 1}}, self.project)
        pr = {**self.pr_row("https://github.com/example/project/pull/1", git(workspace, "rev-parse", "HEAD")),
              "baseRefOid": new_base, "headRefName": "fix/rsi-candidate", "headRepositoryOwner": {"login": "example"},
              "headRepository": {"nameWithOwner": "example/project"}}
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), new_base, "main")), \
                patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.github_git", side_effect=self.behind_remote()), \
                patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime, 1000)
        self.assertIn("close", command.call_args.args[0])
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "superseded")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "queued")
        self.assertTrue(self.store.one("SELECT 1 FROM events WHERE kind='delivery_rebase_conflict' AND run=?",
                                       (run["id"],)))
        self.assertFalse((workspace / ".git" / "MERGE_HEAD").exists())

    # 跟踪期 stale 的三种成因各自需要不同补救，常量和辅助函数放在用例类里避免
    # 每个断言重复拼 40 位 SHA。
    STALE_HEAD = "1" * 40
    STALE_MOVED_HEAD = "2" * 40
    STALE_BASE = "3" * 40
    STALE_MOVED_BASE = "4" * 40

    def stale_run(self):
        run = self.tracked_pr(head=self.STALE_HEAD)
        # tracked_pr 只写入占位 SHA；这里换成 40 位真值以验证落库截断。
        self.store.put_setting("delivery:" + run["id"],
                               {"head": self.STALE_HEAD, "base": self.STALE_BASE, "branch": "main"})
        self.store.put_setting("run-baseline:" + run["id"],
                               {"repository": "example/project", "branch": "main", "sha": self.STALE_BASE})
        return run

    def stale_tick(self, pr):
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.checked", return_value="") as remote:
            tick(self.runtime, 1000)
        return remote

    def saved_result(self, run):
        return json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])

    def superseded_events(self, run):
        return [row["message"] for row in self.store.query(
            "SELECT message FROM events WHERE run=? AND kind='delivery_superseded' ORDER BY seq", (run["id"],))]

    def test_external_merge_attribution_is_independent_of_poll_order(self):
        run = self.stale_run()
        original = self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"]
        pr = {"state": "OPEN", "headRefOid": self.STALE_MOVED_HEAD, "baseRefOid": self.STALE_BASE,
              "baseRefName": "main", "statusCheckRollup": [{"conclusion": "FAILURE", "name": "test"}],
              "reviewDecision": "CHANGES_REQUESTED"}
        merged = {**pr, "state": "MERGED", "mergeCommit": {"oid": "a" * 40}, "mergedAt": "2026-12-07T10:00:00Z"}
        receipts = []
        with patch("adaptive_rsi.delivery.checked") as remote, patch("adaptive_rsi.delivery.feedback") as feedback, \
                patch("adaptive_rsi.release.advance") as release:
            for index, snapshots in enumerate(([pr, merged], [merged])):
                self.store.execute("UPDATE runs SET result=?,state='pr_open' WHERE id=?", (original, run['id']))
                self.store.execute("UPDATE tasks SET state='pr_open' WHERE id=?", (run['task'],))
                self.store.put_setting("merge-intent:" + run["id"], {"head": self.STALE_HEAD})
                for offset, snapshot in enumerate(snapshots):
                    with patch("adaptive_rsi.delivery.pr_view", return_value=snapshot):
                        tick(self.runtime, 1796638000 + 600 * index + 65 * offset)
                    saved = self.saved_result(run)
                    if snapshot["state"] == "OPEN":
                        self.assertEqual(saved["delivery_status"], "human_takeover")
                        self.assertFalse(saved["remote_merged"])
                        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run['task'],))['state'], 'pr_open')
                self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run['id'],))['state'], 'unverified_merge')
                self.assertTrue(saved["remote_merged"])
                self.assertFalse(saved["merged_verified_candidate"])
                self.assertTrue(saved["includes_external_changes"])
                self.assertFalse(saved["merged_by_local"])
                self.assertEqual(saved["merged_sha"], "a" * 40)
                self.assertEqual(saved["pr_versions"], {
                    "base_sha": self.STALE_BASE, "initial_candidate_sha": self.STALE_HEAD, "agent_revised_sha": None,
                    "external_head_sha": self.STALE_MOVED_HEAD, "external_heads": [self.STALE_MOVED_HEAD],
                    "merge_sha": "a" * 40, "post_merge_outcome": None})
                self.assertIsNone(self.store.setting("merge-intent:" + run["id"]))
                receipts.append({k: v for k, v in saved.items() if k != "merged_at"})
        self.assertEqual(receipts[0], receipts[1])
        remote.assert_not_called()
        feedback.assert_not_called()
        release.assert_not_called()

    def test_takeover_preserves_multiple_heads_and_stays_read_only_until_closed(self):
        run = self.tracked_pr()
        pr = {**self.pr_row("https://github.com/example/project/pull/1", "external1"), "reviewDecision": "APPROVED"}
        with patch("adaptive_rsi.delivery.checked") as remote, patch("adaptive_rsi.delivery.baseline") as fetch:
            for i, head in enumerate(("external1", "external2", "external2", "head")):
                with patch("adaptive_rsi.delivery.pr_view", return_value=dict(pr, headRefOid=head)):
                    tick(self.runtime, 1000 + 100 * i)
                self.assertEqual(self.saved_result(run)["delivery_status"], "human_takeover")
            with patch("adaptive_rsi.delivery.pr_view", return_value=dict(pr, state="CLOSED", headRefOid="external2")):
                tick(self.runtime, 1500)
        remote.assert_not_called()
        fetch.assert_not_called()
        self.assertEqual(self.saved_result(run)["pr_versions"]["external_heads"], ["external1", "external2"])
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run['task'],))['state'], 'pr_closed')

    def test_takeover_during_close_recheck_freezes_replan_and_retries_missing_merge_sha(self):
        run = self.tracked_pr()
        self.runtime.configure({"limits": {"retries": 3}}, self.project)
        first = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "release"}
        changed = dict(first, headRefOid="external", baseRefName="main")
        with patch("adaptive_rsi.delivery.checked") as remote, patch("adaptive_rsi.delivery.pr_view",
                side_effect=[first, changed, dict(changed, state="MERGED"),
                             dict(changed, state="MERGED", mergeCommit={"oid": "a" * 40})]):
            tick(self.runtime, 1000)
            self.assertEqual(self.saved_result(run)["delivery_status"], "human_takeover")
            self.assertFalse(self.saved_result(run)["close_pending"])
            self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run['task'],))['state'], 'blocked')
            tick(self.runtime, 1100)
            self.assertEqual(self.saved_result(run)["delivery_status"], "merge_sha_pending")
            tick(self.runtime, 1200)
            self.assertEqual(self.saved_result(run)["delivery_status"], "unverified_merge")
            self.assertEqual(self.saved_result(run)["merged_sha"], "a" * 40)
        remote.assert_not_called()

    def test_stale_head_mismatch_records_cause_and_truncated_identities(self):
        run = self.stale_run()
        pr = {"state": "OPEN", "headRefOid": self.STALE_MOVED_HEAD, "baseRefOid": self.STALE_BASE,
              "baseRefName": "main", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        self.stale_tick(pr)
        result = self.saved_result(run)
        self.assertEqual(result["delivery_status"], "human_takeover")
        self.assertEqual(result["delivery_stale"], {
            "cause": "head",
            "expected_head": self.STALE_HEAD[:12], "observed_head": self.STALE_MOVED_HEAD[:12],
            "expected_base": self.STALE_BASE[:12], "observed_base": self.STALE_BASE[:12],
            "expected_branch": "main", "observed_branch": "main"})
        # 纯 stale 且无失败检查：旧明细仍要清掉，避免面板显示上一 tick 的结果。
        self.assertNotIn("delivery_checks", result)
        self.assertEqual(self.superseded_events(run), [])
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_open")

    @unittest.skip("基线前进现在由 #415 更新同一 PR 分支后重跑检查，不再进入 stale/feedback_replan；"
                   "保留该来源的特性见交付 stale 的其他成因测试")
    def test_stale_base_advance_records_cause_and_truncated_identities(self):
        run = self.stale_run()
        pr = {"state": "OPEN", "headRefOid": self.STALE_HEAD, "baseRefOid": self.STALE_MOVED_BASE,
              "baseRefName": "main", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        self.stale_tick(pr)
        result = self.saved_result(run)
        self.assertEqual(result["delivery_status"], "stale")
        self.assertEqual(result["delivery_stale"]["cause"], "base")
        self.assertEqual(result["delivery_stale"]["expected_base"], self.STALE_BASE[:12])
        self.assertEqual(result["delivery_stale"]["observed_base"], self.STALE_MOVED_BASE[:12])
        self.assertEqual(result["delivery_stale"]["expected_head"], self.STALE_HEAD[:12])
        self.assertEqual(result["delivery_stale"]["observed_head"], self.STALE_HEAD[:12])
        events = self.superseded_events(run)
        self.assertEqual(len(events), 1)
        self.assertIn("cause=base", events[0])

    def test_stale_retarget_records_branch_instead_of_base_sha(self):
        run = self.stale_run()
        # 同一个 base SHA 指到另一个分支：base 比对不出差异，只有分支名能说明问题。
        pr = {"state": "OPEN", "headRefOid": self.STALE_HEAD, "baseRefOid": self.STALE_BASE,
              "baseRefName": "release", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        self.stale_tick(pr)
        result = self.saved_result(run)
        self.assertEqual(result["delivery_status"], "stale")
        self.assertEqual(result["delivery_stale"]["cause"], "retarget")
        self.assertEqual(result["delivery_stale"]["expected_branch"], "main")
        self.assertEqual(result["delivery_stale"]["observed_branch"], "release")
        self.assertEqual(result["delivery_stale"]["expected_base"], self.STALE_BASE[:12])
        self.assertEqual(result["delivery_stale"]["observed_base"], self.STALE_BASE[:12])
        events = self.superseded_events(run)
        self.assertEqual(len(events), 1)
        self.assertIn("cause=retarget", events[0])

    @unittest.skip("基线前进现在由 #415 更新同一 PR 分支后重跑检查，不再进入 stale/feedback_replan；"
                   "保留该来源的特性见交付 stale 的其他成因测试")
    def test_stale_base_advance_keeps_failing_check_detail_on_feedback_replan(self):
        run = self.stale_run()
        pr = {"state": "OPEN", "headRefOid": self.STALE_HEAD, "baseRefOid": self.STALE_MOVED_BASE,
              "baseRefName": "main",
              "statusCheckRollup": [{"name": "verify", "conclusion": "FAILURE", "detailsUrl": "http://x"}]}
        self.stale_tick(pr)
        result = self.saved_result(run)
        # 触发信号与「基线未变 + 同一失败检查」一致：重排状态不变，但明细不能再丢。
        self.assertEqual(result["delivery_status"], "feedback_replan")
        self.assertEqual(result["delivery_checks"], [{"name": "verify", "state": "FAILURE", "url": "http://x"}])
        self.assertEqual(result["delivery_stale"]["cause"], "base")
        events = self.superseded_events(run)
        self.assertEqual(len(events), 1)
        self.assertIn("cause=base", events[0])
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "blocked")

    def test_feedback_replan_without_baseline_change_stays_unchanged(self):
        run = self.stale_run()
        pr = {"state": "OPEN", "headRefOid": self.STALE_HEAD, "baseRefOid": self.STALE_BASE,
              "baseRefName": "main",
              "statusCheckRollup": [{"name": "verify", "conclusion": "FAILURE", "detailsUrl": "http://x"}]}
        self.stale_tick(pr)
        result = self.saved_result(run)
        self.assertEqual(result["delivery_status"], "feedback_replan")
        self.assertEqual(result["delivery_checks"], [{"name": "verify", "state": "FAILURE", "url": "http://x"}])
        self.assertNotIn("delivery_stale", result)
        self.assertEqual(self.superseded_events(run), [])

    def test_stale_payload_is_bounded_for_a_large_failing_matrix(self):
        run = self.stale_run()
        pr = {"state": "OPEN", "headRefOid": self.STALE_MOVED_HEAD, "baseRefOid": self.STALE_BASE,
              "baseRefName": "main",
              "statusCheckRollup": [{"name": "job-%d" % number, "conclusion": "FAILURE",
                                     "detailsUrl": "http://x/%d" % number} for number in range(50)]}
        self.stale_tick(pr)
        result = self.saved_result(run)
        self.assertEqual(len(result["delivery_checks"]), CHECK_DETAIL_LIMIT)
        payload = encode(result["delivery_stale"])
        self.assertLess(len(payload), 1024)
        self.assertNotIn(self.STALE_MOVED_HEAD, payload)
        self.assertEqual(result["delivery_stale"]["observed_head"], self.STALE_MOVED_HEAD[:12])

    def test_legacy_tracking_cannot_overwrite_new_attempt_even_when_it_has_a_pr(self):
        old = self.tracked_pr()
        self.store.execute("UPDATE tasks SET state='queued' WHERE id=?", (old["task"],))
        fresh = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(fresh["id"], "pr_open", {"pr": "https://github.com/example/project/pull/2"}, True)
        old_pr = {"state": "CLOSED", "headRefOid": "head", "baseRefOid": "base"}

        def remote(argv, **kwargs):
            # 跟踪只走逐条精确读（pr_view 已打桩）；关闭/轮转等写入必须为零。
            raise AssertionError("unexpected remote read: " + " ".join(argv))
        with patch("adaptive_rsi.delivery.pr_view", return_value=old_pr), \
                patch("adaptive_rsi.delivery.checked", side_effect=remote) as command:
            tick(self.runtime)
        command.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (old["task"],))["state"], "pr_open")
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (old["id"],))["state"], "superseded")
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (fresh["id"],))["state"], "pr_open")

    def test_tracking_terminal_write_rechecks_task_ownership(self):
        run = self.tracked_pr()
        def requeue_during_gate(*args):
            self.store.execute("UPDATE tasks SET state='queued' WHERE id=?", (run["task"],))
            self.runtime.revise_task(run["task"], "New verification requirements")
            return "ready"
        with patch("adaptive_rsi.delivery.pr_view", return_value={"state": "CLOSED"}), \
                patch("adaptive_rsi.delivery.merge_gate", side_effect=requeue_during_gate):
            tick(self.runtime)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "queued")
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "pr_closed")

    def test_closed_current_pr_still_updates_its_own_task(self):
        run = self.tracked_pr()
        with patch("adaptive_rsi.delivery.pr_view", return_value={"state": "CLOSED", "headRefOid": "head", "baseRefOid": "base"}), \
                patch("adaptive_rsi.delivery.checked") as remote:
            tick(self.runtime)
        remote.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))["state"], "pr_closed")

    def test_merged_retargeted_pr_is_unverified_and_does_not_confirm_feedback(self):
        run = self.tracked_pr()
        pr = {"state": "MERGED", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "other",
              "mergeCommit": {"oid": "external"}, "mergedAt": "2026-12-07T10:00:00Z"}
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), patch("adaptive_rsi.delivery.feedback") as feedback:
            tick(self.runtime)
        feedback.assert_not_called()
        saved = self.store.one("SELECT state,result FROM runs WHERE id=?", (run["id"],))
        self.assertEqual(saved["state"], "unverified_merge")
        self.assertNotIn("github_merged_at", json.loads(saved["result"]))

    def test_pause_during_remote_base_check_prevents_merge(self):
        self.tracked_pr()
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "main",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        def pause_during_fetch(*args):
            self.runtime.pause(self.project, True)
            return str(self.repo), "base", "main"
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), patch("adaptive_rsi.delivery.baseline", side_effect=pause_during_fetch), patch("adaptive_rsi.delivery.checked") as command:
            tick(self.runtime)
        command.assert_not_called()

    def test_merge_rechecks_target_and_sealed_authorization_after_baseline_fetch(self):
        run = self.tracked_pr()
        self.runtime.configure({"delivery": {"base_branch": "main"}}, self.project)
        original_config = self.runtime.config(self.project)
        original_policy = self.store.setting("delivery:" + run["id"])
        original_identity = self.store.setting("run-baseline:" + run["id"])
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "main",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        for change in ["repository", "branch", "origin", "policy", "identity", "run", "permission", "unrelated", "unchanged"]:
            with self.subTest(change=change):
                self.runtime.configure({"github": original_config["github"], "delivery": original_config["delivery"]}, self.project)
                self.store.put_setting("delivery:" + run["id"], original_policy)
                self.store.put_setting("run-baseline:" + run["id"], original_identity)
                self.store.execute("UPDATE runs SET state='pr_open' WHERE id=?", (run["id"],))
                git(self.repo, "remote", "set-url", "origin", "https://github.com/example/project.git")
                self.store.put_setting("delivery-tick", 0)
                # 每个子用例是独立的授权场景：上一轮的合并意图（含退避）不得带入。
                self.store.execute("DELETE FROM settings WHERE key=?", ("merge-intent:" + run["id"],))

                def change_during_fetch(*args):
                    if change == "repository":
                        self.runtime.configure({"github": {"repository": "example/replacement"}}, self.project)
                    elif change == "branch":
                        self.runtime.configure({"delivery": {"base_branch": "release"}}, self.project)
                    elif change == "origin":
                        git(self.repo, "remote", "set-url", "origin", "https://github.com/example/replacement.git")
                    elif change == "policy":
                        self.store.put_setting("delivery:" + run["id"], {**original_policy, "head": "replacement"})
                    elif change == "identity":
                        self.store.put_setting("run-baseline:" + run["id"], {**original_identity, "branch": "release"})
                    elif change == "run":
                        self.store.execute("UPDATE runs SET state='superseded' WHERE id=?", (run["id"],))
                    elif change == "permission":
                        self.runtime.configure({"delivery": {"auto_merge": False}}, self.project)
                    elif change == "unrelated":
                        self.runtime.configure({"schedule": {"weight": 2}}, self.project)
                    return str(self.repo), "base", "main"

                with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                        patch("adaptive_rsi.delivery.baseline", side_effect=change_during_fetch) as fetch, \
                        patch("adaptive_rsi.delivery.checked", return_value="") as command:
                    tick(self.runtime)
                fetch.assert_called_once()
                if change in {"unchanged", "unrelated"}:
                    command.assert_called_once_with(["gh", "pr", "merge", "https://github.com/example/project/pull/1",
                                                     "--repo", "example/project", "--squash", "--match-head-commit", "head"])
                else:
                    command.assert_not_called()

    def test_publishing_cannot_change_original_target_even_with_identical_commit(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        self.runtime.configure({"github": {"repository": "example/project"}, "delivery": {"mode": "pr", "auto_merge": True, "base_branch": "main"}}, self.project)
        self.runtime.pause(self.project, False)
        task = self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.execute("UPDATE runs SET base='base' WHERE id=?", (run["id"],))
        self.store.put_setting("run-baseline:" + run["id"], {"repository": "example/project", "branch": "main", "sha": "base"})
        self.store.transition(run["id"], "awaiting_approval", {"evaluation": {"decision": "pass"}, "review": {"decision": "pass"}}, True)
        self.runtime.deliver(run["id"], automatic=True)
        self.runtime.configure({"delivery": {"base_branch": "release"}}, self.project)
        publishing = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertIsNotNone(publishing)
        original = self.store.one("SELECT * FROM runs WHERE id=?", (run["id"],))
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), "base", "release")), patch("adaptive_rsi.delivery.checked") as command:
            with self.assertRaisesRegex(RuntimeError, "baseline changed"):
                self.runtime.publish(self.runtime.project(self.project), self.store.one("SELECT * FROM tasks WHERE id=?", (task,)),
                                     original, self.repo, self.runtime.config(self.project))
        command.assert_not_called()

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_stale_candidate_before_pr_is_invalidated_and_can_be_replanned(self):
        self.runtime.configure({"delivery": {"mode": "pr"}}, self.project)
        self.runtime.pause(self.project, False)
        task = self.runtime.goal(self.project, "Fix addition")
        original = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(original)
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        self.runtime.configure({"github": {"repository": "example/project"}}, self.project)
        publishing = self.store.claim(self.project, self.runtime.config(self.project))
        base = git(self.repo, "rev-parse", "HEAD")
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), base, "main")):
            self.runtime.process(publishing)
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (original["id"],))["state"], "superseded")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "blocked")
        self.runtime.retry(task)
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (task,))["state"], "queued")

    def test_historical_service_differences_do_not_starve_rejoining_projects(self):
        other = self.runtime.add_project(fixture(self.root / "other"))
        counts = {self.project: 0, other: 0}
        for project in counts:
            self.runtime.pause(project, False)
            for index in range(20):
                self.runtime.goal(project, "task " + str(index))
        self.store.put_setting("fair-service", {self.project: 10000, other: 0})
        class Pool:
            def submit(_, fn, run):
                counts[run["project"]] += 1
                self.store.transition(run["id"], "completed", {}, True)
                future = concurrent.futures.Future()
                future.set_result(None)
                return future
        with patch.object(self.runtime, "pool", Pool()):
            for _ in range(20):
                self.runtime.futures.clear()
                self.runtime.dispatch([(self.runtime.project(p), self.runtime.config(p)) for p in counts])
        self.assertGreaterEqual(min(counts.values()), 9)

    def test_dispatch_reads_concurrency_limit_once_per_pass(self):
        self.runtime.pause(self.project, False)
        for index in range(6):
            self.runtime.goal(self.project, "task " + str(index))

        class Pool:
            def submit(_, fn, run):
                self.store.transition(run["id"], "completed", {}, True)
                future = concurrent.futures.Future()
                future.set_result(None)
                return future

        eligible = [(self.runtime.project(self.project), self.runtime.config(self.project))]
        original = self.runtime.config
        calls = []

        def counting(project=None):
            calls.append(project)
            return original(project)

        with patch.object(self.runtime, "pool", Pool()), patch.object(self.runtime, "config", side_effect=counting):
            self.runtime.futures.clear()
            self.runtime.dispatch(eligible)
        # 锁内刷新一次项目配置和全局并发，while 领取多项任务时不再重读。
        self.assertEqual(calls, [self.project, None])

    def test_long_regression_output_survives_investigation_failure_and_retries_once(self):
        from adaptive_rsi.delivery import feedback
        run = self.tracked_pr()
        directory = self.store.root / "runs" / run["id"]
        directory.mkdir(parents=True)
        run["path"] = str(directory)
        head = git(self.repo, "rev-parse", "HEAD")
        outcome = {"merged_sha": head, "merged_at": time.time()}
        report = {"decision": "fail", "checks": {"candidate": [{"name": "long failure", "passed": False, "stderr": "x" * 40000}]}}
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), patch.object(self.runtime.evaluator, "evaluate", return_value=report) as evaluate:
            with patch.object(self.store, "add_task", side_effect=RuntimeError("temporary database failure")):
                with self.assertRaisesRegex(RuntimeError, "database failure"):
                    feedback(self.runtime, self.runtime.project(self.project), run, outcome, self.runtime.config(self.project), time.time())
            raw = self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"]
            saved = json.loads(raw)
            self.assertTrue(saved["feedback"]["investigation_pending"])
            bounded = saved["feedback"]["evaluation"]["checks"]
            self.assertEqual(len(bounded), 1)
            self.assertEqual(bounded[0]["name"], "long failure")
            self.assertEqual(len(bounded[0]["output"]), 1200)
            self.assertLess(len(raw.encode("utf-8")), 64 * 1024)
            feedback(self.runtime, self.runtime.project(self.project), run, saved, self.runtime.config(self.project), time.time())
            self.assertEqual(evaluate.call_count, 1)
        tasks = self.store.query("SELECT body FROM tasks WHERE fingerprint LIKE 'postmerge:%'")
        self.assertEqual(len(tasks), 1)
        self.assertLess(len(tasks[0]["body"]), 30000)

    def test_postmerge_monitoring_stays_on_original_target_after_settings_change(self):
        from adaptive_rsi.delivery import feedback
        run = self.tracked_pr()
        directory = self.store.root / "runs" / run["id"]
        directory.mkdir(parents=True)
        run["path"] = str(directory)
        head = git(self.repo, "rev-parse", "HEAD")
        self.runtime.configure({"delivery": {"base_branch": "release"},
                                "sandbox": {"image": "python:3.11-custom"}}, self.project)
        def pinned_baseline(runtime, project, config):
            self.assertEqual(config["github"]["repository"], "example/project")
            self.assertEqual(config["delivery"]["base_branch"], "main")
            return str(self.repo), head, "main"
        outcome = {"merged_sha": head, "merged_at": time.time()}
        with patch("adaptive_rsi.delivery.baseline", side_effect=pinned_baseline), patch.object(
                self.runtime.evaluator, "evaluate", return_value={"decision": "pass", "checks": {}}) as evaluate:
            feedback(self.runtime, self.runtime.project(self.project), run, outcome, self.runtime.config(self.project), time.time())
        self.assertEqual(outcome["feedback"]["head"], head)
        self.assertEqual(outcome["feedback"]["state"], "verified")
        saved_config = json.loads(run["config"])
        self.assertEqual(evaluate.call_args[0][4]["sandbox"], saved_config["sandbox"])
        self.assertEqual(evaluate.call_args[0][4]["environment"], saved_config["environment"])

    def test_postmerge_feedback_passes_baseline_cache_identity_to_evaluator(self):
        # R4-009：合并后验证对相同主线 SHA 反复执行同一份固定检查，基线阶段结果
        # 应绑定 (project, merged_sha) 交给评估器缓存；非 Docker 主机会自行放弃复用，
        # 但参数必须传到位，Docker 主机才能让后续轮询命中既有基线证据。
        from adaptive_rsi.delivery import feedback
        run = self.tracked_pr()
        directory = self.store.root / "runs" / run["id"]
        directory.mkdir(parents=True)
        run["path"] = str(directory)
        head = git(self.repo, "rev-parse", "HEAD")
        outcome = {"merged_sha": head, "merged_at": time.time()}
        report = {"decision": "pass", "checks": {}}
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), \
                patch.object(self.runtime.evaluator, "evaluate", return_value=report) as evaluate:
            feedback(self.runtime, self.runtime.project(self.project), run, outcome,
                     self.runtime.config(self.project), time.time())
        self.assertTrue(evaluate.called)
        kwargs = evaluate.call_args.kwargs
        self.assertEqual(kwargs["cache_scope"], self.project)
        self.assertEqual(kwargs["cache_base"], head)
        self.assertEqual(outcome["feedback"]["state"], "verified")

    def test_postmerge_verification_exception_backs_off_and_converges(self):
        # 合并后验证抛异常时不能每 60 秒重做一次快照与全量检查：首次失败 5 分钟后
        # 才重试，逐次翻倍到 1 小时封顶，到达上限只写一条终态事件并停止占用验证资源。
        from adaptive_rsi.delivery import FEEDBACK_ATTEMPT_LIMIT, _feedback_retry_delay, monitoring_due, tick
        self.runtime.configure({"github": {"repository": "example/project"}, "delivery": {"feedback_minutes": 5}}, self.project)
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        head = git(self.repo, "rev-parse", "HEAD")
        now = time.time()
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, "Monitor failing post-merge verification")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        directory = self.store.root / "runs" / run["id"]
        directory.mkdir(parents=True)
        self.store.execute("UPDATE runs SET path=? WHERE id=?", (str(directory), run["id"]))
        self.store.transition(run["id"], "merged", {"merged_sha": head, "merged_at": now}, True)
        self.store.put_setting("delivery:" + run["id"], {"head": "head", "base": "base", "branch": "main"})
        self.store.put_setting("run-baseline:" + run["id"],
                               {"repository": "example/project", "branch": "main", "sha": "base"})
        stored = lambda: json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), \
                patch("adaptive_rsi.release.advance", return_value={}), \
                patch.object(self.runtime.evaluator, "evaluate",
                             side_effect=RuntimeError("sandbox unavailable: docker daemon not running")) as evaluate:
            tick(self.runtime, now)
            self.assertEqual(evaluate.call_count, 1)
            self.assertEqual(stored()["feedback_attempt_at"], now)
            self.assertEqual(stored()["feedback_attempts"], 1)
            # 退避未到期：下一个调度周期只记一次 delivery_error，不再重做验证。
            tick(self.runtime, now + 61)
            self.assertEqual(evaluate.call_count, 1)
            self.assertFalse(monitoring_due(stored(), self.runtime.config(self.project), now + 61))
            # 5 分钟退避到期后重试一次；此后每次失败按翻倍间隔等待。
            tick(self.runtime, now + 301)
            self.assertEqual(evaluate.call_count, 2)
            moment = now + 301
            for attempt in range(2, FEEDBACK_ATTEMPT_LIMIT):
                moment += _feedback_retry_delay(attempt)
                tick(self.runtime, moment)
            self.assertEqual(evaluate.call_count, FEEDBACK_ATTEMPT_LIMIT)
            # 达到上限：不再进入快照与固定检查，只收敛终态。
            tick(self.runtime, moment + 3600)
            self.assertEqual(evaluate.call_count, FEEDBACK_ATTEMPT_LIMIT)
        saved = stored()
        self.assertEqual(saved["feedback"]["state"], "insufficient_evidence")
        from adaptive_rsi.observation import delivery_window
        observation = delivery_window(saved, self.runtime.config(self.project), moment + 3600)
        self.assertEqual((observation['state'], observation['samples']), ('pending_evidence', 0))
        self.assertTrue(saved["feedback"]["reason"].startswith("Post-merge verification failed 24"))
        self.assertTrue(saved["monitoring_completed"])
        self.assertEqual(len(self.store.query(
            "SELECT 1 FROM events WHERE kind='postmerge_verification_abandoned'")), 1)
        self.assertFalse(monitoring_due(saved, self.runtime.config(self.project), moment + 7200))

    def test_postmerge_verification_success_clears_failure_backoff(self):
        # 一次失败后成功必须清空退避计数，否则偶发故障会累积到上限把正常监控
        # 收敛成 insufficient_evidence。
        from adaptive_rsi.delivery import feedback
        run = self.tracked_pr()
        directory = self.store.root / "runs" / run["id"]
        directory.mkdir(parents=True)
        run["path"] = str(directory)
        head = git(self.repo, "rev-parse", "HEAD")
        now = time.time()
        outcome = {"merged_sha": head, "merged_at": now, "feedback_attempts": 3, "feedback_attempt_at": now - 3600}
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), \
                patch.object(self.runtime.evaluator, "evaluate",
                             return_value={"decision": "pass", "checks": {}}):
            feedback(self.runtime, self.runtime.project(self.project), run, outcome,
                     self.runtime.config(self.project), now)
        self.assertEqual(outcome["feedback"]["state"], "verified")
        self.assertNotIn("feedback_attempts", outcome)
        self.assertNotIn("feedback_attempt_at", outcome)

    def test_mainline_test_edit_survives_delivery_git_failure_and_reports_real_regression(self):
        from adaptive_rsi.delivery import feedback
        run = self.tracked_pr()
        directory = self.store.root / "runs" / run["id"]
        directory.mkdir(parents=True)
        run["path"] = str(directory)
        merged = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "tests/test_calculator.py").write_text(
            "import unittest\nfrom calculator import add\nclass Regression(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(2, 3), 4)\n")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "later mainline test edit")
        head = git(self.repo, "rev-parse", "HEAD")
        outcome = {"merged_sha": merged, "merged_at": time.time()}
        check = {"name": CHECKS[0]["name"], "cwd": ".", "argv": CHECKS[0]["argv"]}
        def execute(_sandbox, check, workspace, *args, **kwargs):
            broken = "add(2, 3), 4" in (Path(workspace) / "tests/test_calculator.py").read_text()
            return {"name": check["name"], "argv": check["argv"], "exit_code": 1 if broken else 0,
                    "stdout": "" if broken else "Ran 1 test\n",
                    "stderr": "AssertionError" if broken else "", "error": None}
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), patch(
                "adaptive_rsi.delivery.committed_changes", side_effect=RuntimeError("corrupt git history")), patch(
                "adaptive_rsi.evaluator.detect", return_value={"checks": [check]}), patch(
                "adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=execute), patch.object(
                self.runtime.evaluator, "_execution_environment",
                side_effect=lambda config: (config, EXECUTION_IDENTITY)):
            feedback(self.runtime, self.runtime.project(self.project), run, outcome,
                     self.runtime.config(self.project), time.time())
        result = outcome["feedback"]
        self.assertEqual(result["state"], "regressed")
        evaluation = result["evaluation"]
        self.assertEqual(evaluation["decision"], "fail")
        # 行内只留有界摘要；完整报告（含全部检查输出）仍在 evaluator 写好的工件里。
        report = json.loads((directory / evaluation["report"]).read_text(encoding="utf-8"))
        self.assertTrue(report["checks"]["candidate"][0]["passed"])
        self.assertFalse(report["checks"]["candidate_full"][0]["passed"])

    def test_postmerge_result_row_stays_bounded_and_unchanged_tick_writes_nothing(self):
        # 完整报告已由 evaluator 写进 feedback/<id>/evaluation/report.json；
        # runs.result 只保留 decision 与至多 5 条有界摘录，无新证据的 tick 不重写整行。
        run = self.tracked_pr()
        self.runtime.configure({"delivery": {"feedback_minutes": 5}, "github": {"repository": "example/project"}},
                               self.project)
        directory = self.store.root / "runs" / run["id"]
        directory.mkdir(parents=True)
        (directory / "dependencies").mkdir()
        merged = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "calculator.py").write_text("def add(a,b):\n    return a+b\n")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "later mainline")
        head = git(self.repo, "rev-parse", "HEAD")
        self.store.execute("UPDATE runs SET path=? WHERE id=?", (str(directory), run["id"]))
        self.store.put_setting("delivery:" + run["id"], {"head": "candidate", "base": merged, "branch": "main"})
        self.store.put_setting("run-baseline:" + run["id"],
                               {"repository": "example/project", "branch": "main", "sha": merged})
        payload = "x" * (1024 * 1024)
        report = {"decision": "fail",
                  "checks": {"candidate": [{"name": "large failure", "passed": False, "stderr": payload}]}}

        def evaluate(_baseline, _candidate, _checks, directory, *args, **kwargs):
            # 模拟 evaluator 的持久化契约：report.json 只内联有界尾部，完整流写进 outputs/。
            write_evaluation_report(directory, report)
            return report

        pr = {"state": "MERGED", "headRefOid": "candidate", "baseRefOid": merged, "mergeCommit": {"oid": merged}}
        now = time.time()
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), patch(
                "adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), patch.object(
                self.runtime.evaluator, "evaluate", side_effect=evaluate) as evaluator:
            tick(self.runtime, now)
        self.assertTrue(evaluator.called)
        saved = self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))
        self.assertLess(len(saved["result"].encode("utf-8")), 64 * 1024)
        result = json.loads(saved["result"])
        self.assertEqual(result["feedback"]["state"], "regressed")
        evaluation = result["feedback"]["evaluation"]
        self.assertEqual(evaluation["decision"], "fail")
        self.assertEqual(len(evaluation["checks"]), 1)
        self.assertEqual(len(evaluation["checks"][0]["output"]), 1200)
        report_path = directory / evaluation["report"]
        artifact = json.loads(report_path.read_text(encoding="utf-8"))
        row = artifact["checks"]["candidate"][0]
        self.assertTrue(row["stderr_truncated"])
        self.assertEqual(row["stderr_bytes"], len(payload))
        self.assertEqual(len((report_path.parent / row["stderr_path"]).read_text(encoding="utf-8")), len(payload))
        task = self.store.one("SELECT body FROM tasks WHERE fingerprint LIKE 'postmerge:%'")
        self.assertLess(len(task["body"]), 12000)
        self.assertIn(payload[-1200:], task["body"])
        writes = []
        original = self.store.execute

        def counted(sql, args=()):
            if "runs" in sql.lower() and sql.lstrip().lower().startswith(("update", "insert", "delete")):
                writes.append(sql)
            return original(sql, args)

        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), patch(
                "adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), patch.object(
                self.store, "execute", side_effect=counted):
            tick(self.runtime, now + 301)
        self.assertEqual(writes, [])
        # 到期但没有新证据时只推进 settings 心跳，不重写 runs.result。
        self.assertGreater(self.store.setting("feedback-polled:" + run["id"], 0), now)

    def test_bounded_failures_keeps_at_most_five_bounded_excerpts(self):
        from adaptive_rsi.delivery import bounded_failures
        checks = {"candidate": [{"name": "check-" + str(index), "passed": False, "stderr": "e" * 5000}
                                for index in range(7)]}
        rows = bounded_failures({"checks": checks})
        self.assertEqual([row["name"] for row in rows], ["check-0", "check-1", "check-2", "check-3", "check-4"])
        self.assertTrue(all(len(row["output"]) == 1200 for row in rows))

    def test_pr_body_reports_check_counts_and_short_hashes(self):
        outcome = {
            "summary": "限制登录重试次数",
            "files": ["adaptive_rsi/auth.py"],
            "evaluation": {"decision": "pass",
                           "checks": {"baseline": [{"name": "suite", "passed": True}] * 3,
                                      "candidate": [{"name": "suite-a", "passed": True},
                                                    {"name": "suite-b", "passed": True}],
                                      "candidate_full": [{"name": "full", "passed": True}] * 4},
                           "acceptance_hash": "0123456789abcdef" * 4,
                           "improvement": {"decision": "pass"}},
            "patch_hash": "abcdef0123456789" * 4,
            "review": {"decision": "pass"}}
        body = pr_body({"title": "限制登录重试"}, {"id": "r-123", "base": "a" * 40}, outcome)
        self.assertIn("baseline 3/3", body)
        self.assertIn("candidate 2/2", body)
        self.assertIn("candidate_full 4/4", body)
        self.assertIn("`0123456789ab`", body)
        self.assertIn("`abcdef012345`", body)
        self.assertIn("本地", body)
        self.assertIn("保留 30 天", body)

    def test_pr_body_bounds_failure_names_and_escapes_public_text(self):
        checks = {"candidate": [{"name": "ok", "passed": True}],
                  "candidate_full": [{"name": "test<%d>@corp" % index, "passed": False, "stderr": "x"}
                                     for index in range(7)]}
        outcome = {"summary": "", "evaluation": {"decision": "fail", "reason": "候选失败 <x>@y",
                                                "checks": checks},
                   "review": {"decision": "pass"}}
        body = pr_body({"title": "t"}, {"id": "r", "base": "b"}, outcome)
        self.assertIn("test&lt;0&gt;＠corp", body)
        self.assertNotIn("<", body)
        self.assertNotIn("@", body)
        self.assertIn("仅列前 5 条", body)
        self.assertIn("共 7 项失败", body)
        self.assertIn("未通过原因", body)

    def test_pr_body_bounds_large_check_and_file_evidence(self):
        checks = {"candidate": [{"name": "check-" + "x" * 180 + str(index), "passed": False}
                                for index in range(200)]}
        outcome = {"summary": "s",
                   "files": ["adaptive_rsi/generated/module_%02d.py" % index for index in range(50)],
                   "evaluation": {"checks": checks, "decision": "pass"},
                   "review": {"decision": "pass"}}
        body = pr_body({"title": "t"}, {"id": "r", "base": "b"}, outcome)
        self.assertLessEqual(len(body), 8000)
        self.assertIn("candidate 0/200", body)
        self.assertIn("已截断", body)

    @unittest.skipUnless(platform.system() == "Darwin", "macOS sandbox execution")
    def test_merged_feedback_rechecks_changed_mainline_and_reports_real_regression(self):
        (self.repo / "calculator.py").write_text("def add(a,b):\n    return a+b\n")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "fixed")
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        self.runtime.configure({"delivery": {"feedback_minutes": 5}, "github": {"repository": "example/project"}}, self.project)
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, "Fix addition")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        directory = self.store.root / "runs" / run["id"]
        directory.mkdir(parents=True)
        (directory / "dependencies").mkdir()
        acceptance = seal(SPEC, ["2+3=5"], directory / "acceptance")
        (directory / "acceptance.json").write_text(encode(acceptance))
        self.store.execute("UPDATE runs SET path=?,base=? WHERE id=?", (str(directory), base, run["id"]))
        self.store.transition(run["id"], "pr_open", {"pr": "https://github.com/example/project/pull/1"}, True)
        self.store.put_setting("delivery:" + run["id"], {"head": "candidate", "base": base, "branch": "main"})
        self.store.put_setting("run-baseline:" + run["id"], {"repository": "example/project", "branch": "main", "sha": base})
        pr = {"state": "MERGED", "headRefOid": "candidate", "baseRefOid": base, "mergeCommit": {"oid": base}}
        now = time.time()
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), base, "main")):
            tick(self.runtime, now)
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertEqual(result["feedback"]["state"], "verified")
        from adaptive_rsi.observation import delivery_window
        config = self.runtime.config(self.project)
        self.assertEqual(delivery_window(result, config, now)['state'], 'continue')
        (self.repo / "calculator.py").write_text("def add(a,b):\n    return a-b\n")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "later regression")
        head = git(self.repo, "rev-parse", "HEAD")
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")):
            tick(self.runtime, now + 301)
        result = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertEqual(result["feedback"]["state"], "regressed")
        observation = delivery_window(result, config, now + 301)
        self.assertEqual((observation['state'], observation['attribution']), ('pending_attribution', 'subsequent_mainline'))
        self.assertEqual((observation['version'], observation['observed_version']), (base, head))
        evaluation = result["feedback"]["evaluation"]
        report = json.loads((self.store.root / "runs" / run["id"] / evaluation["report"]).read_text(encoding="utf-8"))
        self.assertTrue(report["checks"]["baseline"][0]["passed"])
        self.assertFalse(report["checks"]["acceptance_candidate"][0]["passed"])
        self.assertTrue(self.store.one("SELECT 1 FROM tasks WHERE state='queued' AND title LIKE 'Investigate verified%'"))
        self.assertNotIn("evaluation", self.runtime.outcomes(self.project)[0]["feedback"])

    def test_tick_coalesces_baseline_fetch_across_ready_runs_and_monitors(self):
        # 同一 tick 内多个就绪 run + 到期 merged 监控共享一次真实 fetch：
        # 首个观测触发一次 baseline()，其余复用本轮读数。
        first = self.tracked_pr()
        self.runtime.configure({"github": {"repository": "example/project"},
                                "delivery": {"feedback_minutes": 5}}, self.project)
        head = git(self.repo, "rev-parse", "HEAD")
        self.runtime.goal(self.project, "Second delivery")
        second = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(second["id"], "pr_open",
                              {"pr": "https://github.com/example/project/pull/2"}, True)
        for run in (first, second):
            self.store.put_setting("delivery:" + run["id"], {"head": "head", "base": "base", "branch": "main"})
            self.store.put_setting("run-baseline:" + run["id"],
                                   {"repository": "example/project", "branch": "main", "sha": "base"})
            self.store.execute("UPDATE tasks SET state='pr_open' WHERE id=?", (run["task"],))
        runs = []
        for index, outcome in enumerate([
                {"merged_sha": head, "merged_at": time.time() - 400},
                {"merged_sha": head, "merged_at": time.time() - 400}]):
            self.runtime.goal(self.project, "monitor " + str(index))
            run = self.store.claim(self.project, self.runtime.config(self.project))
            directory = self.store.root / "runs" / run["id"]
            directory.mkdir(parents=True)
            (directory / "baseline-marker").write_text("x")
            self.store.transition(run["id"], "merged", outcome, True)
            self.store.put_setting("delivery:" + run["id"], {"head": "head", "base": "base", "branch": "main"})
            self.store.put_setting("run-baseline:" + run["id"],
                                   {"repository": "example/project", "branch": "main", "sha": "base"})
            runs.append(run)
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "main",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
              "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        fetch_calls = []

        def counted_baseline(runtime, project, config):
            fetch_calls.append(project["id"])
            return str(self.repo), head, "main"

        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.baseline", side_effect=counted_baseline), \
                patch.object(self.runtime.evaluator, "evaluate",
                             return_value={"decision": "pass", "checks": {}}), \
                patch("adaptive_rsi.release.advance", return_value={}):
            tick(self.runtime, time.time())
        # 两个 merged run 各走一次到期监控：首个观测调用一次 baseline()，
        # 其余 run 复用本轮共享读数，不再各自 fetch。
        self.assertEqual(len(fetch_calls), 1)
        self.assertEqual(fetch_calls[0], self.project)
        for run in runs:
            saved = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
            self.assertEqual(saved["feedback"]["state"], "verified")

    def postmerge_scenario(self, second_change=None, distinct_baselines=True):
        """两个到期监控 run：默认各记不同的 merged_sha；可要求共用同一 baseline。"""
        self.runtime.configure({"github": {"repository": "example/project"},
                                "delivery": {"feedback_minutes": 5}}, self.project)
        self.runtime.pause(self.project, False)
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        first = self.commit_mainline("calculator.py", "def add(a, b):\n    return a + b\n", "merge one")
        path, content = second_change or ("calculator.py", "def add(a, b):\n    return a + b  # second\n")
        second = self.commit_mainline(path, content, "merge two")
        head = self.commit_mainline("calculator.py", "def add(a, b):\n    return a + b  # head\n", "mainline")
        return self.postmerge_monitors([first, second] if distinct_baselines else [second, second]), head

    def postmerge_monitors(self, merges, verified=True):
        """到期监控 run；verified=False 时本 tick 需评估各 run 自己的合并提交。"""
        runs = []
        for index, merged in enumerate(merges):
            self.runtime.goal(self.project, "monitor " + str(index))
            run = self.store.claim(self.project, self.runtime.config(self.project))
            (self.store.root / "runs" / run["id"]).mkdir(parents=True)
            result = {"merged_sha": merged, "merged_at": time.time() - 400}
            if verified:
                result["feedback"] = {"state": "verified", "head": "older", "checked_at": time.time() - 400,
                                      "merge": {"sha": merged, "state": "verified", "decision": "pass",
                                                "checked_at": time.time() - 400}}
            self.store.transition(run["id"], "merged", result, True)
            self.store.put_setting("delivery:" + run["id"], {"head": "head", "base": "base", "branch": "main"})
            self.store.put_setting("run-baseline:" + run["id"],
                                   {"repository": "example/project", "branch": "main", "sha": "base"})
            self.store.execute("UPDATE runs SET started=? WHERE id=?", (index + 1, run["id"]))
            runs.append(run)
        return runs

    def commit_mainline(self, relative, content, message):
        (self.repo / relative).write_text(content)
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", message)
        return git(self.repo, "rev-parse", "HEAD")

    def postmerge_tick(self, head, report):
        """一次 tick：evaluate 用固定结论替代真实检查，返回其 mock。"""
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), \
                patch.object(self.runtime.evaluator, "evaluate", return_value=report) as evaluate, \
                patch("adaptive_rsi.release.advance", return_value={}):
            tick(self.runtime, time.time())
        return evaluate

    def postmerge_results(self, runs):
        return [json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
                for run in runs]

    def test_tick_reuses_postmerge_evaluation_for_the_same_mainline_inputs(self):
        # 同 tick、同 baseline、同 head、同变更路径集：整套快照+固定检查只做一次，第二个 run 标注来源。
        runs, head = self.postmerge_scenario(distinct_baselines=False)
        evaluate = self.postmerge_tick(head, {"decision": "pass", "checks": {"candidate": []}})
        saved = self.postmerge_results(runs)
        self.assertEqual(evaluate.call_count, 1)
        self.assertEqual([entry["feedback"]["state"] for entry in saved], ["verified", "verified"])
        self.assertNotIn("reused_from", saved[0]["feedback"])
        self.assertEqual(saved[1]["feedback"]["reused_from"], runs[0]["id"])

    def test_tick_reuses_merge_self_check_for_the_same_merged_sha(self):
        # 证据脚本场景：两个 run 的 merged_sha 就是同一主线 head，合并提交自检只跑一次。
        self.runtime.configure({"github": {"repository": "example/project"},
                                "delivery": {"feedback_minutes": 5}}, self.project)
        self.runtime.pause(self.project, False)
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        head = self.commit_mainline("calculator.py", "def add(a, b):\n    return a + b\n", "only merge")
        runs = self.postmerge_monitors([head, head], verified=False)
        evaluate = self.postmerge_tick(head, {"decision": "pass", "checks": {"candidate": []}})
        saved = self.postmerge_results(runs)
        self.assertEqual(evaluate.call_count, 1)
        self.assertEqual([entry["feedback"]["state"] for entry in saved], ["verified", "verified"])
        self.assertEqual(saved[1]["feedback"]["reused_from"], runs[0]["id"])
        self.assertEqual(saved[0]["feedback"]["merge"]["decision"], "pass")

    def test_postmerge_evaluation_is_not_shared_when_changed_files_differ(self):
        # merged_sha→head 之间动过的文件集不同会改变 harness 冻结范围，结论不可互换。
        runs, head = self.postmerge_scenario(("tests/test_calculator.py", "# later mainline test edit\n"))
        evaluate = self.postmerge_tick(head, {"decision": "pass", "checks": {"candidate": []}})
        saved = self.postmerge_results(runs)
        self.assertEqual(evaluate.call_count, 2)
        self.assertEqual([entry["feedback"].get("reused_from") for entry in saved], [None, None])

    def test_postmerge_evaluation_is_not_shared_across_different_merge_baselines(self):
        # 评审 P1：两个合并提交到同一 head 的路径集相同（都只动 calculator.py），
        # 但 baseline 内容不同，冻结进候选的 harness 可能给出相反结论，不能互换。
        runs, head = self.postmerge_scenario()
        evaluate = self.postmerge_tick(head, {"decision": "pass", "checks": {"candidate": []}})
        saved = self.postmerge_results(runs)
        self.assertEqual(evaluate.call_count, 2)
        self.assertEqual([entry["feedback"].get("reused_from") for entry in saved], [None, None])

    def test_reused_postmerge_failure_creates_one_investigation_per_head(self):
        # 复用同一 head 的失败结论不得为每个 run 各建一份调查任务。
        runs, head = self.postmerge_scenario(distinct_baselines=False)
        report = {"decision": "fail", "checks": {"candidate": [
            {"name": "real unittest regression", "passed": False, "stdout": "", "stderr": "boom"}]}}
        evaluate = self.postmerge_tick(head, report)
        saved = self.postmerge_results(runs)
        self.assertEqual(evaluate.call_count, 1)
        self.assertEqual([entry["feedback"]["state"] for entry in saved], ["regressed", "regressed"])
        self.assertEqual(saved[1]["feedback"]["reused_from"], runs[0]["id"])
        tasks = self.store.query("SELECT * FROM tasks WHERE fingerprint LIKE 'postmerge:%'")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(saved[1]["feedback"]["investigation_task"], tasks[0]["id"])

    def test_later_tick_reuses_the_persisted_postmerge_evaluation(self):
        # 不同 tick 的另一个同输入 run 命中持久键，不再重跑快照与固定检查。
        from adaptive_rsi.delivery import feedback
        runs, head = self.postmerge_scenario(distinct_baselines=False)
        now = time.time()
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), \
                patch.object(self.runtime.evaluator, "execution_identity", return_value=EXECUTION_IDENTITY), \
                patch.object(self.runtime.evaluator, "evaluate",
                             return_value={"decision": "pass", "checks": {"candidate": []}}) as evaluate:
            for run in runs:
                outcome = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
                feedback(self.runtime, self.runtime.project(self.project), run, outcome,
                         self.runtime.config(self.project), now, shared={})
        saved = self.postmerge_results(runs)
        self.assertEqual(evaluate.call_count, 1)
        self.assertEqual(saved[1]["feedback"]["reused_from"], runs[0]["id"])
        self.assertEqual(saved[1]["feedback"]["evaluation"]["decision"], "pass")
        self.assertEqual(len(self.store.query("SELECT * FROM settings WHERE key LIKE 'postmerge-eval:%'")), 1)

    def test_persisted_postmerge_evaluation_requires_a_resolved_execution_identity(self):
        # 评审 P2：宿主工具链或可变镜像标签无法证明跨 tick 的执行环境相同，
        # 没有可解析的执行身份时只允许本 tick 内共享，不得读写持久结论。
        from adaptive_rsi.delivery import feedback
        runs, head = self.postmerge_scenario(distinct_baselines=False)
        now = time.time()
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), \
                patch.object(self.runtime.evaluator, "execution_identity", return_value=None), \
                patch.object(self.runtime.evaluator, "evaluate",
                             return_value={"decision": "pass", "checks": {"candidate": []}}) as evaluate:
            for run in runs:
                outcome = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
                feedback(self.runtime, self.runtime.project(self.project), run, outcome,
                         self.runtime.config(self.project), now, shared={})
        saved = self.postmerge_results(runs)
        self.assertEqual(evaluate.call_count, 2)
        self.assertEqual([entry["feedback"].get("reused_from") for entry in saved], [None, None])
        self.assertEqual(self.store.query("SELECT * FROM settings WHERE key LIKE 'postmerge-eval:%'"), [])

    def postmerge_run_config(self, run, **updates):
        """Stored run config with the extra fields this run was claimed with."""
        saved = json.loads(run["config"] or "{}")
        saved.update(updates)
        run["config"] = json.dumps(saved)
        return saved

    def postmerge_replay(self, runs, head, configs, identity=EXECUTION_IDENTITY):
        """Run feedback for each run with its own stored config; returns the evaluate mock."""
        from adaptive_rsi.delivery import feedback
        now = time.time()
        with patch("adaptive_rsi.delivery.baseline", return_value=(str(self.repo), head, "main")), \
                patch.object(self.runtime.evaluator, "execution_identity", return_value=identity), \
                patch.object(self.runtime.evaluator, "evaluate",
                             return_value={"decision": "pass", "checks": {"candidate": []}}) as evaluate:
            for run, config in zip(runs, configs):
                outcome = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
                feedback(self.runtime, self.runtime.project(self.project), run, outcome, config, now, shared={})
        return evaluate

    def test_postmerge_evaluation_is_not_shared_across_different_validation_controls(self):
        # 评审 P1：宿主反例控制不同会改变结论（未检出即 insufficient_evidence），
        # 同一 head/baseline/变更集也不能互换缓存结论。
        runs, head = self.postmerge_scenario(distinct_baselines=False)
        configs = []
        for index, run in enumerate(runs):
            control = {"name": "control", "argv": ["python3", "-c", "print(1)"], "detect": "value-" + str(index)}
            configs.append(self.postmerge_run_config(run, validation={"controls": [control],
                                                                      "affected_check_scheduling": False}))
        evaluate = self.postmerge_replay(runs, head, configs)
        saved = self.postmerge_results(runs)
        self.assertEqual(evaluate.call_count, 2)
        self.assertEqual([entry["feedback"].get("reused_from") for entry in saved], [None, None])

    def postmerge_seeded_runs(self, digests):
        """两个带冻结依赖的监控 run：按给定摘要记录环境事件，返回 (runs, head, configs)。"""
        runs, head = self.postmerge_scenario(distinct_baselines=False)
        configs = []
        for run, digest in zip(runs, digests):
            (self.store.root / "runs" / run["id"] / "dependencies" / "node_modules").mkdir(parents=True)
            self.store.event("environment", "Dependency snapshot frozen", self.project, run["id"],
                             {"bytes": 1, "sha256": digest * 64})
            configs.append(self.postmerge_run_config(run, environment={"seed_paths": ["node_modules"],
                                                                       "max_seed_mb": 256}))
        return runs, head, configs

    def test_postmerge_evaluation_is_not_shared_across_different_frozen_seeds(self):
        # 评审 P2：seed_paths 只说明路径，两个 run 冻结的依赖内容不同时固定检查
        # 可能给出相反结论，因此键里必须有冻结内容的摘要。
        runs, head, configs = self.postmerge_seeded_runs(["0", "1"])
        evaluate = self.postmerge_replay(runs, head, configs)
        saved = self.postmerge_results(runs)
        self.assertEqual(evaluate.call_count, 2)
        self.assertEqual([entry["feedback"].get("reused_from") for entry in saved], [None, None])

    def test_postmerge_evaluation_is_shared_across_identical_frozen_seeds(self):
        # 摘要相同仍可复用：纳入依赖身份不能把正常共享一并关掉。
        runs, head, configs = self.postmerge_seeded_runs(["d", "d"])
        evaluate = self.postmerge_replay(runs, head, configs)
        saved = self.postmerge_results(runs)
        self.assertEqual(evaluate.call_count, 1)
        self.assertEqual(saved[1]["feedback"]["reused_from"], runs[0]["id"])

    def test_bounded_postmerge_evaluation_keeps_baseline_verdict_and_failures(self):
        # 评审 P2：截断不能把 baseline 失败改写成通过，也不能丢掉候选失败摘录。
        from adaptive_rsi.delivery import bounded_evaluation, failure_attribution
        baseline_rows = [{"name": "baseline " + str(index), "passed": True} for index in range(45)]
        baseline_rows.append({"name": "late baseline failure", "passed": False, "stderr": "boom"})
        result = {"decision": "fail", "checks": {
            "baseline": baseline_rows,
            "candidate": [{"name": "candidate failure " + str(index), "passed": False, "stdout": "boom"}
                          for index in range(3)]}}
        bounded = bounded_evaluation(result, time.time())
        attribution = failure_attribution("merged-sha", "head-sha", bounded)
        self.assertFalse(attribution["merge_baseline_passed"])
        self.assertEqual(attribution["scope"], "unknown")
        rows = [row for values in bounded["checks"].values() for row in values]
        self.assertEqual(len(rows), 40)
        names = [row["name"] for row in rows]
        self.assertIn("late baseline failure", names)
        self.assertIn("candidate failure 0", names)

    def test_tick_shares_baseline_only_within_the_same_target_branch(self):
        # 评审回归：同项目内 main 的到期监控先执行时，其读数按 (项目, 目标分支)
        # 缓存；随后面向 release 的就绪 run 必须再取一次 release 的真实读数，
        # 不能拿 main 的监控结果让「branch == policy[branch]」静默失败、跳过合并。
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        self.runtime.configure({"github": {"repository": "example/project"},
                                "delivery": {"mode": "pr", "auto_merge": True, "feedback_minutes": 5}},
                               self.project)
        self.runtime.pause(self.project, False)
        head = git(self.repo, "rev-parse", "HEAD")
        self.runtime.goal(self.project, "Monitor main delivery")
        monitor = self.store.claim(self.project, self.runtime.config(self.project))
        directory = self.store.root / "runs" / monitor["id"]
        directory.mkdir(parents=True)
        (directory / "baseline-marker").write_text("x")
        self.store.transition(monitor["id"], "merged",
                              {"merged_sha": head, "merged_at": time.time() - 400}, True)
        self.store.put_setting("delivery:" + monitor["id"], {"head": "h", "base": "b", "branch": "main"})
        self.store.put_setting("run-baseline:" + monitor["id"],
                               {"repository": "example/project", "branch": "main", "sha": "b"})
        self.runtime.goal(self.project, "Release delivery")
        ready = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(ready["id"], "pr_open",
                              {"pr": "https://github.com/example/project/pull/2"}, True)
        self.store.put_setting("delivery:" + ready["id"], {"head": "h", "base": "b", "branch": "release"})
        self.store.put_setting("run-baseline:" + ready["id"],
                               {"repository": "example/project", "branch": "release", "sha": "b"})
        self.store.execute("UPDATE tasks SET state='pr_open' WHERE id=?", (ready["task"],))
        self.store.execute("UPDATE runs SET started=? WHERE id=?", (1, monitor["id"]))
        self.store.execute("UPDATE runs SET started=? WHERE id=?", (2, ready["id"]))
        pr = {"state": "OPEN", "headRefOid": "h", "baseRefOid": "b", "baseRefName": "release",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
              "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        fetch_calls = []

        def by_branch(runtime, project, config):
            branch = config["delivery"]["base_branch"]
            fetch_calls.append(branch)
            return str(self.repo), head if branch == "main" else "b", branch

        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.baseline", side_effect=by_branch), \
                patch.object(self.runtime.evaluator, "evaluate",
                             return_value={"decision": "pass", "checks": {}}), \
                patch("adaptive_rsi.delivery.checked", return_value="") as command, \
                patch("adaptive_rsi.release.advance", return_value={}):
            tick(self.runtime, time.time())
        # main 监控读数与 release 准入复核各自真实 fetch 一次，就绪 run 照常合并。
        self.assertEqual(fetch_calls, ["main", "release"])
        command.assert_called_once_with(
            ["gh", "pr", "merge", "https://github.com/example/project/pull/2",
             "--repo", "example/project", "--squash", "--match-head-commit", "h"])

    def test_recovered_publish_recognizes_existing_delivery_without_pushing_again(self):
        self.runtime.pause(self.project, False)
        self.runtime.goal(self.project, "Fix addition")
        original = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(original["id"], "pr_open", {"pr": "https://github.com/example/project/pull/1"}, True)
        self.store.add_task(self.project, "system_publish", "publish:" + original["id"], "publish", original["id"])
        run = self.store.claim(self.project, self.runtime.config(self.project))
        with patch.object(self.runtime, "publish") as publish:
            self.runtime.process(run)
        publish.assert_not_called()
        self.assertEqual(self.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "completed")

    def test_completed_merged_run_skips_origin_probe_and_advance(self):
        # 监控已结束且无自动化待办的合并运行不再逐轮付出 origin 探测与 advance 调用；
        # 同一 tick 内仍在跟踪的 pr_open 行必须照常处理。
        tracked = self.tracked_pr()
        head = git(self.repo, "rev-parse", "HEAD")
        self.runtime.goal(self.project, "Completed delivery")
        merged = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(merged["id"], "merged",
                              {"merged_sha": head, "merged_at": time.time() - 400,
                               "monitoring_completed": True}, True)
        self.store.put_setting("delivery:" + merged["id"], {"head": "head", "base": "base", "branch": "main"})
        self.store.execute("UPDATE runs SET started=? WHERE id=?", (1, merged["id"]))
        self.store.execute("UPDATE runs SET started=? WHERE id=?", (2, tracked["id"]))
        pr = {"state": "OPEN", "headRefOid": "head", "baseRefOid": "base", "baseRefName": "main",
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "REVIEW_REQUIRED",
              "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        probes = []
        with patch("adaptive_rsi.delivery.pr_view", return_value=pr), \
                patch("adaptive_rsi.delivery.origin_repository",
                      side_effect=lambda root: probes.append(str(root)) or "example/project"), \
                patch("adaptive_rsi.release.advance", return_value={}) as advance:
            tick(self.runtime, time.time())
        # 只有 pr_open 行需要探测远端；merged 行在解析结果后即被跳过。
        self.assertEqual(probes, [str(self.repo)])
        advance.assert_not_called()
        saved = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (tracked["id"],))["result"])
        self.assertEqual(saved["delivery_status"], "waiting_review")

    def test_merged_run_with_pending_release_is_still_processed(self):
        # 仍有发布待办的合并运行不能因为监控结束被跳过：它要继续探测目标仓库并推进自动化。
        self.runtime.configure({"github": {"repository": "example/project"},
                                "delivery": {"mode": "pr",
                                             "release": {"enabled": True,
                                                         "workflow": ".github/workflows/release.yml",
                                                         "ref": "v1.0.0", "sha": "a" * 40}}}, self.project)
        git(self.repo, "remote", "add", "origin", "https://github.com/example/project.git")
        self.runtime.pause(self.project, False)
        head = git(self.repo, "rev-parse", "HEAD")
        self.runtime.goal(self.project, "Completed delivery")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(run["id"], "merged",
                              {"merged_sha": head, "merged_at": time.time() - 400,
                               "monitoring_completed": True}, True)
        self.store.put_setting("delivery:" + run["id"], {"head": "head", "base": "base", "branch": "main"})
        self.store.put_setting("automation:" + run["id"] + ":release",
                               {"state": "queued", "repository": "example/project",
                                "workflow": ".github/workflows/release.yml", "ref": "v1.0.0",
                                "sha": head, "workflow_sha": "a" * 40, "operation_id": "rsi-test"})
        with patch("adaptive_rsi.delivery.origin_repository", return_value="example/project") as probe, \
                patch("adaptive_rsi.release.advance", return_value={}) as advance:
            tick(self.runtime, time.time())
        probe.assert_called_once_with(str(self.repo))
        advance.assert_called_once()
        self.assertEqual(advance.call_args[0][2]["id"], run["id"])
        saved = json.loads(self.store.one("SELECT result FROM runs WHERE id=?", (run["id"],))["result"])
        self.assertIn("automation", saved)
