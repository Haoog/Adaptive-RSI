"""Exercise the upgrade from the last released ledger, including interrupted DDL."""
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from adaptive_rsi import schema_migrations as migrations
from adaptive_rsi.store import Store


class CoreMigrationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        with patch.object(migrations, "SCRIPTS", tuple(s for s in migrations.SCRIPTS if s[0] < 19)):
            old = Store(self.root)
            old.put_setting("prior", "preserved")
            old.close()

    def test_atomic_upgrade_and_ledger_repair(self):
        scripts = [(v, sql) for v, sql in migrations.scripts() if v <= 19]
        sql = dict(scripts)[19]
        with patch.object(migrations, "scripts", return_value=scripts[:-1] + [(19, sql + b"INVALID SQL;\n")]):
            with self.assertRaises(sqlite3.Error):
                Store(self.root)
        with sqlite3.connect(self.root / "state.sqlite3") as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], 18)
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_exposures'").fetchone())
        db.close()
        current = Store(self.root)
        current.execute("DELETE FROM schema_migrations WHERE version=19")
        current.close()
        with self.assertLogs(migrations.LOGGER, level="WARNING"):
            current = Store(self.root)
        self.addCleanup(current.close)
        self.assertEqual(current.schema_migrations()[18]["checksum"], hashlib.sha256(sql).hexdigest())
        self.assertEqual(current.setting("prior"), "preserved")
        self.assertFalse(current.query("PRAGMA foreign_key_check"))

    def test_incomplete_table_cannot_be_accepted(self):
        with sqlite3.connect(self.root / "state.sqlite3") as db:
            db.execute("CREATE TABLE memory_exposures(project TEXT,item_id TEXT,created REAL)")
        db.close()
        with self.assertRaisesRegex(RuntimeError, "Incomplete core algorithms"):
            Store(self.root)


class SettlementMigrationTest(unittest.TestCase):
    def test_upgrade_does_not_guess_legacy_settlements_and_repairs_only_the_ledger(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with patch.object(migrations, "SCRIPTS", tuple(s for s in migrations.SCRIPTS if s[0] < 20)):
            old = Store(root)
            old.execute("INSERT INTO calls(id,project,run,role,state,remote_attempt,created) "
                        "VALUES ('old','p','r','planning','reserved',1,1)")
            old.close()
        scripts = [(v, sql) for v, sql in migrations.scripts() if v <= 20]
        sql = dict(scripts)[20]
        with patch.object(migrations, "scripts", return_value=scripts[:-1] + [(20, sql + b"INVALID SQL;\n")]):
            with self.assertRaises(sqlite3.Error):
                Store(root)
        with sqlite3.connect(root / "state.sqlite3") as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], 19)
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='call_settlements'").fetchone())
        db.close()
        current = Store(root)
        current.recover()
        self.assertFalse(current.query("SELECT * FROM call_settlements"))
        self.assertEqual(current.one("SELECT state,remote_attempt FROM calls WHERE id='old'"),
                         {"state": "interrupted", "remote_attempt": 1})
        current.execute("DELETE FROM schema_migrations WHERE version=20")
        current.close()
        with self.assertLogs(migrations.LOGGER, level="WARNING"):
            current = Store(root)
        self.addCleanup(current.close)
        self.assertEqual(current.schema_migrations()[19]["checksum"], hashlib.sha256(sql).hexdigest())
        self.assertFalse(current.query("PRAGMA foreign_key_check"))


class PolicyMigrationTest(unittest.TestCase):
    def test_upgrade_preserves_randomized_samples_and_reconciles_real_parents_once(self):
        from adaptive_rsi.store import encode
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with patch.object(migrations, "SCRIPTS", tuple(s for s in migrations.SCRIPTS if s[0] <= 20)):
            old = Store(root)
        old.execute("INSERT INTO projects VALUES ('p','P','/fixture','{}',1,1)")
        old.execute("INSERT INTO routing_difficulty_observations VALUES "
                    "('sample','p','r','t','model','{}',.5,1,2,3,1,100)")
        old.execute("INSERT INTO candidates(id,project,kind,parent,status,content) VALUES "
                    "('legacy','p','strategy',NULL,'superseded','{}'),"
                    "('active','p','strategy','legacy','stable','{}')")
        for key, kind, verdict, cost in (("active", "strategy", "dominated", 2), ("cheap", "adapter", "frontier", 1)):
            metrics = dict(quality=.9, latency=2, cost=cost, quietness=1)
            intervals = {k: [v, v] for k, v in metrics.items()}
            old.execute("INSERT INTO pareto_policies VALUES (?, 'p', NULL, ?, '{}', '[\"goal\"]', 'd', ?, ?, "
                        "NULL, NULL, 1, 1)", (key, kind, encode(dict(metrics, intervals=intervals,
                                                                  price_coverage=1, samples=10)), verdict))
        old.close()
        scripts = [(v, sql) for v, sql in migrations.scripts() if v <= 22]
        with patch.object(migrations, "scripts", return_value=scripts[:-1] + [(22, scripts[-1][1] + b"INVALID SQL;\n")]):
            with self.assertRaises(sqlite3.Error):
                Store(root)
        with sqlite3.connect(root / "state.sqlite3") as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], 20)
            self.assertEqual(db.execute("SELECT * FROM routing_difficulty_observations").fetchone()[-1], 100)
        db.close()
        current = Store(root)
        self.addCleanup(current.close)
        self.assertEqual(current.one("SELECT parent_id,rollback_parent,evaluation_status,frontier_status "
                                     "FROM pareto_policies WHERE id='active'"),
                         dict(parent_id="legacy", rollback_parent="legacy", evaluation_status="frontier",
                              frontier_status="stable"))
        self.assertEqual(current.one("SELECT frontier_status FROM pareto_policies WHERE id='legacy'"),
                         {"frontier_status": "retired"})
        sample = current.one("SELECT * FROM routing_difficulty_observations WHERE id='sample'")
        self.assertIsNone(sample["decision_id"])
        self.assertEqual((sample["assignment_prob"], sample["is_eval_pool"], sample["passed"]), (.5, 1, 1))
        current.execute("DELETE FROM schema_migrations WHERE version IN (21,22)")
        current.close()
        with self.assertLogs(migrations.LOGGER, level="WARNING"):
            reopened = Store(root)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.one("SELECT * FROM routing_difficulty_observations WHERE id='sample'"), sample)
        self.assertFalse(reopened.query("PRAGMA foreign_key_check"))


class MemorySettlementMigrationTest(unittest.TestCase):
    def test_v22_upgrade_rolls_back_atomically_and_never_invents_reviews_or_authority(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with patch.object(migrations, "SCRIPTS", tuple(s for s in migrations.SCRIPTS if s[0] < 23)):
            old = Store(root)
            old.execute("INSERT INTO projects VALUES ('p','P','/fixture','{}',1,1)")
            old.execute("INSERT INTO memory_exposures VALUES "
                        "('a','p','r1','t','fact','repository_fact',1,1,.85,1,20,0,1),"
                        "('b','p','r2','t','fact','repository_fact',0,0,.85,NULL,20,0,2)")
            before = old.query("SELECT * FROM memory_exposures ORDER BY id")
            old.close()
        scripts = [(v, sql) for v, sql in migrations.scripts() if v <= 23]
        sql = dict(scripts)[23]
        with patch.object(migrations, "scripts", return_value=scripts[:-1] + [(23, sql + b"INVALID SQL;\n")]):
            with self.assertRaises(sqlite3.Error):
                Store(root)
        with sqlite3.connect(root / "state.sqlite3") as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], 22)
            self.assertNotIn("pipeline_passed", [r[1] for r in db.execute("PRAGMA table_info(memory_exposures)")])
        db.close()
        current = Store(root)
        rows = current.query("SELECT * FROM memory_exposures ORDER BY id")
        for row, original in zip(rows, before):
            self.assertEqual({k: row[k] for k in original}, original)
            self.assertEqual(row["pipeline_passed"], original["utility_outcome"])
            self.assertTrue(all(row[k] is None for k in row.keys() - original.keys() - {"pipeline_passed"}))
        current.execute("DELETE FROM schema_migrations WHERE version=23")
        current.close()
        with self.assertLogs(migrations.LOGGER, level="WARNING"):
            current = Store(root)
        self.addCleanup(current.close)
        with current.connect() as db:
            migrations.apply(db)
            self.assertEqual(migrations.heal(db), ())
        self.assertEqual(current.schema_migrations()[22]["checksum"], hashlib.sha256(sql).hexdigest())
        self.assertEqual(current.query("SELECT * FROM memory_exposures ORDER BY id"), rows)
        self.assertFalse(current.query("PRAGMA foreign_key_check"))
