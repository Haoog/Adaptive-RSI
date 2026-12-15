"""Local, offline integration of dispatch, transport, durable holds and explicit authorization."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from adaptive_rsi.agent import CodexAgent
from adaptive_rsi.config import validate
from adaptive_rsi.engine_adapters import CLAUDE_TOKEN, PI_TOKEN
from adaptive_rsi.recovery import failure
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.settlement import CallSettlement
from adaptive_rsi.store import Store
from tests import test_discovery_and_sse as http
from tests.test_opencode_integration import version_fixture
from tests.test_runtime import CHECKS, fixture


class LocalModel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.received.append(payload["model"])
        mode = self.server.mode
        if mode == "disconnect":
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        plan = {"decision": mode, "reason": "local fixture", "scope": ["calculator.py", "tests"],
                "acceptance": ["Check addition"], "risk": "high", "value": {
                    "impact": "medium", "effort": "low", "confidence": "high", "benefit": "addition",
                    "cost": "one change", "inaction": "wrong sum", "evidence": ["calculator.py:2"]}}
        data = json.dumps({"choices": [{"message": {"role": "assistant", "tool_calls": [
            {"id": "one", "type": "function", "function": {"name": "finish", "arguments": json.dumps(plan)}}]}}],
            "usage": {"total_tokens": 7}}).encode()
        self.send_response(429 if mode == "reject" else 200)
        self.send_header("x-request-id", "local-123")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        if mode == "ready":
            self.server.mode = "disconnect"


class SettlementTest(unittest.TestCase):
    request = http.ServerTest.request

    def setUp(self):
        http.ServerTest.setUp(self)
        self.project = self.runtime.add_project(fixture(self.root / "repo"))
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
        self.model.received, self.model.mode = [], "disconnect"
        self.addCleanup(self.model.server_close)
        self.addCleanup(self.model.shutdown)
        threading.Thread(target=self.model.serve_forever, args=(.01,), daemon=True).start()
        provider = {"id": "gateway", "name": "Local", "protocol": "chat_completions", "env_key": "",
                    "base_url": "http://127.0.0.1:" + str(self.model.server_port)}
        route = {"provider": "gateway", "model": "first", "effort": "default"}
        self.runtime.configure({"providers": [provider], "checks": CHECKS,
                                "sources": {"inspection": False, "issues": False},
                                "evolution": {"enabled": False},
                                "models": {role: {**route, "fallback": {**route, "model": "second"}}
                                           for role in ("planning", "implementation", "review")}}, self.project)
        self.config = self.runtime.config(self.project)

    def post(self, body, status=200, path="task/settlement/resolve", **headers):
        response = self.request("/api/" + path, body, **headers)
        data = json.load(response)
        self.assertEqual(response.status, status, data)
        return data

    def ticks(self, count=3):
        for _ in range(count):
            self.runtime.dispatch([(self.runtime.project(self.project), self.config)])
            for future in list(self.runtime.futures):
                future.result(timeout=20)
                self.runtime.futures.discard(future)
                self.runtime._future_runs.pop(future, None)

    def task(self, task):
        return self.store.one("SELECT * FROM tasks WHERE id=?", (task,))

    def restart(self):
        root = self.store.root
        self.runtime.close()
        self.store = Store(root)
        self.runtime = Runtime(self.store)
        self.addCleanup(self.runtime.close)
        self.server.runtime = self.runtime
        self.store.recover()

    def resolution(self, task, call, **fields):
        row = self.store.one("SELECT * FROM call_settlements WHERE call_id=?", (call,))
        return {"task": task, "expected_run_id": row["run"], "call_id": call, "reason": "Local receipt checked",
                "resolution": "confirmed_not_executed", "request_id": str(uuid.uuid4()), "run_once": False, **fields}

    def test_real_disconnect_stays_blocked_until_all_receipts_are_reconciled(self):
        task = self.runtime.goal(self.project, "Check addition", run_once=False)
        self.ticks()
        self.assertEqual(self.model.received, ["first"], self.store.query("SELECT result FROM runs"))
        run = self.store.one("SELECT * FROM runs WHERE task=?", (task,))
        problem = json.loads(run["result"])["failure"]
        self.assertEqual(problem["code"], "settlement_unknown")
        self.assertEqual((self.task(task)["state"], self.task(task)["infra_retries"]), ("blocked", 0))
        call = problem["call_id"]
        self.assertEqual(self.store.one("SELECT remote_attempt FROM calls WHERE id=?", (call,))["remote_attempt"], 1)
        self.assertFalse(self.store.query("SELECT * FROM events WHERE kind IN ('fallback','infrastructure_retry')"))
        # A stale writer or automatic wake cannot bypass the final claim transaction.
        self.store.execute("UPDATE tasks SET state='queued',available=0 WHERE id=?", (task,))
        self.assertIsNone(self.store.claim(self.project, self.config))
        self.ticks()
        self.restart()
        self.runtime.configure({"updates": {"mode": "manual"}})
        self.runtime.start()
        for _ in range(3):
            self.runtime.wake.set()
            deadline = time.monotonic() + 5
            while self.runtime.wake.is_set() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertFalse(self.runtime.wake.is_set())
        self.assertEqual(self.task(task)["state"], "blocked")
        self.assertEqual(self.model.received, ["first"])
        self.restart()
        self.runtime.pause(self.project, True)
        for options in ({}, {"run_once": True}, {"force": True}):
            self.assertEqual(self.post({"task": task, **options}, 409, "retry")["error_code"], "settlement_unknown")
        row = self.task(task)
        self.assertIsNone(self.store.claim(self.project, self.config, single_goal=(task, row["updated"])))
        body = self.resolution(task, call, run_once=True)
        self.post(body, 403, **{"X-RSI-CSRF": ""})
        self.post(body, 403, Origin="https://invalid.example")
        self.post({**body, "reason": "  "}, 400)
        self.post({**body, "request_id": "bad"}, 400)
        self.post({**body, "expected_run_id": "stale"}, 409)
        other = self.runtime.goal(self.project, "Unrelated")
        self.post({**body, "task": other}, 409)
        self.store.execute("INSERT INTO calls(id,project,run,role,state,remote_attempt,created) "
                           "VALUES ('another',?,?,'review','failed',1,?)", (self.project, run["id"], time.time()))
        CallSettlement(self.store, "another").start()
        query = "?project=" + self.project
        detail = json.load(self.request("/api/task" + query + "&id=" + task))
        self.assertEqual(detail["settlement"]["pending"], 2)
        self.assertTrue(detail["project_paused"])
        queue = json.load(self.request("/api/desktop/queue" + query))["tasks"]
        self.assertEqual(next(t for t in queue if t["id"] == task)["reasons"], ["settlement_unknown"])
        inbox = json.load(self.request("/api/observatory/inbox" + query))["priorities"]
        self.assertEqual(next(t for t in inbox if t["id"] == task)["settlement_code"], "settlement_unknown")
        view = json.load(self.request("/api/run?desktop=1&id=" + run["id"]))
        self.assertEqual(view["settlement"], detail["settlement"])
        first = self.post(body)
        self.assertEqual(first, self.post(body))
        self.post({**body, "reason": "different"}, 409)
        self.assertEqual((first["pending"], first["queued"], first["run_once"]), (1, False, False))
        self.ticks()
        self.assertEqual(self.task(task)["state"], "blocked")
        self.assertEqual(self.model.received, ["first"])
        last = self.resolution(task, "another", run_once=True, resolution="retry_authorized")
        receipt = self.post(last)
        self.assertTrue(receipt["queued"] and receipt["run_once"])
        self.assertEqual(receipt, self.post(last))
        self.assertEqual(self.task(task)["state"], "queued")
        self.model.mode = "obsolete"
        self.ticks()
        self.assertEqual(self.model.received, ["first", "first"])
        self.assertEqual(self.task(other)["state"], "queued")
        self.assertEqual(self.task(task)["state"], "obsolete")
        self.restart()
        self.assertEqual(receipt, self.post(last))
        self.assertFalse(self.runtime._single_goals.get(self.project))
        record = self.store.one("SELECT * FROM call_settlements WHERE call_id=?", (call,))
        self.assertEqual((record["request_outcome"], record["resolution"], record["resolution_reason"]),
                         ("unknown", "confirmed_not_executed", body["reason"]))
        self.assertTrue(record["resolved_at"] and record["resolved_by"])
        self.assertEqual(len(self.store.query("SELECT * FROM settlement_receipts")), 2)
        self.assertEqual(self.store.one("SELECT provider_request_id FROM call_settlements WHERE "
                                        "request_outcome='confirmed'")["provider_request_id"], "local-123")

    def test_crash_after_intent_and_executed_resolution_requires_takeover(self):
        task = self.runtime.goal(self.project, "Stop after intent")
        self.child(task, "intent")
        self.restart()
        self.assertEqual(self.task(task)["state"], "blocked")
        problem = json.loads(self.store.one("SELECT result FROM runs WHERE task=?", (task,))["result"])["failure"]
        self.assertEqual(problem["code"], "settlement_unknown")
        body = self.resolution(task, problem["call_id"], resolution="confirmed_executed", run_once=True)
        receipt = self.post(body)
        self.assertTrue(receipt["manual_takeover"])
        self.assertFalse(receipt["queued"] or receipt["run_once"])
        self.restart()
        self.assertEqual(self.post({"task": task, "run_once": True}, 409, "retry")["error_code"], "settlement_executed")
        self.ticks()
        self.assertFalse(self.model.received)

    def child(self, task, mode):
        # A separate interpreter owns the grant. Exit without cleanup or handing off a Runtime object.
        code = """
import os, sys
from pathlib import Path
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.store import Store
from adaptive_rsi.settlement import CallSettlement
root, project, task, mode = sys.argv[1:]
rt = Runtime(Store(Path(root)))
rt.retry(task, run_once=True)
if mode != 'grant':
    config = rt.config(project)
    run = rt.store.claim(project, config, single_goal=(task, rt._single_goals[project][task]))
    assert run['task'] == task
    if mode == 'intent':
        call = rt.store.reserve_call(project, run['id'], 'planning', config['models']['planning'], config)
        CallSettlement(rt.store, call).start()
os._exit(0)
"""
        subprocess.run([sys.executable, "-B", "-c", code, str(self.store.root), self.project, task, mode],
                       check=True, timeout=15)

    def test_real_pool_refusal_refunds_only_unstarted_grant_with_backoff(self):
        other = self.runtime.goal(self.project, "Do not admit")
        task = self.runtime.goal(self.project, "Check addition", run_once=True)
        self.runtime.pool.shutdown()
        with self.assertRaisesRegex(RuntimeError, "shutdown"):
            self.runtime.dispatch([])
        rejected = self.task(task)
        self.assertEqual((rejected["state"], rejected["attempts"]), ("queued", 0))
        self.assertGreater(rejected["available"], time.time())
        self.assertEqual(self.runtime._single_goals[self.project], {task: rejected["updated"]})
        self.runtime.pool = ThreadPoolExecutor(max_workers=1)
        self.ticks()
        self.assertFalse(self.model.received)
        self.store.execute("UPDATE tasks SET available=0 WHERE id=?", (task,))
        self.model.mode = "obsolete"
        self.ticks()
        self.assertEqual(self.model.received, ["first"])
        self.assertEqual((self.task(task)["state"], self.task(other)["state"]), ("obsolete", "queued"))
        self.assertTrue(self.runtime.project(self.project)["paused"])
        self.assertFalse(self.store.query("SELECT * FROM schedules"))

    def test_new_process_never_inherits_grant_or_resumes_other_work(self):
        other = self.runtime.goal(self.project, "Leave queued")
        scan = self.runtime.request(self.project, "light")
        task = self.runtime.goal(self.project, "Check addition")
        self.child(task, "grant")
        self.restart()
        self.ticks()
        self.assertFalse(self.model.received)
        self.child(task, "claim")
        self.restart()
        self.ticks()
        self.assertEqual(self.task(task)["state"], "interrupted")
        self.assertFalse(self.model.received)
        self.post({"task": scan, "run_once": True}, 400, "retry")
        self.post({"task": task, "run_once": "true"}, 400, "retry")
        self.post({"task": task, "run_once": True}, path="retry")
        self.model.mode = "obsolete"
        self.ticks()
        self.assertEqual(self.model.received, ["first"])
        self.assertEqual([self.task(i)["state"] for i in (other, scan, task)], ["queued", "queued", "obsolete"])
        self.assertTrue(self.runtime.project(self.project)["paused"])
        self.assertFalse(self.store.query("SELECT * FROM schedules"))

    def test_planning_checkpoint_survives_lost_acceptance_and_resume(self):
        self.model.mode = "ready"
        task = self.runtime.goal(self.project, "Fix addition", run_once=True)
        self.runtime.goal(self.project, "Other high priority task")
        self.ticks()
        self.assertEqual(self.model.received, ["first", "first"], self.store.query("SELECT result FROM runs"))
        hold = self.store.one("SELECT * FROM call_settlements WHERE resolution='pending'")
        self.assertEqual(hold["role"], "acceptance")
        self.restart()
        self.post(self.resolution(task, hold["call_id"], run_once=True))
        self.ticks()
        self.assertEqual([r["role"] for r in self.store.query("SELECT role FROM calls ORDER BY rowid")],
                         ["planning", "acceptance", "acceptance"])
        self.assertEqual(self.task(task)["state"], "blocked")

    def test_native_rejection_and_refused_connection_are_distinct(self):
        self.model.mode = "reject"
        route = self.config["models"]["planning"]
        from adaptive_rsi.native import NativeAgent
        provider = next(p for p in self.config["providers"] if p["id"] == "gateway")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            unused_port = sock.getsockname()[1]
        for outcome, url in (("rejected", provider["base_url"]), ("not_sent", "http://127.0.0.1:%s" % unused_port)):
            with self.assertRaises(RuntimeError) as error:
                NativeAgent(self.store).invoke("planning", "test", self.root, self.project, outcome,
                                               self.config, route, {**provider, "base_url": url}, lambda: False)
            receipt = failure(error.exception)
            self.assertEqual(receipt["request_outcome"], outcome)
            self.assertFalse(receipt["settlement_unknown"] or receipt["retry_may_duplicate"])
            record = self.store.one("SELECT * FROM call_settlements JOIN calls ON calls.id=call_id "
                                    "WHERE call_id=?", (receipt["call_id"],))
            self.assertEqual((record["resolution"], record["remote_attempt"]),
                             ("confirmed_not_executed", int(outcome == "rejected")))
            if outcome == "rejected":
                self.assertEqual(record["provider_request_id"], "local-123")
    def test_each_cli_persists_intent_before_invocation_and_blocks_timeout_fallback(self):
        workspace = self.root / "cli"
        workspace.mkdir()
        binary = version_fixture(self.root, "2.1.3")
        agent = CodexAgent(self.store)
        env = {CLAUDE_TOKEN: "local-claude-token", PI_TOKEN: "local-pi-token",
               "XDG_CONFIG_HOME": str(self.root / "config"), "XDG_DATA_HOME": str(self.root / "data"),
               "XDG_CACHE_HOME": str(self.root / "cache"), "HOME": str(self.root)}
        for backend, target, model in (("pi", "pi_agent.run_print", "sonnet"),
                                       ("claude_code", "claude_code.run_print", "sonnet"),
                                       ("openai", "agent.run_process", "test"),
                                       ("opencode", "opencode.run_cli", "local/model")):
            route = {"provider": backend, "model": model, "effort": "default"}
            config = validate({"models": {"analysis": {**route, "fallback": {**route, "model": model + "-b"}}}})

            def transport(*args, **kwargs):
                seen = self.store.one("SELECT s.*,c.remote_attempt FROM call_settlements s JOIN calls c "
                                      "ON c.id=s.call_id WHERE s.run=?", (backend,))
                self.assertEqual((seen["resolution"], seen["request_outcome"], seen["retry_may_duplicate"],
                                  seen["remote_attempt"]), ("pending", "unknown", 1, 1))
                return {"exit_code": -9, "error": "Command timed out", "error_kind": "timeout",
                        "stdout": "", "stderr": ""}

            with self.subTest(backend=backend), patch.dict(os.environ, env), patch("platform.system", return_value="Darwin"), \
                    patch("adaptive_rsi.model_center._cli_path", return_value=str(binary)), \
                    patch("shutil.which", return_value=str(binary)), \
                    patch("adaptive_rsi.agent.Sandbox.codex_permissions", return_value=[]), \
                    patch("adaptive_rsi." + target, side_effect=transport) as send, self.assertRaises(RuntimeError) as error:
                agent.invoke("analysis", "test", workspace, self.project, backend, config)
            self.assertEqual(send.call_count, 1)
            detail = failure(error.exception)
            self.assertEqual((detail["code"], detail["request_outcome"]), ("settlement_unknown", "unknown"))
            self.assertTrue(detail["settlement_unknown"] and detail["retry_may_duplicate"])
            self.assertEqual(self.store.one("SELECT resolution FROM call_settlements WHERE call_id=?",
                                            (detail["call_id"],))["resolution"], "pending")

    def test_failed_receipt_write_rolls_back_and_duplicate_cannot_regrant_after_restart(self):
        task = self.runtime.goal(self.project, "Check receipts", run_once=True)
        self.ticks()
        call = self.store.one("SELECT call_id FROM call_settlements")["call_id"]
        body = self.resolution(task, call, run_once=True)
        self.store.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON settlement_receipts "
                           "BEGIN SELECT RAISE(ABORT,'simulated failure'); END")
        self.post(body, 500)
        self.assertEqual(self.task(task)["state"], "blocked")
        self.assertEqual(self.store.one("SELECT resolution FROM call_settlements")["resolution"], "pending")
        self.assertFalse(self.runtime._single_goals.get(self.project))
        self.store.execute("DROP TRIGGER reject_receipt")
        receipt = self.post(body)
        self.assertTrue(receipt["run_once"])
        self.restart()
        self.assertEqual(self.post(body), receipt)
        self.ticks()
        self.assertFalse(self.runtime._single_goals)
        self.assertEqual(self.model.received, ["first"])

    def test_late_start_after_submit_error_is_fenced_and_revision_revokes_refund(self):
        task = self.runtime.goal(self.project, "Delayed thread", run_once=True)
        queued = []

        def reject(entry, run):
            queued.append((entry, run))
            raise RuntimeError("thread creation failed after enqueue")

        with patch.object(self.runtime.pool, "submit", side_effect=reject), self.assertRaises(RuntimeError):
            self.runtime.dispatch([])
        entry, run = queued[0]
        entry(run)
        self.assertFalse(self.model.received)
        self.runtime.revise_task(task, "New version")
        self.ticks()
        self.assertFalse(self.runtime._single_goals)
        self.assertFalse(self.model.received)

    def test_started_worker_never_refunded_even_if_submit_raises(self):
        task = self.runtime.goal(self.project, "Already running", run_once=True)
        self.model.mode = "obsolete"

        def late_failure(entry, run):
            entry(run)
            raise RuntimeError("failure after start")

        with patch.object(self.runtime.pool, "submit", side_effect=late_failure), self.assertRaises(RuntimeError):
            self.runtime.dispatch([])
        self.ticks()
        self.assertEqual(self.task(task)["state"], "obsolete")
        self.assertEqual(self.model.received, ["first"])
        self.assertFalse(self.runtime._single_goals)

    def test_explicit_cli_rejection_preflight_failure_and_success_are_not_ambiguous(self):
        config = validate({"models": {"analysis": {"provider": "pi", "model": "sonnet", "effort": "default"}}})
        with patch.dict(os.environ, {PI_TOKEN: "local-pi-token"}), patch("platform.system", return_value="Darwin"), \
                patch("adaptive_rsi.model_center._cli_path", return_value="/local/pi"):
            with patch("adaptive_rsi.process.Sandbox.worker", side_effect=RuntimeError("preflight refused")), \
                    self.assertRaisesRegex(RuntimeError, "preflight"):
                self.runtime.agent.invoke("analysis", "test", self.root, self.project, "preflight", config)
            with patch("adaptive_rsi.pi_agent.run_print", return_value={
                    "exit_code": 1, "error": None, "stdout": "", "stderr": "HTTP 429"}), self.assertRaises(RuntimeError):
                self.runtime.agent.invoke("analysis", "test", self.root, self.project, "rejected", config)
            with patch("adaptive_rsi.pi_agent.run_print", return_value={
                    "exit_code": 0, "error": None, "stdout": '{"findings":[]}', "stderr": ""}):
                self.runtime.agent.invoke("analysis", "test", self.root, self.project, "done", config)
        self.assertEqual([(s["request_outcome"], s["resolution"], s["remote_attempt"]) for s in self.store.query(
            "SELECT s.*,c.remote_attempt FROM call_settlements s JOIN calls c ON s.call_id=c.id ORDER BY c.rowid")],
            [("not_sent", "confirmed_not_executed", 0), ("rejected", "confirmed_not_executed", 1),
             ("confirmed", "confirmed_executed", 1)])

    def test_no_send_on_intent_failure_and_periodic_wake_cannot_requeue_pending_scan(self):
        self.store.execute("CREATE TRIGGER refuse_intent BEFORE INSERT ON call_settlements "
                           "BEGIN SELECT RAISE(ABORT,'cannot durably record request'); END")
        self.runtime.goal(self.project, "Intent failure", run_once=True)
        self.ticks()
        self.assertFalse(self.model.received)
        self.store.execute("DROP TRIGGER refuse_intent")
        task = self.runtime.request(self.project, "light")
        self.runtime.pause(self.project, False)
        run = self.store.claim(self.project, self.config)
        self.assertEqual(run["task"], task)
        call = self.store.reserve_call(self.project, run["id"], "analysis", self.config["models"]["analysis"], self.config)
        CallSettlement(self.store, call).start()
        self.store.recover()
        self.store.execute("UPDATE runs SET ended=1 WHERE id=?", (run["id"],))
        for automatic in (True, False):
            self.assertEqual(self.runtime.request(self.project, "light", automatic=automatic), task)
            self.assertEqual(self.task(task)["state"], "blocked")
        self.assertFalse(self.model.received)
