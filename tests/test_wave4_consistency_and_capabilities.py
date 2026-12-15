"""Concurrency checks on a real SQLite WAL and authenticated HTTP connections."""
import json
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from adaptive_rsi import candidate_artifacts
from adaptive_rsi.graph_engine import ExecutionGraph
from adaptive_rsi.store import _install_notifications
from tests import test_discovery_and_sse as http
from tests import test_wave4_desktop_workflows as desktop


class ConsistencyTest(unittest.TestCase):
    # Each request opens an independent authenticated connection to this server.
    setUp = desktop.DesktopWorkflows.setUp
    request = http.ServerTest.request
    frame = http.ServerTest.frame
    read = desktop.DesktopWorkflows.read
    goal = desktop.DesktopWorkflows.goal
    candidate = desktop.DesktopWorkflows.candidate

    def task(self, task):
        return self.read("task" + self.query + "&id=" + task)

    def event(self, stream, kind):
        frame = self.frame(stream)
        self.assertIn("event: update", frame)
        event = json.loads(frame.split("data: ")[1])
        self.assertEqual((event["project"], event["kind"]), (self.project, kind))
        self.assertNotIn("private", frame)
        return event

    def test_project_stream_queue_global_models_and_reconnect(self):
        path = "/api/events/stream" + self.query
        stream = self.request(path)
        self.assertIn("event: snapshot", self.frame(stream))
        self.assertTrue(self.runtime.project(self.project)["paused"])
        task = self.read("goal", {"text": "private", "project": self.project})["id"]
        first = self.event(stream, "task")
        self.assertEqual(first["status"], "queued")
        self.store.event("config", "private", "another-project")
        self.store.execute("UPDATE tasks SET urgency=2,priority=55,available=5 WHERE id=?", (task,))
        self.assertEqual(self.event(stream, "task")["status"], "queued")
        self.store.execute("UPDATE tasks SET state='blocked' WHERE id=?", (task,))
        blocked = self.event(stream, "task")
        self.assertGreater(blocked["seq"], first["seq"])
        models = self.runtime.config()["models"]
        models["analysis"].update(provider="ollama", model="mini", effort="default")
        self.read("config", {"values": {"models": models}, "revision": 0})
        config = self.event(stream, "config")
        stream.close()
        self.runtime.model_center._save_directory("model-center:global:fixture", {"id": "fixture"},
                                                  None, {"models": [{"id": "private"}]})
        resumed = self.request(path, **{"Last-Event-ID": str(config["seq"])})
        self.assertIn("event: snapshot", self.frame(resumed))
        directory = self.event(resumed, "models")
        self.store.execute("DELETE FROM tasks WHERE id=?", (task,))
        removed = self.event(resumed, "task")
        self.assertEqual(removed["status"], "removed")
        self.assertGreater(removed["seq"], directory["seq"])
        state = self.read("state" + self.query + "&sections=core&desktop=1")
        cursor = self.read("events" + self.query + "&cursor=1")
        self.assertEqual(cursor, state["event_cursor"])
        self.assertEqual(cursor["project_seq"], removed["seq"])
        self.assertEqual(cursor["global_config_revision"], 1)
        self.assertEqual(state["config"]["models"]["analysis"]["model"], "mini")

    def test_task_notifications_rollback_noop_and_legacy_install(self):
        task = self.goal()
        before = self.store.event_bounds()
        with self.store.connect() as db:
            _install_notifications(db)
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE tasks SET state=state WHERE id=?", (task,))
            self.assertEqual(db.execute("SELECT max(seq) FROM events").fetchone()[0], before["latest"])
            db.execute("UPDATE tasks SET available=40 WHERE id=?", (task,))
            self.assertEqual(db.execute("SELECT max(seq) FROM events").fetchone()[0], before["latest"] + 1)
            self.assertEqual(self.store.event_bounds(), before)
            db.rollback()
        self.assertEqual(self.store.event_bounds(), before)
        legacy = sqlite3.connect(":memory:")
        self.addCleanup(legacy.close)
        legacy.executescript("""
            CREATE TABLE events(project,run,kind,message,data,created);
            CREATE TABLE projects(id);
            CREATE TABLE tasks(project,state);
            INSERT INTO projects VALUES ('p');
        """)
        for _ in range(2):
            _install_notifications(legacy)
        legacy.executescript("INSERT INTO tasks VALUES ('p','queued'); UPDATE tasks SET state='blocked'; DELETE FROM tasks;")
        self.assertEqual(legacy.execute("SELECT kind FROM events").fetchall(), [("task",)] * 3)

    @staticmethod
    def version(row):
        return {key: row[key] for key in ("expected_run_id", "task_revision")}

    def conflict(self, path, payload):
        response = self.request("/api/" + path, payload)
        self.assertEqual((response.status, json.load(response).get("error_code")), (409, "task_revision_conflict"))

    def test_two_clients_cannot_revise_or_retry_over_a_new_attempt(self):
        task = self.goal()
        self.read("pause", {"project": self.project, "paused": False})
        first = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(first["id"], "failed", {}, True)
        old = self.version(self.read("run?desktop=1&id=" + first["id"]))
        self.assertEqual(self.version(self.task(task)), old)
        # Client B requeues through HTTP, then the scheduler claims it.
        retry = {"task": task, **old, "request_id": "client-b"}
        receipt = self.read("retry", retry)
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.assertNotEqual(run["id"], first["id"])
        for version in (old, {"expected_run_id": first["id"]}, {"task_revision": old["task_revision"]}):
            self.conflict("task/revise", {"task": task, "supplement": "stale", **version})
            self.conflict("retry", {"task": task, **version})
        self.assertFalse(self.store.setting("revision-pending:" + run["id"]))
        self.assertTrue(self.store.transition(run["id"], "awaiting_approval", {}, True))
        self.conflict("task/revise", {"task": task, "supplement": "stale", **old})
        self.assertEqual(self.read("retry", retry), receipt)
        self.assertEqual(self.task(task)["state"], "awaiting_approval")
        self.assertEqual(self.read("run?id=" + run["id"])["state"], "awaiting_approval")
        self.assertEqual(self.store.query("SELECT * FROM task_revisions"), [])
        self.assertEqual(len(self.store.query("SELECT * FROM events WHERE kind='manual_retry'")), 1)

    def test_parallel_http_revisions_and_replay_before_version_check(self):
        task = self.goal()
        version = self.version(self.task(task))
        self.assertEqual(version["expected_run_id"], "")
        barrier = threading.Barrier(2)
        def submit(client):
            body = {"task": task, "request_id": client, "supplement": client, **version}
            barrier.wait(timeout=3)
            response = self.request("/api/task/revise", body)
            return response.status, body, json.load(response)
        with ThreadPoolExecutor(max_workers=2) as pool:
            success, conflict = sorted(pool.map(submit, ["one", "two"]))
        self.assertEqual((success[0], conflict[0], conflict[2]["error_code"]), (200, 409, "task_revision_conflict"))
        self.assertEqual(self.read("task/revise", success[1]), success[2])
        self.assertEqual(len(self.task(task)["revisions"]), 1)
        fresh = self.version(self.task(task))
        self.store.execute("UPDATE tasks SET priority=priority+1 WHERE id=?", (task,))
        self.conflict("task/revise", {"task": task, "supplement": "stale", **fresh})
        for key in version:
            for invalid in (None, [], True):
                self.assertEqual(self.request("/api/retry", {"task": task, key: invalid}).status, 400)

    def test_run_uses_one_snapshot_even_for_interrupts_and_settlement(self):
        task = self.candidate()
        graph = ExecutionGraph(self.store, "sample", self.project)
        graph.interrupt("delivery_auth", "approval")
        before = self.read("run?id=sample&desktop=1&tools=1")
        self.assertEqual(len(before["graph_interrupts"]), 1)
        original = candidate_artifacts.snapshot
        def interleave(runtime, run):
            candidate = original(runtime, run)
            # Commit from another connection after the handler has pinned its read.
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE tasks SET state='failed',body='new' WHERE id=?", (task,))
                db.execute("UPDATE runs SET state='failed',result='{}' WHERE id='sample'")
                db.execute("UPDATE graph_interrupts SET status='expired'")
                db.execute("INSERT INTO stages(run,stage,data,created) VALUES ('sample','review','{}',1)")
                db.execute("INSERT INTO phase_times(run,phase,started) VALUES ('sample','review',1)")
                db.execute("INSERT INTO calls(id,project,run,role,state) VALUES ('call',?,'sample','review','failed')",
                           (self.project,))
                db.execute("INSERT INTO call_settlements(call_id,project,task,run,role,request_outcome,"
                           "retry_may_duplicate,created) VALUES ('call',?,?,'sample','review','unknown',1,1)",
                           (self.project, task))
                self.store.event("native_tool", "private", self.project, "sample", db=db)
            return candidate
        with patch.object(candidate_artifacts, "snapshot", side_effect=interleave):
            during = self.read("run?id=sample&desktop=1&tools=1")
        after = self.read("run?id=sample&desktop=1&tools=1")
        for key in ("state", "task_status", "task_revision", "candidate_review", "delivery_record", "settlement",
                    "stages", "phases", "calls", "tools", "graph_interrupts", "evidence_summary"):
            self.assertEqual(before[key], during[key], key)
            self.assertNotEqual(during[key], after[key], key)

    def test_capabilities_are_explicit(self):
        contract = self.read("contract")["descriptor"]
        self.assertLessEqual({"desktop-queue", "single-goal", "candidate-review-version", "settlement-reconcile",
                              "event-cursor", "task-revisions", "project-preview"}, set(contract["capabilities"]))
        self.assertIn("task_revision_conflict", contract["errors"])
        self.assertEqual(contract["capabilities"], self.read("health")["capabilities"])
