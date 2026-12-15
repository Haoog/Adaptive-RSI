"""Authenticated desktop workflows with temporary Git, SQLite and a local HTTP server."""
import base64
from concurrent.futures import Future
import json
import time
import unittest
from unittest.mock import patch

from adaptive_rsi.config import fingerprint
from adaptive_rsi.store import encode
from tests import test_discovery_and_sse as http
from tests.test_runtime import fixture


class DesktopWorkflows(unittest.TestCase):
    request = http.ServerTest.request

    def setUp(self):
        http.ServerTest.setUp(self)
        self.project = self.runtime.add_project(fixture(self.root / "repo"))
        self.query = "?project=" + self.project

    def read(self, path, body=None):
        response = self.request("/api/" + path, body)
        data = json.load(response)
        self.assertEqual(response.status, 200, data)
        return data

    def goal(self, **fields):
        return self.read("goal", {"project": self.project, "text": "one goal", **fields})["id"]

    def test_readiness_and_empty_queue_are_read_only(self):
        with patch.object(self.runtime.agent, "invoke") as invoke:
            report = self.read("readiness" + self.query + "&desktop=1")
            self.assertTrue(report["repository"])
            self.assertIn("checks", report)
            self.assertEqual(len(report["model_evidence"]), 3)
            self.assertEqual(self.read("desktop/queue" + self.query)["tasks"], [])
            invoke.assert_not_called()
        self.assertTrue(self.runtime.project(self.project)["paused"])

    def test_single_goal_claim_is_scoped_consumed_and_still_stoppable(self):
        other = self.goal()
        self.store.execute("UPDATE tasks SET urgency=9 WHERE id=?", (other,))
        task = self.goal(run_once=True, request_id="receipt")
        tasks = {r["id"]: r for r in self.read("desktop/queue" + self.query)["tasks"]}
        self.assertEqual(tasks[other]["reasons"], ["paused"])
        self.assertTrue(tasks[task]["run_once"])
        self.assertIsNone(self.store.claim(self.project, self.runtime.config(self.project)))
        future = Future()
        future.set_result(None)
        with patch.object(self.runtime.pool, "submit", return_value=future) as submit:
            self.runtime.dispatch([])
            run = submit.call_args.args[1]
            self.assertEqual(run["task"], task)
            self.assertFalse(self.runtime.is_cancelled(run))
            self.assertTrue(self.runtime.project(self.project)["paused"])
            self.runtime.pause(self.project, True)
            self.assertTrue(self.runtime.is_cancelled(run))
            self.store.transition(run["id"], "interrupted", {}, True, task_fields={"state": "queued"})
            self.assertEqual(self.goal(run_once=True, request_id="receipt"), task)
            self.runtime.dispatch([])
            submit.assert_called_once()
        self.assertEqual(self.store.query("SELECT * FROM schedules WHERE project=?", (self.project,)), [])

    def test_single_worker_reaches_candidate_without_inspecting_or_resuming(self):
        unrelated = self.goal()
        target = self.goal(run_once=True)
        outcome = {"decision": "pass", "summary": "synthetic candidate", "evaluation": {"decision": "pass"},
                   "review": {"decision": "pass"}, "patch_hash": "fixture"}
        with patch.object(self.runtime, "execute_candidate", return_value=outcome) as pipeline, \
                patch.object(self.runtime, "reassess_deferred") as reassess, \
                patch.object(self.runtime, "drain_postprocess"):
            self.runtime.dispatch([])
            self.assertEqual(len(self.runtime.futures), 1)
            next(iter(self.runtime.futures)).result(timeout=10)
            pipeline.assert_called_once()
            reassess.assert_not_called()
        runs = self.read("task-runs" + self.query + "&task=" + target)["runs"]
        self.assertEqual([run["state"] for run in runs], ["awaiting_approval"])
        self.assertTrue(self.read("run?desktop=1&id=" + runs[0]["id"])["delivery_record"]["revision"])
        self.assertTrue(self.runtime.project(self.project)["paused"])
        self.assertEqual(self.read("task-runs" + self.query + "&task=" + unrelated)["runs"], [])

    def test_single_goal_rechecks_dependency_pause_and_modified_task(self):
        parent = self.goal()
        task = self.goal(run_once=True)
        self.store.execute("INSERT INTO task_dependencies(task,dependency) VALUES (?,?)", (task, parent))
        with patch.object(self.runtime.pool, "submit") as submit:
            self.runtime.dispatch([])
            self.store.execute("DELETE FROM task_dependencies WHERE task=?", (task,))
            self.runtime.revise_task(task, "Changed after the grant")
            self.runtime.dispatch([])
            self.goal(run_once=True)
            self.runtime.pause(self.project, True)
            self.runtime.dispatch([])
            submit.assert_not_called()

    def test_continuous_is_explicit_and_receipt_does_not_resume_twice(self):
        task = self.goal(run_once=False, request_id="start")
        self.assertFalse(self.runtime.project(self.project)["paused"])
        self.runtime.pause(self.project, True)
        self.assertEqual(task, self.goal(run_once=False, request_id="start"))
        self.assertTrue(self.runtime.project(self.project)["paused"])
        for value in (True, "true", 1):
            self.assertEqual(self.request("/api/goal", {"text": "one goal", "project": self.project,
                                                       "run_once": value, "request_id": "start"}).status, 400)

    def test_full_queue_and_inbox_pages(self):
        for i in range(205):
            self.runtime.goal(self.project, str(i))
        first = self.read("desktop/queue" + self.query)
        self.assertTrue(first["has_more"])
        second = self.read("desktop/queue" + self.query + "&offset=200")
        self.assertEqual(len({r["id"] for r in first["tasks"] + second["tasks"]}), 205)
        self.store.execute("UPDATE tasks SET state='blocked'")
        summary = self.read("observatory/summary" + self.query)
        self.assertEqual(summary["priority_counts"]["blocked"], 205)
        page = self.read("observatory/inbox" + self.query + "&offset=25")["priorities"]
        self.assertEqual(len(page), 25)
        self.assertFalse({r["id"] for r in summary["priorities"]} & {r["id"] for r in page})

    def candidate(self):
        task = self.goal()
        self.store.execute("UPDATE tasks SET state='awaiting_approval' WHERE id=?", (task,))
        self.store.execute("INSERT INTO runs(id,task,project,state,started,ended,config,result) "
                           "VALUES ('sample',?,?,'awaiting_approval',?,?,?,?)",
                           (task, self.project, time.time(), time.time(), encode(self.runtime.config()),
                            encode({"patch_hash": "hash", "evaluation": {"decision": "pass"},
                                    "review": {"decision": "pass"}})))
        return task

    def test_diff_files_preview_download_and_stale_approval(self):
        task = self.candidate()
        path = self.store.root / "runs" / "sample" / "candidate.patch"
        path.parent.mkdir(parents=True)
        def seal(patch):
            path.write_text(patch + "\n")
            self.store.execute("UPDATE runs SET result=? WHERE id='sample'", (encode({
                "patch_hash": fingerprint(patch), "evaluation": {"decision": "pass", "checks": {"candidate": [{"passed": True}]}},
                "review": {"decision": "pass"}}),))
            return "&revision=" + self.read("run?id=sample")["candidate_review"]["revision"]

        version = seal("x" * 2099999)
        path.unlink()
        self.assertIn("no artifacts", json.load(self.request("/api/diff-files?id=sample" + version))["error"])
        path.write_bytes(b"x" * 2099999 + b"\n")
        self.assertEqual(json.load(self.request("/api/patch?id=sample" + version))["error_code"], "patch_too_large")
        chunk = self.read("patch?id=sample&offset=2097152" + version)
        self.assertEqual(base64.b64decode(chunk["data"]), b"x" * (2099999 - 2097152) + b"\n")
        version = seal("diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n--- literal\n+++ literal")
        self.assertEqual(self.read("diff-files?id=sample" + version),
                         [{"path": "a", "line": 1, "additions": 1, "deletions": 1}])
        run = self.read("run?id=sample&desktop=1&tools=1")
        self.assertEqual(run["learning_trace"], {"events": {}, "drafts": [], "discovered": 0})
        revision = run["delivery_record"]["revision"]
        self.store.execute("UPDATE tasks SET body='changed' WHERE id=?", (task,))
        self.assertEqual(self.request("/api/deliver", {"run": "sample", "revision": revision}).status, 409)
        self.assertFalse(self.store.one("SELECT 1 FROM tasks WHERE source='system_publish'"))
        fresh = self.read("run?id=sample&desktop=1")["delivery_record"]["revision"]
        self.assertNotEqual(fresh, revision)
        self.assertTrue(self.read("deliver", {"run": "sample", "revision": fresh})["id"])

    def test_only_live_production_stops_and_observed_routes_are_counted(self):
        from adaptive_rsi.knowledge import _record, event
        self.candidate()
        with self.store.connect() as db:
            fact = _record(db, self.project, "maintenance_rule", "rule", "content",
                           branch="main", scope={}, provenance={"run_id": "sample"}, validity={})
            for source in ("simulation", "production"):
                event(db, self.project, fact, "prevented_regression", {"source": source}, run_id="sample")
            event(db, self.project, fact, "hit", {}, run_id="sample")
            db.execute("INSERT INTO calls(id,project,run,role,provider,model,effort,state,created) "
                       "VALUES ('call',?,'sample','review','pi','test','default','completed',1)", (self.project,))
        data = self.read("run?id=sample&desktop=1")
        self.assertEqual(data["calls"][0]["protocol"], "pi")
        trace = data["learning_trace"]
        self.assertEqual(trace["discovered"], 1)
        self.assertEqual(trace["events"], {"recorded": 1, "confirmed": 1, "hit": 1, "prevented_regression": 1})

    def test_tools_and_drafts_remain_run_scoped(self):
        self.candidate()
        from adaptive_rsi.learning import _draft
        with self.store.connect() as db:
            for name in ("sample", "other"):
                _draft(db, self.project, "main", "a"*40, ["a.py"], "correctness_fix", name, "", "", {"run_id": name})
            db.executemany("INSERT INTO events(project,run,kind,message,data,created) VALUES "
                           "(?,'sample','native_tool','private','{}',?)", [(self.project, n) for n in range(513)])
        run = self.read("run?id=sample&desktop=1&tools=1")
        self.assertEqual(len(run["learning_trace"]["drafts"]), 1)
        older = self.read("run-tools" + self.query + "&id=sample&before=" + str(run["tools"][0]["seq"]))
        self.assertEqual(len(older["tools"]), 1)
        self.assertNotIn("private", str(older))
        self.assertEqual(self.request("/api/run-tools?project=wrong&id=sample&before=10").status, 400)
