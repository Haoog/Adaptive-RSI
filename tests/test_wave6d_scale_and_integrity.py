"""SQLite journals, bounded evidence windows and repeatable desktop traversals."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from adaptive_rsi import maintenance, observatory, schema_migrations, storage_tools
from adaptive_rsi.graph_engine import ExecutionGraph
from adaptive_rsi.server import Server
from adaptive_rsi.session_tree import SessionTree
from adaptive_rsi.store import Store, encode
from tests import test_discovery_and_sse as http
from tests.test_observatory_and_shadow import Project


class Consolidation(Project):
    def setUp(self):
        super().setUp()
        self.store.execute("UPDATE projects SET paused=0")
        with self.store.connect() as db:
            db.executemany("INSERT INTO events(project,kind,created) VALUES (?,'stage',?)",
                           [(owner, i) for i in range(613) for owner in (self.project, None)])
            db.execute("DELETE FROM events WHERE created=35")
        self.total = self.store.one("SELECT count(*) n FROM events WHERE project=?", (self.project,))["n"]

    def test_multi_batch_counts_only_owned_surviving_events(self):
        project = self.runtime.project(self.project)
        self.assertEqual(observatory.summary(self.runtime, project)["backlog"], self.total)
        first = maintenance.run_sleep_consolidation(self.store, self.project, max_batches=2)
        self.assertEqual((first["events"], first["batches"], first["backlog"]), (400, 2, self.total - 400))
        self.store.event("test", "arrived after checkpoint", self.project)
        brief = observatory.summary(self.runtime, project)["sleep_consolidation"]
        self.assertEqual(brief["backlog"], self.total - 399)
        self.assertEqual(brief["summary"]["events"], 400)
        second = maintenance.run_sleep_consolidation(self.store, self.project)
        self.assertEqual((second["events"], second["batches"], second["backlog"]), (self.total - 399, 2, 0))
        self.assertEqual(maintenance.run_sleep_consolidation(self.store, self.project)["status"], "idle")

    def test_deadline_stops_after_durable_prefix_and_releases_writer(self):
        def clock():
            return 2 if self.store.one("SELECT 1 FROM sleep_consolidation_cursor") else 0

        with patch.object(maintenance, "time", wraps=time) as timer:
            timer.monotonic.side_effect = clock
            timer.time.side_effect = time.time
            result = maintenance.run_sleep_consolidation(self.store, self.project, time_budget_seconds=1)
        self.assertEqual((result["events"], result["backlog"]), (200, self.total - 200))
        with closing(sqlite3.connect(self.store.path, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.rollback()
        paused = maintenance.run_sleep_consolidation(self.store, self.project, time_budget_seconds=0)
        self.assertEqual(paused["last_event_seq"], result["last_event_seq"])
        self.assertEqual(paused["status"], "yielded")
        for kw in ({"time_budget_seconds": float("nan")}, {"max_batches": True}, {"batch_size": 0}):
            with self.assertRaises(ValueError):
                maintenance.run_sleep_consolidation(self.store, self.project, **kw)
        self.assertEqual(maintenance.run_sleep_consolidation(self.store, self.project)["backlog"], 0)


class EvidenceWindows(Project):
    request = http.ServerTest.request

    def setUp(self):
        super().setUp()
        self.store.execute("INSERT INTO projects VALUES ('q','Q','/other','{}',1,1)")
        self.server = Server(self.runtime)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True).start()

    def read(self, path):
        response = self.request("/api/" + path)
        data = json.load(response)
        self.assertEqual(response.status, 200, data)
        return data

    def test_queue_order_survives_live_mutations_and_cursor_retries(self):
        path = "desktop/queue?project=" + self.project
        expected = [f"task{i:04}" for i in range(813)]
        with self.store.connect() as db:
            db.executemany("INSERT INTO tasks(id,project,source,state,created,updated) "
                           "VALUES (?,?,'goal','queued',1,1)", [(key, self.project) for key in reversed(expected)])
        first = self.read(path)
        self.assertEqual([r["id"] for r in first["tasks"]], expected[:200])
        cursor = first["next_cursor"]

        def mutate():
            with self.store.connect() as db:
                db.execute("INSERT INTO tasks(id,project,source,state,created,urgency) "
                           "VALUES ('late',?,'goal','queued',2,999)", (self.project,))
                db.execute("UPDATE tasks SET state='cancelled' WHERE id IN ('task0001','task0450')")
                db.execute("UPDATE tasks SET state='planning' WHERE id='task0799'")
                db.execute("UPDATE tasks SET urgency=100 WHERE id='task0222'")
                db.execute("UPDATE tasks SET priority=-100 WHERE id='task0003'")

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(mutate).result(timeout=5)
        live = self.read(path + "&head=1")
        self.assertEqual(live["tasks"][0]["id"], "task0799")
        self.assertIsNone(live["next_cursor"])
        self.assertEqual(len(self.runtime._queue_snapshots), 1)
        self.assertEqual(self.read(path)["tasks"][0]["id"], "task0799")
        rows = first["tasks"][:]
        page = first
        while page["has_more"]:
            url = path + "&cursor=" + page["next_cursor"]
            page = self.read(url)
            self.assertEqual(page, self.read(url))
            rows.extend(page["tasks"])
        self.assertIsNone(page["next_cursor"])
        self.assertEqual([row["id"] for row in rows], expected)
        self.assertEqual(rows[450]["state"], "cancelled")
        self.assertEqual(rows[799]["state"], "planning")
        self.assertEqual(len(self.read(path + "&offset=800")["tasks"]), 12)
        for query in ("q&cursor=" + cursor, self.project + "&cursor=oops",
                      self.project + "&cursor=" + cursor + "&offset=2", self.project + "&cursor="):
            self.assertEqual(self.request("/api/desktop/queue?project=" + query).status, 400)

    def test_recent_window_and_full_old_focus_across_fanout_pages(self):
        task = self.task()
        fact = self.fact(provenance={"commit_sha": self.sha})
        with self.store.connect() as db:
            seq = db.execute("INSERT INTO knowledge_events(project,knowledge_id,kind,task_id,evidence_json,created) "
                             "VALUES (?,?,'hit',?,'{}',1)", (self.project, fact, task)).lastrowid
            db.executemany("INSERT INTO knowledge_events(project,knowledge_id,kind,evidence_json,created) "
                           "VALUES (?,?,'hit',?,?)", ((self.project, fact, encode({"stage": "planning"}), i)
                                                       for i in range(4000)))
        path = "observatory/lineage?project=" + self.project
        overview = self.read(path)
        self.assertLessEqual(len(overview["nodes"]), observatory.LINEAGE_LIMIT)
        self.assertLess(len(encode(overview).encode()), 512 * 1024)
        self.assertTrue(overview["truncated"])
        self.assertNotIn(f"event:{seq}", {r["id"] for r in overview["nodes"]})
        focused = self.read(path + f"&focus=event%3A{seq}&limit=1")
        self.assertEqual({r["id"] for r in focused["nodes"]},
                         {f"event:{seq}", "task:" + task, "knowledge:" + fact})
        self.assertEqual(len(focused["edges"]), 2)
        self.assertFalse(self.read(f"observatory/lineage?project=q&focus=event:{seq}")["nodes"])
        offset, neighbors = 0, set()
        while offset is not None:
            graph = observatory.lineage(self.store, self.project, focus="knowledge:" + fact, limit=2, offset=offset)
            keys = {n["id"] for n in graph["nodes"]}
            self.assertLessEqual(len(keys), observatory.NEIGHBOR_PAGE + 2)
            self.assertEqual(len(graph["learning"]["project_knowledge"]), 1)
            for edge in graph["edges"]:
                self.assertTrue({edge["source"], edge["target"]} <= keys)
            neighbors.update(n["id"] for n in graph["nodes"] if n["kind"] == "hit")
            offset = graph["next_offset"]
        self.assertEqual(len(neighbors), 4001)
        for query in ("limit=0", "focus=event:bogus", "limit=999999", "focus=guard:a&focus=guard:b"):
            self.assertEqual(self.request("/api/" + path + "&" + query).status, 400)

    def test_policy_parent_children_and_rollback_outside_recent_window(self):
        with self.store.connect() as db:
            db.executemany("INSERT INTO pareto_policies(id,project,parent_id,kind,diff_json,task_families_json,"
                           "compat_digest,metrics_json,frontier_status,created,updated) "
                           "VALUES (?,?,?,'solver','{}','[]','d','{}','pending_evidence',?,?)",
                           [(str(i), self.project, str(i-1) if i else None, i, i) for i in range(501)])
            db.execute("UPDATE pareto_policies SET rollback_parent='0',rollback_restored=1 WHERE id='2'")
        recent = observatory.lineage(self.store, self.project, limit=3)
        self.assertEqual(len(recent["nodes"]), 3)
        graph = observatory.lineage(self.store, self.project, focus="policy:2", limit=1)
        self.assertEqual({p["id"] for p in graph["pareto_policies"]}, {"0", "1", "2", "3"})
        self.assertIn({"source": "policy:2", "target": "policy:0", "kind": "policy_rollback"}, graph["edges"])


class JournalOwnership(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        with self.store.connect() as db:
            for owner in ("p", "q"):
                db.execute("INSERT INTO projects VALUES (?,?,?,'{}',1,1)", (owner, owner, "/" + owner))
                db.execute("INSERT INTO tasks(id,project,source,state) VALUES (?,?,'goal','completed')",
                           ("t" + owner, owner))
                db.execute("INSERT INTO runs(id,project,task,state,started,ended) VALUES (?,?,?,'completed',1,2)",
                           ("r" + owner, owner, "t" + owner))
                db.execute("INSERT INTO project_knowledge(id,project,branch,kind,title,content,scope_json,"
                           "provenance_json,validity_json,risk_level,status,created,updated) "
                           "VALUES (?,?,'main','maintenance_rule','title','body','{}','{}','{}',"
                           "'low','confirmed',1,1)", ("k" + owner, owner))

    def backup(self):
        key = storage_tools.backup(self.store)["id"]
        return self.store.root / "backups" / (key + ".sqlite3")

    def rejected(self, table, identifier):
        self.assertIn(identifier, self.store.relationship_audit()["invalid_" + table])
        path = self.backup()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            with self.assertRaisesRegex(ValueError, table):
                storage_tools._validate_ownership(db)
        with self.assertRaisesRegex(ValueError, table):
            storage_tools.verify_backup(path)
        with self.assertRaisesRegex(ValueError, table):
            storage_tools.restore(path, self.root / "rejected")
        self.assertFalse((self.root / "rejected").exists())
        self.assertEqual(storage_tools.rehearse_restore(path)["failure_stage"], "snapshot_validation")

    def test_cross_project_exposure_is_not_an_sqlite_fk_error(self):
        self.store.execute(
            "INSERT INTO memory_exposures(id,project,run,task,item_id,item_kind,exposed,selected,"
            "assignment_prob,utility_outcome,token_cost,mandatory,created) VALUES "
            "('x','q','rp','tp','kq','knowledge',1,1,1,NULL,0,0,1)")
        self.assertFalse(self.store.query("PRAGMA foreign_key_check"))
        self.rejected("memory_exposures", "x")
        self.store.execute("UPDATE memory_exposures SET run='rq',task='tq',item_id='kp'")
        self.rejected("memory_exposures", "x")
        self.store.execute("UPDATE memory_exposures SET item_id='kq'")
        self.assertTrue(storage_tools.verify_backup(self.backup())["valid"])

    def test_unowned_checkpoint_and_cross_run_parent_are_rejected(self):
        checkpoint = ExecutionGraph(self.store, "missing", "p").observe("ready", {}, {})
        self.rejected("graph_checkpoints", checkpoint.seq)
        self.store.execute("DELETE FROM graph_checkpoints")
        parent = ExecutionGraph(self.store, "rp", "p").observe("ready", {}, {})
        child = ExecutionGraph(self.store, "rq", "q").observe("ready", {}, {})
        self.store.execute("UPDATE graph_checkpoints SET parent_ids_json=? WHERE seq=?", (encode([parent.seq]), child.seq))
        self.rejected("graph_checkpoints", child.seq)

    def test_standalone_experiment_random_pool_and_probe_are_narrow_exceptions(self):
        ExecutionGraph(self.store, "offline", "p", experiment=True).observe("ready", {}, {})
        self.store.execute("INSERT INTO routing_difficulty_observations(id,project,run,task,model_key,features_json,"
                           "assignment_prob,passed,marginal_cost,latency_seconds,is_eval_pool,created) "
                           "VALUES ('eval','p','offline','example','m','{}',.5,1,0,0,1,1)")
        self.store.execute("INSERT INTO calls(id,project,run,role) VALUES ('c','model-center','model-test-abc','probe')")
        self.store.execute("INSERT INTO call_settlements(call_id,project,run,role,request_outcome,retry_may_duplicate,"
                           "created) VALUES ('c','model-center','model-test-abc','probe','confirmed',0,1)")
        self.assertTrue(storage_tools.rehearse_restore(self.backup())["valid"])
        self.store.execute("UPDATE routing_difficulty_observations SET run='rq', task='tq'")
        self.rejected("routing_difficulty_observations", "eval")
        self.store.execute("DELETE FROM routing_difficulty_observations")
        self.store.execute("UPDATE calls SET role='planning'")
        self.store.execute("UPDATE call_settlements SET role='planning'")
        self.rejected("call_settlements", "c")

    def test_session_forks_may_cross_branches_but_not_runs(self):
        sessions = SessionTree(self.store, "rp")
        entry = sessions.append("message", {"text": "hello"})
        sessions.fork_branch("other", from_id=entry.id)
        sessions.append("message", {"text": "fork"})
        self.assertTrue(storage_tools.verify_backup(self.backup())["valid"])
        other = SessionTree(self.store, "rq").append("message", {})
        self.store.execute("UPDATE session_entries SET parent_id=? WHERE id=?", (entry.id, other.id))
        self.rejected("session_entries", other.id)

    def test_real_task_and_run_must_form_one_attempt(self):
        self.store.execute("INSERT INTO tasks(id,project) VALUES ('other','p')")
        self.store.execute("INSERT INTO knowledge_events(project,knowledge_id,kind,task_id,run_id,evidence_json,created)"
                           " VALUES ('p','kp','hit','other','rp','{}',1)")
        self.rejected("knowledge_events", self.store.one("SELECT seq FROM knowledge_events")["seq"])

    def test_embedded_learning_origin_cannot_reassign_a_run(self):
        self.store.execute("UPDATE project_knowledge SET provenance_json=? WHERE id='kp'",
                           (encode({"run_id": "rq"}),))
        self.rejected("project_knowledge", "kp")
        self.store.execute("UPDATE project_knowledge SET provenance_json=? WHERE id='kp'",
                           (encode({"run_id": "rp", "task_id": "tp"}),))
        self.assertTrue(storage_tools.verify_backup(self.backup())["valid"])

    def test_real_journals_reject_mismatched_owners_with_existing_keys(self):
        graph = ExecutionGraph(self.store, "rp", "p")
        graph.observe("ready", {}, {})
        interrupt = graph.interrupt("ready", "review")
        self.assertTrue(storage_tools.verify_backup(self.backup())["valid"])
        self.store.execute("UPDATE graph_interrupts SET project='q'")
        self.rejected("graph_interrupts", interrupt.id)
        self.store.execute("UPDATE graph_interrupts SET project='p'")
        self.store.execute("INSERT INTO routing_decisions VALUES "
                           "('d','p','rp','planning','low','goal',NULL,NULL,1,NULL,NULL,'{}','r',NULL,'suggestion_only',1)")
        self.store.execute("INSERT INTO routing_difficulty_observations(id,project,run,task,model_key,features_json,"
                           "assignment_prob,is_eval_pool,created,decision_id,predicted_probability,quality_lower_bound,cold_start) "
                           "VALUES ('o','q','rq','tq','m','{}',1,0,1,'d',.5,.1,1)")
        self.rejected("routing_difficulty_observations", "o")
        self.store.execute("UPDATE routing_difficulty_observations SET project='p',run='rp',task='tp'")
        self.store.execute("INSERT INTO calls(id,project,run,role) VALUES ('paid','p','rp','planning')")
        self.store.execute("INSERT INTO call_settlements(call_id,project,task,run,role,request_outcome,"
                           "retry_may_duplicate,created) VALUES ('paid','q','tq','rq','planning','unknown',1,1)")
        self.rejected("call_settlements", "paid")
        self.store.execute("UPDATE call_settlements SET project='p',task='tp',run='rp'")
        self.assertTrue(storage_tools.verify_backup(self.backup())["valid"])

    def test_read_only_checks_catch_corrupt_legacy_links_even_without_fk_enforcement(self):
        with self.store.connect() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("UPDATE project_knowledge SET supersedes='kq' WHERE id='kp'")
            db.execute("INSERT INTO shadow_observations(id,project,task,role,cohort,context_json,input_digest,created) "
                       "VALUES ('s','q','tp','planning','group','{}','hash',1)")
            db.execute("INSERT INTO guardrail_assets(id,project,knowledge_id,name,kind,tier,spec_json,evidence_json,"
                       "status,created,updated) VALUES ('g','p','kq','Guard','rule','observe','{}','{}','active',1,1)")
            db.execute("INSERT INTO learning_candidates(id,project,branch,category,commit_sha,paths_json,rule,reason,"
                       "validation_gap,evidence_json,status,knowledge_id,created,updated) "
                       "VALUES ('l','p','main','correctness_fix','a','[]','rule','r','gap','{}','confirmed','kq',1,1)")
            db.execute("INSERT INTO pareto_policies(id,project,parent_id,kind,diff_json,task_families_json,"
                       "compat_digest,metrics_json,frontier_status,created,updated) "
                       "VALUES ('v','p','missing','solver','{}','[]','d','{}','pending_evidence',1,1)")
            db.execute("INSERT INTO routing_decisions VALUES "
                       "('d','p','rq','review','low','goal',NULL,NULL,1,NULL,NULL,'{}','r',NULL,'suggestion_only',1)")
            db.execute("INSERT INTO hypothesis_runs VALUES ('h','p','rq','tq','a','A','[]','claim','failed',0,0,0,0,1)")
            db.execute("INSERT INTO trace_diagnoses VALUES "
                       "('trace','q','rp','goal','review','hash','h','{}','{}',NULL,'verify','pending_investigation',1)")
            db.execute("INSERT INTO settlement_receipts VALUES ('receipt','sig','{}')")
            db.execute("INSERT INTO sleep_consolidation_cursor VALUES ('p',999999,1,'completed','{}')")
        report = self.store.relationship_audit()
        for table, key in (("project_knowledge", "kp"), ("shadow_observations", "s"), ("guardrail_assets", "g"),
                           ("learning_candidates", "l"), ("pareto_policies", "v"), ("routing_decisions", "d"),
                           ("hypothesis_runs", "h"), ("trace_diagnoses", "trace"), ("settlement_receipts", "receipt"),
                           ("sleep_consolidation_cursor", "p")):
            self.assertEqual(report["invalid_" + table], [key], table)
        self.assertEqual(report, self.store.relationship_audit())
        self.rejected("project_knowledge", "kp")

    def test_missing_journal_fails_closed_but_derived_indexes_are_rebuilt(self):
        path = self.backup()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP INDEX lineage_events")
        self.assertTrue(storage_tools.verify_backup(path)["valid"])
        storage_tools.restore(path, self.root / "valid")
        with closing(sqlite3.connect(self.root / "valid" / "state.sqlite3")) as db:
            self.assertTrue(db.execute("SELECT 1 FROM sqlite_master WHERE name='lineage_events'").fetchone())
            self.assertEqual(db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0],
                             schema_migrations.SCRIPTS[-1][0])
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE graph_checkpoints")
        with self.assertRaisesRegex(ValueError, "migration 17"):
            storage_tools.verify_backup(path)
