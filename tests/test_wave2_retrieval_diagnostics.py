"""Wave 2 host contracts using temporary checkouts and deterministic failure logs."""
import ast
import json
import math
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from adaptive_rsi import code_graph as graph, context, diagnostics as diag
from adaptive_rsi.config import DEFAULTS, merge
from adaptive_rsi.evaluator import Evaluator
from adaptive_rsi.experience import retry_feedback
from adaptive_rsi.gitops import git, snapshot
from adaptive_rsi.native import WorkspaceTools
from adaptive_rsi.process import Sandbox
from adaptive_rsi.store import Store
from tests.test_observatory_and_shadow import Project
from tests.test_runtime import CHECKS


class Repository(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")

    def write(self, files):
        for path, text in files.items():
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")

    def history(self, *revisions):
        # Feed synthetic objects directly into an isolated temporary Git database.
        stream = ""
        for index, files in enumerate(revisions):
            stream += ("commit refs/heads/wave2\n"
                       f"committer Test <test@example.org> {1600000000 + index * 86400} +0000\n"
                       "data 4\ntest\n")
            for path, text in files.items():
                stream += f"M 100644 inline {path}\ndata {len(text.encode())}\n{text}\n"
            stream += "\n"
        subprocess.run(["git", "-C", str(self.repo), "fast-import", "--quiet"],
                       input=stream.encode(), check=True)
        git(self.repo, "checkout", "-q", "wave2")
        return git(self.repo, "rev-parse", "HEAD")

    def sample(self):
        self.write({"pkg/math.py": "RATE = 5\ndef net_cost(x):\n    return RATE * x\n",
                    "pkg/service.py": "from .math import net_cost as cost\ndef invoice(x): return cost(x)\n",
                    "tests/test_service.py": "from pkg.service import invoice\ndef test_invoice(): assert invoice(2)\n",
                    "docs/schema.sql": "-- invoice net_cost\n",
                    "pkg/entry.py": "from .service import invoice\ndef main(): return invoice(3)\n"})


class RetrievalTest(Repository):
    def test_typed_edges_and_blob_cache_rebind_after_move(self):
        self.sample()
        self.write({"pkg/tax.pyi": "class Tax:\n    def quote(self, amount): ...\n",
                    "pkg/quote.py": "from .tax import Tax\ndef billing(): return Tax().quote(3)\n",
                    "pkg/meter.py": "class Meter:\n    def inc(self):\n        self.value += 1\n"})
        with patch.object(graph.ast, "parse", wraps=ast.parse) as parse:
            index = graph.build_graph(self.repo)
            parse.reset_mock()
            (self.repo / "pkg/quote.py").rename(self.repo / "pkg/new.py")
            self.write({"pkg/entry.py": "def wave_two_edited_once(): pass\n"})
            moved = graph.build_graph(self.repo)
            self.assertEqual(parse.call_count, 1)
        self.assertTrue({"module", "class", "method", "test", "variable", "function"} <=
                        {node.kind for node in index.nodes.values()})
        edges = {(e.source_id, e.relation, e.target_id) for e in moved.edges}
        self.assertIn(("pkg/new.py::billing", "CALLS", "pkg/tax.pyi::Tax.quote"), edges)
        self.assertIn(("pkg/service.py", "IMPORTS", "pkg/math.py"), edges)
        self.assertIn(("pkg/service.py::invoice", "CALLS", "pkg/math.py::net_cost"), edges)
        self.assertIn(("tests/test_service.py::test_invoice", "TESTS", "pkg/service.py::invoice"), edges)
        for relation in ("READS", "WRITES"):
            self.assertIn(("pkg/meter.py::Meter.inc", relation, "pkg/meter.py::Meter.value"), edges)
        self.assertIn(("pkg/math.py", "DEFINES", "pkg/math.py::RATE"), edges)

    def test_heuristic_declarations_and_imports(self):
        self.write({"ui/widget.svelte": "<script>import {compute} from './math';</script>",
                    "ui/math.ts": "export function compute(x: number) {return x}",
                    "src/main.rs": "use crate::tax::cost;\nfn main() {}",
                    "src/tax.rs": "pub fn cost() {}",
                    "lib.go": "package main\nfunc (t Tax) Value() int {return 1}"})
        index = graph.build_graph(self.repo)
        for name in ("ui/math.ts::compute", "src/main.rs::main", "lib.go::Value"):
            self.assertEqual(index.nodes[name].kind, "declaration")
        edges = {(e.source_id, e.target_id) for e in index.edges if e.relation == "IMPORTS" and .5 <= e.confidence <= .75}
        self.assertIn(("ui/widget.svelte", "ui/math.ts"), edges)
        self.assertIn(("src/main.rs", "src/tax.rs"), edges)

    def test_exact_identifier_beats_short_split_tokens_and_named_test_links(self):
        self.write({"a.js": "const checks = [];",
                    "service.py": "def prioritize_checks(items):\n    return items\n",
                    "tests/test_logic.py": "def test_prioritize_checks(): pass\n"})
        row, = context.code_map(self.repo, "prioritize_checks", limit=1)["files"]
        self.assertEqual(row["path"], "service.py")
        indexed = graph.build_graph(self.repo, frames=[
            {"path": "service.py", "symbol": "prioritize_checks", "line": 2}])
        edges = {(e.source_id, e.relation, e.target_id) for e in indexed.edges}
        self.assertIn(("tests/test_logic.py::test_prioritize_checks", "TESTS",
                       "service.py::prioritize_checks"), edges)
        self.assertIn(("service.py", "FAILURE_FRAME", "service.py::prioritize_checks"), edges)

    def test_large_early_files_do_not_starve_late_paths_or_symbols(self):
        self.write({f"aaa/{n}.md": "#" * 1024 * 1024 for n in range(13)})
        self.write({"zzz/user_auth.py": "def resetPassword():\n    return '登录失败'\n",
                    "zzz/other.py": "def lateOnlySymbol(): pass\n"})
        git(self.repo, "add", "-A")
        result = context.code_map(self.repo, "user_auth reset password 登录", limit=1)
        self.assertEqual(result["total_files"], 15)
        self.assertEqual(result["files"][0]["symbols"], ["resetPassword"])
        self.assertEqual(context.code_map(self.repo, "lateOnlySymbol", 1)["files"][0]["path"], "zzz/other.py")
        self.assertIn("password", set(context._tokens("resetPassword")))
        self.assertIn("auth", set(context._tokens("user_auth")))
        self.assertIn("登录失", set(context._tokens("登录失败")))

    def test_time_cutoff_contribution_and_artifact_filter(self):
        self.history({"a.py": "a", "b.py": "b", "Cargo.lock": "0", "app.min.js": "0"},
                     {f"mass{i}.py": "x" for i in range(30)},
                     {"a.py": "aa", "c.py": "cc", "d.py": "dd", "pnpm-lock.yaml": "x"},
                     {"a.py": "aaa", "future.py": "leak"})
        base = git(self.repo, "rev-parse", "HEAD~1")
        with patch.object(graph, "git", wraps=git) as read:
            edges = graph.build_co_change_edges(self.repo, base, tau_days=2.)
            self.assertTrue(all(base in call.args and "HEAD" not in call.args for call in read.call_args_list))
        values = {(e.source_id, e.target_id): e.confidence for e in edges}
        self.assertEqual(set(values), {("a.py", "b.py"), ("a.py", "c.py"), ("a.py", "d.py"), ("c.py", "d.py")})
        self.assertAlmostEqual(values["a.py", "b.py"], math.exp(-1))
        self.assertEqual(values["a.py", "d.py"], .5)
        self.assertTrue(any(e.target_id == "future.py" for e in graph.build_co_change_edges(self.repo)))
        self.assertFalse(graph.build_co_change_edges(self.repo, "deadbeef"))
        snap = snapshot(self.repo, self.root / "snapshot", base)
        result = context.code_map(snap, "a.py", base_sha=base, history_workspace=self.repo)
        self.assertTrue(result["retrieval_meta"]["co_change_used"])
        self.assertNotIn("future.py", json.dumps(result))
        history_only = context.code_map(snap, "a.py", 1, base_sha=base, history_workspace=self.repo,
                                        retrieval_weights={"bm25": 0, "graph": 0, "seed": 0})
        self.assertEqual(history_only["files"][0]["path"], "b.py")

    def test_two_hop_reverse_reach_and_budget(self):
        self.sample()
        index = graph.build_graph(self.repo)
        seed = {"pkg/math.py::net_cost": 1}
        first = graph.propagate_local(index, seed, hops=1)
        second = graph.propagate_local(index, seed)
        self.assertIn("pkg/service.py::invoice", first)
        self.assertNotIn("tests/test_service.py::test_invoice", first)
        self.assertIn("tests/test_service.py::test_invoice", second)
        self.assertAlmostEqual(sum(second.values()), 1.)
        self.assertLessEqual(len(graph.propagate_local(index, seed, max_nodes=2)), 2)

    def test_hybrid_slots_fusion_mmr_and_hard_token_limit(self):
        self.sample()
        self.write({f"pkg/copy{n}.py": "def net_cost_copy(): pass\n" for n in range(10)})
        trace = '  File "/tmp/run/pkg/entry.py", line 2, in main'
        result = context.code_map(self.repo, "net_cost", limit=5, tracebacks=[trace])
        meta = result["retrieval_meta"]
        self.assertEqual(meta["method"], "hybrid_symbol_graph")
        self.assertEqual(set(meta["slot_counts"]), {"failure_frames", "implementations", "tests", "callers", "contracts"})
        self.assertEqual(result["files"][0]["path"], "pkg/entry.py")
        self.assertTrue(0 < meta["retrieval_entropy"] <= 1)
        self.assertLessEqual(meta["tokens"], 900)
        few = context.code_map(self.repo, "net_cost", token_budget=130)
        self.assertTrue(few["files"])
        self.assertLessEqual(sum(map(context._cost, few["files"])), 130)
        self.assertFalse(context.code_map(self.repo, "net_cost", token_budget=1)["files"])
        scores = context._rrf({"a": {"x": 3, "y": 4}, "b": {"x": 1}}, {"a": 1., "b": 2.})
        self.assertAlmostEqual(scores["x"], 1 / 62 + 2 / 61)
        items = {p: {"path": p, "anchors": [], "symbols": [], "slot": "tests", "score": s}
                 for p, s in zip("abc", [.04, .039, .037])}
        selected = context._select(items, {"a": {"x"}, "b": {"x"}, "c": {"y"}}, {}, 2, 500)
        self.assertEqual([row["path"] for row in selected], ["a", "c"])

    def test_stack_formats_restrict_to_known_repository_files(self):
        text = ('File "/tmp/case/pkg/foo.py", line 17, in run\n'
                'at fetch (/home/ui/app.js:11:2)\n'
                "thread 'test_tax' panicked at src/tax.rs:9:3:\n"
                'at other (/tmp/untracked.js:5:5)')
        frames = graph.extract_traceback_seeds([text], ["pkg/foo.py", "ui/app.js", "src/tax.rs"])
        self.assertEqual([(f["symbol"], f["line"]) for f in frames], [("run", 17), ("fetch", 11), ("test_tax", 9)])
        self.assertEqual({f["relation"] for f in frames}, {"FAILURE_FRAME"})


class DiagnosticsTest(Repository):
    def test_in_memory_l0_and_native_write_replace(self):
        for path, text in [("x.py", "return 1"), ("x.pyi", "def x(: pass"), ("x.json", '{\n "k":} ')]:
            error = diag.l0_check_file(path, text)["errors"][0]
            self.assertTrue(error["line"] and error["offset"])
        self.assertTrue(diag.l0_check_file("x.rs", "fn")["skipped"])
        tool = WorkspaceTools(self.repo, "implementation", self.root / "state", DEFAULTS, lambda: False, [])
        tool.scope = ["example.py"]
        result = tool.execute("write_file", {"path": "example.py", "content": "def f(: pass"})
        self.assertEqual(result["written"], "example.py")
        self.assertFalse(result["diagnostics"]["ok"])
        fixed = tool.execute("replace_text", {"path": "example.py", "old": "(:", "new": "():"})
        self.assertTrue(fixed["diagnostics"]["ok"])
        self.assertFalse((self.repo / "__pycache__").exists())

    def test_batch_signature_removal_and_diff_entrypoint(self):
        base = self.history({"pkg/lib.py": "def old(): pass\ndef calc(x, *, rate=1): pass\n",
                             "pkg/run.py": "from .lib import old, calc as f\nold()\nf(1, rate=2)\n"})
        self.write({"pkg/lib.py": "from .missing import abc\ndef calc(x, *, fee): pass\n",
                    "pkg/other.py": "from .lib import lost\n",
                    "new.json": "{bad"})
        result = diag.diagnose_workspace_diff(self.repo, base)
        self.assertFalse(result["ok"])
        self.assertEqual([r["path"] for r in result["l0"] if not r["ok"]], ["new.json"])
        issues = result["l1"]["issues"]
        self.assertEqual({i["kind"] for i in issues},
                         {"broken_import", "signature_mismatch", "removed_referenced_symbol"})
        self.assertEqual(sum(i["kind"] == "broken_import" for i in issues), 2)
        self.assertIn("pkg/run.py:3", next(i for i in issues if i["kind"] == "signature_mismatch")["callers"])
        self.write({"pkg/lib.py": "def old(): pass\ndef calc(x, *, rate=1, extra=None): pass\n"})
        self.assertTrue(diag.l1_check_batch(self.repo, ["pkg/lib.py"],
                                           {"pkg/lib.py": "def old(): pass\ndef calc(x, *, rate=1): pass"})["ok"])

    def test_l2_and_cost_normalized_sort_keeps_every_check(self):
        self.sample()
        checks = [{"name": "unrelated", "argv": ["lint"], "timeout": 25},
                  {"name": "invoice", "argv": ["pytest", "tests/test_service.py"]}]
        index = graph.build_graph(self.repo)
        impacted = diag.select_impacted_tests(self.repo, ["pkg/math.py"], checks, graph=index)
        self.assertEqual(impacted["tests"], ["tests/test_service.py"])
        self.assertEqual([row["check"] for row in impacted["checks"]], checks[1:])
        ordered, details = diag.prioritize_checks(checks, changed_files=["pkg/math.py"], graph=index,
            history_stats={"invoice": {"runs": 10, "fails": 6, "avg_seconds": 1}})
        self.assertEqual(ordered, checks[::-1])
        self.assertAlmostEqual(details[0]["priority"], details[0]["probability"] / 1.5)
        self.assertGreater(details[0]["impact"], 0)
        self.assertAlmostEqual(details[1]["priority"], .25 / 25.5)
        other = {"name": "unrelated", "argv": ["pytest", "tests/test_other.py"]}
        self.assertFalse(diag.select_impacted_tests(self.repo, ["pkg/math.py"], [other], graph=index)["checks"])

    def test_migrated_callers_and_constructor_signature_changes(self):
        before = {"model.py": "def old(): pass\nclass Item:\n    def __init__(self): pass\n",
                  "client.py": "from model import Item, old\nold()\nItem()\n"}
        self.write({"model.py": "def new(): pass\nclass Item:\n    def __init__(self, key): pass\n",
                    "client.py": "from model import Item, new\nnew()\nItem()\n"})
        result = diag.l1_check_batch(self.repo, list(before), before)
        issue, = result["issues"]
        self.assertEqual((issue["kind"], issue["symbol"]), ("signature_mismatch", "Item.__init__"))

    def test_failure_fingerprint_redaction_and_retry(self):
        def check(tmp, address, line):
            return {"name": "unit", "passed": False, "stderr": (
                f'FAIL: test_cost (tests.Price)\nFile "/tmp/{tmp}/pkg/cost.py", line {line}, in cost\n'
                f'AssertionError: {address} != PRIVATE_TOKEN\n'
                'ERROR: test_other (tests.Other)\nFile "/tmp/.rsi-acceptance/sample.py", line 4, in hidden\n'
                'ImportError: missing')}
        rows = [check("tmp-A", "0xabc", 12), check("tmp-B", "0x111", 20)]
        groups = [diag.extract_failures(row, changed_files=["pkg/cost.py"], protected=["PRIVATE_TOKEN"])
                  for row in rows]
        self.assertEqual([f.failure_kind for f in groups[0]], ["assertion", "import"])
        self.assertEqual(groups[0][0].fingerprint, groups[1][0].fingerprint)
        self.assertNotEqual(groups[0][0].fingerprint, groups[0][1].fingerprint)
        self.assertEqual(groups[0][0].changed_frames[0]["path"], "pkg/cost.py")
        result = {"evaluation": {"checks": {"candidate": rows[:1], "acceptance_candidate": [{"name": "hidden-only"}]}},
                  "failure": {"code": "regression", "action": "retry"}}
        feedback = retry_feedback({"result": json.dumps(result)}, ["PRIVATE_TOKEN"])
        self.assertEqual(feedback["failure"], result["failure"])
        self.assertEqual(len(feedback["structured_failures"]), 2)
        self.assertEqual(len(feedback["failed_regression_checks"]), 1)
        self.assertIn("<sealed>", json.dumps(feedback))
        self.assertNotRegex(json.dumps(feedback), "PRIVATE_TOKEN|hidden-only|\\.rsi-acceptance")

    def test_pytest_node_rust_timeout(self):
        for text, expected, symbol in [
            ("FAILED tests/x.py::test_add - TypeError: wrong\n", "type_error", ""),
            ("not ok 2 - works\nAssertionError: wrong\n    at fetch (/tmp/ui/app.js:2:1)", "assertion", "fetch"),
            ("thread 'tests::it' panicked at src/lib.rs:6:3:\nboom", "runtime", "tests::it")]:
            failure, = diag.extract_failures({"name": "t", "stdout": text})
            self.assertEqual(failure.failure_kind, expected)
            self.assertTrue(failure.test_id)
            if symbol:
                self.assertEqual(failure.frames[0]["symbol"], symbol)
        timeout, = diag.extract_failures({"error_kind": "timeout", "error": "Command timed out"})
        self.assertEqual((timeout.failure_kind, timeout.candidate_status), ("timeout", "timeout"))

    def test_sealed_failure_fields_are_scrubbed_before_truncation(self):
        secret = "SEALED_ABCD" * 30
        failure, = diag.extract_failures({
            "name": "prefix-" + secret, "stderr":
            'FAIL: ' + secret[10:90] + '\nFile "/tmp/.rsi-acceptance/x.py", line 4, in hidden_func\n'
            'AssertionError: ' + secret}, protected=[secret], evidence_ref=secret)
        self.assertEqual(failure.frames[0]["symbol"], "<sealed>")
        self.assertNotRegex(json.dumps(failure.to_dict()), "SEALED|hidden_func|rsi-acceptance")

    def test_ochiai_math_and_fallback(self):
        coverage = {"bad": {"x", "y"}, "bad2": {"x"}, "ok": {"y", "z"}}
        scores = dict(diag.ochiai_rank(["bad", "bad2"], ["ok"], coverage))
        self.assertEqual(scores, {"x": 1., "y": .5, "z": 0.})
        self.assertEqual(dict(diag.ochiai_rank([], ["ok"], coverage)), {"y": 0., "z": 0.})
        self.assertEqual(diag.localize_suspicious_symbols([], test_symbol_coverage=coverage,
                         failing_tests=["bad"])["method"], "ochiai")
        self.sample()
        failures = diag.extract_failures({"stderr": 'File "pkg/math.py", line 3, in net_cost\nTypeError: fail'},
                                         changed_files=["pkg/math.py"])
        result = diag.localize_suspicious_symbols(failures, graph=graph.build_graph(self.repo))
        self.assertEqual(result["method"], "traceback_graph_fallback")
        self.assertEqual(result["ranking"][0][0], "pkg/math.py::net_cost")
        self.assertIn("pkg/service.py::invoice", dict(result["ranking"]))

    def test_ddmin_multi_hunk_and_budget(self):
        diff = ("diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n@@ -9 +9 @@\n-a\n+b\n"
                "diff --git a/b b/b\n--- a/b\n+++ b/b\n@@ -1 +1 @@\n-u\n+v\n")
        hunks = diag.split_unified_diff_hunks(diff)
        self.assertEqual(len(hunks), 3)
        self.assertTrue(hunks[1].startswith("diff --git a/a b/a"))
        self.assertNotIn("+y", hunks[1])
        minimal = diag.delta_debug_hunks(hunks, lambda subset: hunks[0] in subset and hunks[2] in subset)
        self.assertEqual(minimal, [hunks[0], hunks[2]])
        calls = []
        self.assertEqual(diag.delta_debug_hunks(hunks, lambda s: calls.append(s), max_steps=2), hunks)
        self.assertEqual(len(calls), 2)
        diag.delta_debug_hunks(hunks, lambda _: self.fail("budget exceeded"), max_steps=0)


class EvaluationOrderTest(Repository):
    def test_dependent_checks_keep_order_across_evaluations(self):
        base = self.history({"calculator.py": "VALUE = 'baseline'\n"})
        candidate = snapshot(self.repo, self.root / "candidate", base)
        (candidate / "calculator.py").write_text("VALUE = 'candidate'\n")
        # Only the consumer matches calculator.py. Running it first leaves it without its input.
        checks = [
            {"name": "prepare", "argv": ["python3", "-c",
                "from pathlib import Path; Path('input.txt').write_text('ready')"]},
            {"name": "verify", "argv": ["python3", "-c",
                "from pathlib import Path; from calculator import VALUE; "
                "assert Path('input.txt').read_text() == 'ready'; print(VALUE)"]},
        ]
        config = merge(DEFAULTS, {"checks": checks})
        store = Store(self.root / "state")
        self.addCleanup(store.close)
        evaluator = Evaluator(store)
        # Only Docker pins an image for cross-run baseline reuse. Seatbelt reruns the baseline.
        cacheable = Sandbox(store.root, config).backend() == "docker"
        for run in ("first", "second"):
            with self.subTest(run=run):
                directory = self.root / run
                result = evaluator.evaluate(self.repo, candidate, checks, directory, config,
                                            cache_scope="order", cache_base=base)
                cached = run == "second" and cacheable
                self.assertEqual((directory / "baseline").exists(), not cached)
                for stage in ("baseline", "candidate", "candidate_full"):
                    rows = result["checks"][stage]
                    self.assertEqual([row["name"] for row in rows], ["prepare", "verify"])
                    self.assertTrue(all(row["passed"] for row in rows), rows)
                    self.assertEqual([row.get("cached", False) for row in rows],
                                     [cached and stage == "baseline"] * 2)
                if not cached:
                    self.assertEqual(result["checks"]["baseline"][1]["stdout"].strip(), "baseline")
                self.assertEqual(result["checks"]["candidate"][1]["stdout"].strip(), "candidate")
                self.assertEqual(result["check_priority_order"]["candidate"], ["prepare", "verify"])
                self.assertTrue(result["candidate_full_reused"])
                self.assertEqual(result["decision"], "pass")


class IntegrationTest(Project):
    def test_evaluator_preserves_default_order_and_frozen_surface(self):
        checks = [{"name": "slow", "argv": ["slow"], "timeout": 60},
                  {"name": "fast", "argv": ["python3", "tests/test_calculator.py"], "timeout": 1}]
        calls = []
        def execute(sandbox, check, target, *args):
            stage = Path(target).name
            calls.append((stage, check["name"]))
            bad = stage == "candidate" and check["name"] == "fast"
            return {"name": check["name"], "argv": check["argv"], "exit_code": int(bad),
                    "error": None, "stdout": "Ran 1 test\n",
                    "stderr": 'File "calculator.py", line 2, in add\nAssertionError: private_123' if bad else ""}
        acceptance = {"hash": "h", "change_kind": "refactor", "criteria": ["preserve"],
                      "spec": {"files": [{"path": ".rsi-acceptance/a.py", "content": 'assert "private_123"'}],
                               "checks": [{"name": "sealed", "criteria": [0]}]},
                      "checks": [{"name": "sealed", "argv": ["independent"]}]}
        config = merge(DEFAULTS, {"detected_checks": False})
        with patch("adaptive_rsi.evaluator.Sandbox.check", autospec=True, side_effect=execute):
            result = Evaluator(self.store).evaluate(self.repo, self.repo, checks, self.root / "evaluation",
                                                   config, changed_files=["calculator.py"], acceptance=acceptance)
        # Keep the configured order for comparable baseline/candidate runs and dependent checks.
        self.assertEqual([name for stage, name in calls if stage == "candidate"], ["slow", "fast"])
        self.assertEqual([name for stage, name in calls if stage == "baseline"], ["slow", "fast"])
        self.assertIn(("acceptance_candidate", "sealed"), calls)
        self.assertEqual(result["decision"], "fail")
        self.assertEqual(result["check_priority_order"]["candidate"], ["slow", "fast"])
        self.assertEqual([r["name"] for r in result["checks"]["candidate_full"]], ["slow", "fast"])
        failure, = result["failures"]
        self.assertEqual(failure["baseline_status"], "passed")
        self.assertEqual(failure["changed_frames"][0]["path"], "calculator.py")
        self.assertNotIn("private_123", json.dumps(failure))
        self.assertEqual(failure["summary"], "<sealed>")

    def test_pipeline_passes_base_retry_frames_and_records_batch_diagnostics(self):
        self.runtime.configure({"checks": CHECKS, "limits": {"retries": 0}, "evolution": {"enabled": False}},
                               self.project)
        self.runtime.pause(self.project, False)
        task_id = self.runtime.goal(self.project, "Fix addition")
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.run_row(task_id, "previous", "failed", {"evaluation": {"checks": {"candidate": [{
            "name": "unit", "passed": False, "stdout": 'File "calculator.py", line 2, in add\nTypeError'}]}}})
        directory = self.root / "run"
        workspace = snapshot(self.repo, directory / "workspace", self.sha)
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True}), \
             patch.object(context, "code_map", wraps=context.code_map) as mapped, \
             patch.object(self.runtime.evaluator, "evaluate", return_value={"decision": "pass", "checks": {}}):
            self.runtime.execute_candidate(run, self.runtime.project(self.project), task, self.repo, self.sha,
                                           directory, workspace, [])
        self.assertEqual(mapped.call_args.kwargs["base_sha"], self.sha)
        self.assertIn('File "calculator.py", line 2, in add', mapped.call_args.kwargs["tracebacks"])
        saved = self.store.one("SELECT data FROM stages WHERE run=? AND stage='implementation'", (run["id"],))
        diagnostics = json.loads(saved["data"])["diagnostics"]
        self.assertTrue(diagnostics["ok"])
        self.assertIn("calculator.py", diagnostics["changed_files"])
