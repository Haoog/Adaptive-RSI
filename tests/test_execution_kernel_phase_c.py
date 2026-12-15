"""Phase C invariants. All model transports are fixtures, no paid probes."""
import concurrent.futures
import hashlib
import http.client
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from adaptive_rsi import schema_migrations
from adaptive_rsi.agent import CodexAgent, SCHEMAS
from adaptive_rsi.catalog import list_models
from adaptive_rsi.config import DEFAULTS, fingerprint, validate
from adaptive_rsi.delegation import Delegation, DelegationRunner
from adaptive_rsi.engine_adapters import CLAUDE_TOKEN, PI_TOKEN, EngineError, engine_for
from adaptive_rsi.gitops import WorktreeLease, git, isolated_workspace
from adaptive_rsi.graph_engine import ExecutionGraph, Interrupt, summary
from adaptive_rsi.hooks import PreToolUse, PostToolUse, Stop
from adaptive_rsi.model_center import discover
from adaptive_rsi.native import Conversation, WorkspaceTools, execute_tools
from adaptive_rsi.pi_agent import FLAGS
from adaptive_rsi.process import Cancelled
from adaptive_rsi.provider_health import ModelFailure
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.server import Server
from adaptive_rsi.session_tree import ExtensionManifest, ExtensionRegistry, SessionTree
from adaptive_rsi.store import Store
from tests.test_runtime import CHECKS, FakeAgent, fixture


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)


class JournalTest(Case):
    def test_migration_atomic_upgrade_checksum_heal_and_downgrade_refusal(self):
        root = self.root / "legacy"
        previous = tuple(s for s in schema_migrations.SCRIPTS if s[0] <= 16)
        with patch.object(schema_migrations, "SCRIPTS", previous):
            old = Store(root)
            old.put_setting("unchanged", 12)
            old.close()
        scripts = [(v, sql) for v, sql in schema_migrations.scripts() if v <= 17]
        self.assertEqual(scripts[-1][0], 17)
        broken = scripts[:-1] + [(17, scripts[-1][1] + b"BAD SQL;\n")]
        with patch.object(schema_migrations, "scripts", return_value=broken), self.assertRaises(sqlite3.Error):
            Store(root)
        with sqlite3.connect(root / "state.sqlite3") as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], 16)
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='graph_checkpoints'").fetchone())
        db.close()
        current = Store(root)
        self.assertEqual(current.setting("unchanged"), 12)
        self.assertEqual(current.schema_migrations()[16]["checksum"], hashlib.sha256(scripts[-1][1]).hexdigest())
        current.execute("DELETE FROM schema_migrations WHERE version=17")
        current.close()
        current = Store(root)
        self.assertEqual(len(current.schema_migrations()), schema_migrations.SCRIPTS[-1][0])
        self.assertEqual(current.query("PRAGMA foreign_key_check"), [])
        current.close()
        with patch.object(schema_migrations, "SCRIPTS", previous), self.assertRaisesRegex(RuntimeError, "newer"):
            Store(root)

    def test_partial_migration_cannot_be_healed_as_complete(self):
        self.store.execute("DELETE FROM schema_migrations WHERE version>=17")
        self.store.execute("DROP TABLE session_entries")
        self.store.execute("CREATE TABLE session_entries(run TEXT, branch_id TEXT, created REAL)")
        self.store.close()
        with self.assertRaisesRegex(RuntimeError, "Incomplete execution graph"):
            Store(self.root / "state")
        with sqlite3.connect(self.store.path) as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], 16)
        db.close()

    def test_real_pipeline_journal_and_private_run_projection(self):
        runtime = Runtime(self.store, FakeAgent())
        self.addCleanup(runtime.close)
        project = runtime.add_project(fixture(self.root / "project"))
        runtime.configure({"checks": CHECKS, "evolution": {"enabled": False}}, project)
        runtime.pause(project, False)
        runtime.goal(project, "Fix addition")
        run = self.store.claim(project, runtime.config(project))
        with patch("adaptive_rsi.readiness.inspect", return_value={"ready": True, "items": [], "checks": CHECKS}), \
                patch.object(runtime.evaluator, "evaluate", return_value={"decision": "pass", "reason": "ok", "checks": {"candidate": [{"passed": True}]}}):
            runtime.process(run)
        server = Server(runtime)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(server.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/run?id=" + run["id"], headers={"Cookie": server.cookie + "=" + server.token})
        data = json.load(conn.getresponse())
        self.assertEqual(data["state"], "awaiting_approval", data.get("result"))
        graph = ExecutionGraph(self.store, run["id"], project)
        self.assertEqual(set(graph.state()), set(graph.nodes) - {"delivery_auth", "delivery_receipt"})
        self.assertEqual(data["graph_interrupts"][0]["node"], "delivery_auth")
        self.assertNotIn("Corrected addition", str(data["graph_checkpoints"]))
        self.assertEqual(graph.state()["verify"].status, data["result"]["evaluation"]["decision"])
        with self.assertRaises(ValueError):
            runtime.deliver(run["id"], revision="stale")
        self.assertTrue(summary(self.store, run["id"])["graph_interrupts"])
        self.store.execute("UPDATE graph_interrupts SET expires=0 WHERE run=?", (run["id"],))
        runtime.deliver(run["id"])
        graph.ensure_writable()
        self.assertEqual([r["status"] for r in self.store.query(
            "SELECT status FROM graph_interrupts WHERE run=? ORDER BY revision", (run["id"],))],
            ["expired", "consumed"])
        self.assertFalse(summary(self.store, run["id"])["graph_interrupts"])
        self.assertIn("delivery_auth", graph.state())
        self.assertNotIn("delivery_receipt", graph.state())


class GraphTest(Case):
    def setUp(self):
        super().setUp()
        self.graph = ExecutionGraph(self.store, "r", "p")
        self.actions = {n: Mock(return_value={"decision": "pass"}) for n in self.graph.nodes}

    def advance(self, count):
        for _ in range(count):
            self.graph.step(self.actions, {})

    def resolve(self, item, decision="approve"):
        return self.graph.resume(item.id, item.digest, item.revision, decision, "owner")

    def test_branch_reuses_verified_patch_and_only_invalidates_dependent_nodes(self):
        self.advance(4)
        self.assertEqual(self.graph.next_nodes(), ("acceptance_baseline", "implement"))
        self.advance(5)
        original = self.graph.state()
        review = self.graph.replay_from_node("review", changed={"review_prompt": "new"})
        self.assertEqual(review.next_nodes(), ("review",))
        cp = review.state()["verify"]
        self.assertEqual(cp.output_ref, original["verify"].output_ref)
        self.assertEqual(cp.parent_ids, (original["verify"].seq,))
        acceptance = review.replay_from_node("review", changed=("acceptance",))
        self.assertIn("implement", acceptance.state())
        self.assertNotIn("verify", acceptance.state())
        self.assertEqual(acceptance.next_nodes(), ("acceptance_baseline",))
        patch_branch = self.graph.replay_from_node("review", changed=("patch",))
        self.assertNotIn("verify", patch_branch.state())
        self.assertEqual(self.graph.state(), original)
        experiment = self.graph.replay_from_node("risk_review", experiment=True)
        experiment.step(self.actions, {})
        self.assertEqual(experiment.next_nodes(), ())
        with self.assertRaises(ValueError):
            experiment.observe("delivery_auth", {}, {})
        with self.assertRaises(ValueError):
            experiment.replay_from_node("delivery_receipt", experiment=False)

    def test_interrupt_race_replay_expiry_and_takeover(self):
        item = self.graph.interrupt("ready", "scope_expansion", ttl=30)
        self.assertFalse(self.graph.resume(item.id, "wrong", item.revision, "approve", "owner"))
        self.assertFalse(self.graph.resume(item.id, item.digest, 22, "approve", "owner"))
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(self.resolve, [item]*8)), 1)
        expired = self.graph.interrupt("ready", "budget_exceeded", ttl=1)
        with patch("adaptive_rsi.graph_engine.time.time", return_value=expired.expires):
            self.assertFalse(self.resolve(expired))
            self.assertFalse(summary(self.store, "r")["graph_interrupts"])
        changed = self.graph.interrupt("ready", "scope_expansion")
        self.graph.observe("ready", {}, {})
        self.assertFalse(self.resolve(changed))
        takeover = self.graph.interrupt("freeze_baseline", "privilege_escalation")
        self.assertTrue(self.resolve(takeover, "takeover"))
        with self.assertRaises(PermissionError):
            self.graph.step(self.actions, {})
        with self.assertRaises(PermissionError):
            self.graph.replay_from_node("ready").ensure_writable()

    def test_one_claim_under_concurrency_and_no_write_after_reject(self):
        self.advance(5)
        started, finish = threading.Event(), threading.Event()
        def implement(inputs, parents):
            started.set()
            self.assertTrue(finish.wait(3))
            return {"decision": "pass"}
        self.actions["implement"].side_effect = implement
        request = self.graph.step(self.actions, {}, guard="scope_expansion")
        with self.assertRaises(PermissionError):
            self.graph.ensure_writable()
        self.assertTrue(self.resolve(request))
        with self.assertRaises(PermissionError):
            self.graph.ensure_writable()  # approval is consumed only by the matching claim
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            task = pool.submit(self.graph.step, self.actions, {})
            try:
                self.assertTrue(started.wait(2))
                self.assertIsNone(self.graph.step(self.actions, {}))
            finally:
                finish.set()
            self.assertEqual(task.result().status, "pass")
        self.actions["implement"].assert_called_once()
        veto = self.graph.step(self.actions, {}, guard="privilege_escalation")
        self.assertTrue(self.resolve(veto, "reject"))
        with self.assertRaises(PermissionError):
            self.graph.step(self.actions, {})
        self.actions["verify"].assert_not_called()

    def test_expiry_between_authorization_and_remote_write(self):
        self.advance(9)
        request = self.graph.step(self.actions, {})
        self.assertTrue(self.resolve(request))
        self.advance(1)
        with patch("adaptive_rsi.graph_engine.time.time", return_value=request.expires+1):
            renewed = self.graph.step(self.actions, {}, lookup_receipt=lambda: None)
            self.assertIsInstance(renewed, Interrupt)
            self.assertGreater(renewed.revision, request.revision)
        self.actions["delivery_receipt"].assert_not_called()

    def test_replay_never_copies_a_verdict_older_than_its_patch(self):
        self.advance(9)
        self.graph.observe("implement", {}, "different")
        copy = self.graph.replay_from_node("review")
        self.assertEqual(copy.next_nodes(), ("verify",))
        self.assertNotIn("verify", copy.state())

    def test_evidence_wait_and_bounded_repair(self):
        self.advance(6)
        self.actions["verify"].return_value = {"decision": "insufficient_evidence"}
        item = self.graph.step(self.actions, {})
        self.assertIsInstance(item, Interrupt)
        self.assertEqual(self.graph.next_nodes(), ())
        self.assertTrue(self.resolve(item, "supplement"))
        self.actions["verify"].return_value = {"decision": "repairable"}
        self.advance(1)
        self.assertEqual(self.graph.next_nodes(), ("implement",))
        self.advance(1)
        self.assertEqual(self.graph.step(self.actions, {}).reason, "budget_exceeded")
        self.assertEqual(self.actions["implement"].call_count, 2)
        self.assertEqual(self.actions["acceptance_baseline"].call_count, 1)

    def test_authorization_binds_inputs_unknown_write_only_reads_receipt(self):
        self.advance(9)
        approval = self.graph.step(self.actions, {"version": 1})
        self.assertTrue(self.resolve(approval))
        changed = self.graph.step(self.actions, {})
        self.assertIsInstance(changed, Interrupt)
        self.assertTrue(self.resolve(changed))
        self.advance(1)
        self.assertFalse(self.resolve(changed))
        self.actions["delivery_receipt"].side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.graph.step(self.actions, {}, lookup_receipt=lambda: None)
        self.assertEqual(self.graph.step(self.actions, {}, lookup_receipt=lambda: None).status, "unknown")
        self.graph.step(self.actions, {}, lookup_receipt=lambda: {"decision": "pass", "receipt": 42})
        self.actions["delivery_receipt"].assert_called_once()
        self.assertEqual(self.graph.next_nodes(), ())


class SessionTest(Case):
    def test_persistent_branches_delta_and_filesystem(self):
        tree = SessionTree(self.store, "session")
        tree.append("goal", "fix")
        tree.fork_branch("explore")
        path = self.root / "change"
        path.write_text("changed")
        entry = tree.append("note", {"changed_files": ["change"], "rejected": ["delete"]})
        delta = tree.switch_branch("main")
        self.assertEqual(delta["sources"], [entry.id])
        self.assertEqual(delta["changed_files"], ["change"])
        self.assertEqual(delta["rejected"], ["delete"])
        self.assertEqual(path.read_text(), "changed")
        self.assertEqual([e.payload for e in tree.build_context()], ["fix"])
        self.assertEqual(SessionTree(self.store, "session", branch="explore").build_context()[-1], entry)

    def test_compact_pin_errors_references_and_atomic_multicalls(self):
        tree = SessionTree()
        for kind in ("goal", "forbidden", "approval", "error"):
            tree.append(kind, kind)
        for i in range(8):
            for key in ("a", "b"):
                tree.append("tool_call", {"call_id": key + str(i)})
            for key in ("a", "b"):
                tree.append("tool_result", {"call_id": key + str(i), "text": "x"*2000,
                                            "error": i == 2, "evidence_refs": ["ref"]})
        full = tree.build_context()
        compact = tree.compact_branch(500)
        self.assertLess(len(compact), len(full))
        self.assertEqual(compact[:4], full[:4])
        self.assertEqual(compact[4].payload["evidence_refs"], ["ref"])
        ids = lambda kind: [e.payload["call_id"] for e in compact if e.kind == kind]
        self.assertEqual(ids("tool_call"), ids("tool_result"))
        self.assertEqual(ids("tool_call"), ["a2", "b2", "a6", "b6", "a7", "b7"])
        self.assertEqual(tree.build_context(), full)

    def test_partial_batch_cannot_be_split_by_a_fork(self):
        tree = SessionTree()
        for key in ("a", "b"):
            tree.append("tool_call", {"call_id": key})
        tree.append("tool_result", {"call_id": "a"})
        with self.assertRaises(ValueError):
            tree.fork_branch()
        tree.append("tool_result", {"call_id": "b"})
        tree.fork_branch("ok")
        self.assertEqual(tree.active, "ok")

    def test_native_protocol_compaction_keeps_complete_recent_batches(self):
        for protocol in ("responses", "anthropic", "gemini", "ollama", "chat_completions"):
            conv = Conversation(protocol, "fixture", "goal", [], "default")
            for i in range(7):
                key = "c" + str(i)
                call = {"id": key, "name": "list_files", "arguments": "{}"}
                msg = {"role": "assistant", "tool_calls": [{"id": key, "function": call}]}
                response = {"responses": {"output": [dict(call, type="function_call", call_id=key)]},
                            "anthropic": {"content": [dict(call, type="tool_use", input={})]},
                            "gemini": {"candidates": [{"content": {"parts": [{"functionCall": dict(call, args={})}]}}]},
                            "ollama": {"message": msg}, "chat_completions": {"choices": [{"message": msg}]}}[protocol]
                conv.receive(response)
                conv.results([(key, "list_files", "x"*4000)])
            last = conv.history[-4:]
            conv.trim_history(14000)
            self.assertEqual(conv.history[-4:], last, protocol)
            self.assertEqual(len(conv.history), 5, protocol)
            self.assertIn("goal", str(conv.history[0]))

    def test_extension_pin_digest_and_capability_ceiling(self):
        registry = ExtensionRegistry(["read", "list"])
        def manifest(version, permissions):
            data = dict(name="symbols", version=version, input_schema={"type": "object"},
                        permissions=permissions, timeout_seconds=2)
            return ExtensionManifest(**data, digest=fingerprint(data))
        registry.install(manifest("1", ["read"]))
        tree = SessionTree(extensions=registry)
        registry.install(manifest("2", ["read"]))
        self.assertEqual(tree.extensions["symbols"].version, "1")
        self.assertEqual(SessionTree(extensions=registry).extensions["symbols"].version, "2")
        with self.assertRaises(PermissionError):
            registry.install(manifest("3", ["read", "list"]))
        with self.assertRaises(ValueError):
            ExtensionManifest("x", "1", {"type": "object"}, [], 1, "wrong")


class HookTest(Case):
    def test_order_denial_unavailable_and_timeout(self):
        order = []
        checks = {k: (lambda name=k: order.append(name) or True) for k in PreToolUse.ORDER}
        PreToolUse(**checks)()
        self.assertEqual(order, ["scope", "permissions", "budget", "approval"])
        for invalid in (lambda: False, lambda: None, lambda: "allow", lambda: 1/0,
                        lambda: time.sleep(.2) or True):
            order.clear()
            with self.assertRaises(PermissionError):
                PreToolUse(timeout_seconds=.04, **{**checks, "permissions": invalid})()
            self.assertEqual(order, ["scope"])
        with self.assertRaises(PermissionError):
            PreToolUse()()

    def test_native_mutation_denied_before_execution(self):
        tools = WorkspaceTools(self.root, "implementation", self.store.root, DEFAULTS, None, ())
        tools.scope = ["ok"]
        events = []
        tools.trace = events.append
        for path in ("bad", "ok"):
            tools.approved = lambda: False
            with self.assertRaises(PermissionError):
                execute_tools(tools, [("id", "write_file", {"path": path, "content": "secret"})])
            self.assertFalse((self.root / path).exists())
            self.assertEqual(events[-1]["state"], "failed")
            self.assertNotIn("secret", str(events))

    def test_post_dedup_redaction_and_stop(self):
        pulses = []
        hook = PostToolUse(pulses.append)
        for state in ("failed", "completed"):
            hook("private-call", "read_file", state, .02, {"error": "private"})
        self.assertEqual(len(pulses), 1)
        self.assertNotIn("private", str(pulses))
        self.assertTrue(pulses[0]["output_ref"].startswith("sha256:"))
        broken = PostToolUse(Mock(side_effect=OSError))
        broken("x", "read_file", "completed", 0)
        self.assertTrue(broken.gap)
        stop = Stop()
        for value, args in [({}, {}), ({"summary": "ok"}, {"pending": ["write"]}),
                            ({"summary": "ok"}, {"required": ["test"]})]:
            with self.assertRaises(RuntimeError):
                stop(value, SCHEMAS["probe"], **args)
        self.assertEqual(stop({"summary": "ok"}, SCHEMAS["probe"], required=["x"], evidence=["x"]),
                         {"summary": "ok"})


class DelegationTest(Case):
    def task(self, role="reviewer", capabilities=("read",), budget=1):
        return Delegation("run", role, {"requirements": "task", "patch": "diff", "summary": "hidden",
                                        "acceptance": {"checks": [], "summary": "hidden"},
                                        "files": ["a"], "logs": "log", "tests": ["t"]},
                          capabilities, budget, time.monotonic()+5)

    def test_concurrency_budget_and_isolation(self):
        lock, active, peak = threading.Lock(), 0, 0
        barrier = threading.Barrier(2, timeout=2)
        def transport(role, data, caps, budget, cancel):
            nonlocal active, peak
            self.assertNotIn("hidden", str(data))
            self.assertEqual(set(data), {"requirements", "patch", "acceptance"})
            with lock:
                active += 1
                peak = max(active, peak)
            barrier.wait()
            with lock:
                active -= 1
            return dict(conclusion="done", evidence_refs=["a"], uncertainties=[], usage=1, extra="discard")
        runner = DelegationRunner("run", 4, transport)
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            answers = list(pool.map(runner.run, [self.task() for _ in range(4)]))
        self.assertEqual(peak, 2)
        self.assertEqual(set(answers[0]), {"conclusion", "evidence_refs", "uncertainties", "usage"})
        with self.assertRaises(ValueError):
            runner.run(self.task())

    def test_snapshot_frozen_before_scheduling_and_expired_jobs_cost_nothing(self):
        task = self.task()
        task.snapshot["patch"] = "late"
        transport = Mock(return_value=dict(conclusion="ok", evidence_refs=[], uncertainties=[], usage=1))
        runner = DelegationRunner("run", 1, transport)
        expired = Delegation("run", "explorer", {"files": []}, ("read",), 1, 0)
        with self.assertRaises(Cancelled):
            runner.run(expired)
        transport.assert_not_called()
        runner.run(task)
        self.assertEqual(transport.call_args.args[1]["patch"], "diff")
        self.assertEqual(runner.remaining, 0)

    def test_parent_cancellation_depth_and_native_agent_boundary(self):
        agent = CodexAgent(self.store)
        runner = agent.delegation_runner("p", "run", DEFAULTS, 3)
        with self.assertRaises(PermissionError):
            runner.run(self.task(), depth=2)
        with self.assertRaises(PermissionError):
            runner.run(self.task(capabilities=("write",)))
        def invoke(role, prompt, workspace, *args):
            self.assertEqual(role, "delegation")
            self.assertFalse(list(Path(workspace).iterdir()))
            self.assertNotIn("hidden", prompt)
            with self.assertRaises(PermissionError):
                runner.run(self.task())
            return dict(conclusion="result", evidence_refs=[], uncertainties=[])
        with patch.object(agent, "invoke", side_effect=invoke):
            for role in ("explorer", "diagnostician", "reviewer"):
                self.assertEqual(runner.run(self.task(role))["usage"], 1)
        runner.cancel()
        with self.assertRaises(Cancelled):
            runner.run(self.task())


class LeaseTest(Case):
    def test_private_git_metadata_restart_and_cleanup_receipt(self):
        source = fixture(self.root / "source")
        before = git(source, "worktree", "list", "--porcelain")
        lease = WorktreeLease.create(self.store, source)
        self.assertEqual(git(lease.path, "rev-parse", "HEAD"), git(source, "rev-parse", "HEAD"))
        self.assertEqual(git(source, "worktree", "list", "--porcelain"), before)
        self.assertTrue(isolated_workspace(self.store, "r", lease.path))
        self.assertFalse(isolated_workspace(self.store, "r", source))
        (lease.path / "calculator.py").write_text("private")
        self.store.execute("UPDATE worktree_leases SET expires=0")
        self.store.close()
        reopened = Store(self.root / "state")
        self.addCleanup(reopened.close)
        runtime = Runtime(reopened)
        self.addCleanup(runtime.close)
        runtime.configure({"updates": {"mode": "manual"}})
        runtime.start(paused=True)
        self.assertFalse(lease.path.exists())
        self.assertEqual(WorktreeLease.recover(reopened), [])
        self.assertTrue(json.loads(reopened.one("SELECT cleanup_json FROM worktree_leases")["cleanup_json"])["removed"])
        self.assertEqual(git(source, "status", "--porcelain"), "")

    def test_cleanup_refuses_redirected_path(self):
        source = fixture(self.root / "source")
        lease = WorktreeLease.create(self.store, source)
        self.store.execute("UPDATE worktree_leases SET path=?,expires=0", (str(source),))
        self.assertEqual(WorktreeLease.recover(self.store), [])
        self.assertTrue(source.is_dir())
        self.assertTrue(lease.path.is_dir())


class PrintEngineTest(Case):
    def setUp(self):
        super().setUp()
        self.agent = CodexAgent(self.store)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        for name, mock in [
                ("env", patch.dict(os.environ, {CLAUDE_TOKEN: "private-oauth", PI_TOKEN: "private-pi"})),
                ("locate", patch("adaptive_rsi.model_center._cli_path", side_effect=lambda b, p: "/trusted/"+b)),
                ("platform", patch("platform.system", return_value="Darwin")),
                ("worker", patch("adaptive_rsi.process.Sandbox.worker", side_effect=lambda argv, *a, **k: argv)),
                ("execute", patch("adaptive_rsi.cli_worker.run_process")),
                ("native", patch("adaptive_rsi.native.NativeAgent.invoke", side_effect=AssertionError))]:
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def invoke(self, provider="pi", write=False, fallback=None, cancel=None):
        role = "implementation" if write else "analysis"
        route = {"provider": provider, "model": "claude-sonnet-4-6", "effort": "default", "fallback": fallback}
        config = validate({"models": {role: route}, "cli_writes": {provider: write}})
        return self.agent.invoke(role, "prompt", self.workspace, "p", "r", config, cancel)

    def response(self, text):
        return {"stdout": text, "exit_code": 0, "stderr": "", "error": None}

    def probe(self):
        return self.response(" ".join((*FLAGS, "--print --tools --allowedTools --disallowedTools",
                                       "--permission-mode --strict-mcp-config")))

    def test_pi_read_only_discovery_accounting_and_format(self):
        with patch("adaptive_rsi.model_center._local_catalog", return_value=None):
            found = discover(self.store, DEFAULTS)
        pi = next(item for item in found["items"] if item["id"] == "pi")
        self.assertEqual(pi["provider"], "pi")
        self.assertTrue(pi["execution_ready"])
        self.assertEqual(pi["capabilities"]["event_granularity"], "session_only")
        self.assertTrue(list_models("pi")["models"])
        self.assertNotIn("private-pi", str(found))
        self.execute.return_value = self.response('{"findings":[]}')
        self.assertEqual(self.invoke(), {"findings": []})
        argv = self.execute.call_args.args[0]
        self.assertIn("--print", argv)
        self.assertIn("--no-extensions", argv)
        self.assertNotIn("prompt", argv)
        self.assertEqual(argv[argv.index("--tools")+1], "read,grep,find,ls")
        self.assertTrue(self.worker.call_args.kwargs["read_only"])
        self.assertNotIn(CLAUDE_TOKEN, self.execute.call_args.kwargs["env"])
        self.assertEqual(self.store.one("SELECT unit,usage_known FROM calls"), {"unit": "pi_session", "usage_known": 0})
        self.execute.return_value = self.response('{"findings":[1]}')
        with self.assertRaises(ModelFailure):
            self.invoke()
        self.native.assert_not_called()

    def test_write_admission_requires_flag_and_proven_snapshot_and_tools(self):
        for provider in ("claude_code", "pi"):
            with self.assertRaises(EngineError):
                engine_for(provider).require_role("implementer")
            with self.assertRaises(EngineError):
                self.invoke(provider, True)
        self.execute.assert_not_called()
        self.workspace = WorktreeLease.create(self.store, fixture(self.root / "repo")).path
        self.execute.return_value = self.response("--tools")
        for provider in ("claude_code", "pi"):
            with self.assertRaisesRegex(EngineError, "write_not_enabled"):
                self.invoke(provider, True)
        self.assertFalse(self.store.query("SELECT * FROM calls"))
        for provider in ("claude_code", "pi"):
            data = {"summary": "ok"}
            self.execute.side_effect = [self.probe(), self.response(json.dumps(
                data if provider == "pi" else {"type": "result", "structured_output": data}))]
            self.assertEqual(self.invoke(provider, True), data)
            argv = self.execute.call_args.args[0]
            self.assertIn("edit", argv[argv.index("--tools")+1].lower())
            self.assertNotIn("bash", argv[argv.index("--tools")+1].lower())
            self.assertFalse(self.worker.call_args.kwargs["read_only"])
            self.assertEqual(engine_for(provider).events, "session_only")

    def test_pi_invalid_fallback_and_cancelled_output(self):
        bad = {"provider": "pi", "model": "fixture", "effort": "default"}
        with self.assertRaisesRegex(ValueError, "write_not_enabled"):
            validate({"models": {"implementation": {**DEFAULTS["models"]["implementation"], "fallback": bad}}})
        self.execute.side_effect = Cancelled("cancel", self.response("private-pi"))
        with self.assertRaises(Cancelled) as error:
            self.invoke()
        self.assertNotIn("private-pi", str(error.exception.result))
        self.assertEqual(self.store.one("SELECT state FROM calls")["state"], "failed")
        self.native.assert_not_called()

    def test_cancel_timeout_and_no_fallback_after_write(self):
        with self.assertRaises(Cancelled):
            self.invoke(cancel=lambda: True)
        self.execute.assert_not_called()
        self.workspace = WorktreeLease.create(self.store, fixture(self.root / "repo")).path
        def execute(argv, *a, **kw):
            if "--help" in argv:
                return self.probe()
            (self.workspace / "calculator.py").write_text("partial")
            return {"error": "Command timed out", "exit_code": -1, "stdout": "", "stderr": ""}
        self.execute.side_effect = execute
        with patch.object(self.agent, "_invoke_codex") as fallback, self.assertRaises(ModelFailure) as problem:
            self.invoke("pi", True, DEFAULTS["models"]["implementation"])
        self.assertEqual(problem.exception.code, "timeout")
        fallback.assert_not_called()
        self.native.assert_not_called()
