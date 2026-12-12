import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from adaptive_rsi import learning, schema_migrations
from adaptive_rsi.config import compatibility
from adaptive_rsi.gitops import git
from adaptive_rsi.knowledge import analyzer_for, changed_paths, verify_predicate
from adaptive_rsi.maintenance_evidence import applicable_rules, confirm_retrospective, retrospective_preview
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.store import Store, encode
from tests.test_runtime import FakeAgent, fixture


class KnowledgeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = fixture(self.root / "repo")
        self.store = Store(self.root / "state")
        self.runtime = Runtime(self.store, FakeAgent())
        self.addCleanup(self.runtime.close)
        self.project = self.runtime.add_project(self.repo)
        self.record = self.runtime.project(self.project)
        self.knowledge = self.runtime.knowledge
        self.before = git(self.repo, "rev-parse", "HEAD")

    def save_fixture(self, message):
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--quiet", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def add(self, title="Arithmetic", content="Preserve signs", branch="main", **kwargs):
        return self.knowledge.record(self.project, "maintenance_rule", title, content, branch=branch,
                                     snapshot=self.repo, paths=["calculator.py"], **kwargs)

    def status(self, identifier):
        return self.store.one("SELECT status FROM project_knowledge WHERE id=?", (identifier,))["status"]

    def active(self, branch="main"):
        return [item["id"] for item in self.knowledge.retrieve(
            self.project, branch, self.repo, ["calculator.py"], "addition", repository=self.repo,
            base=git(self.repo, "rev-parse", "HEAD"))]

    def test_v14_upgrade_transaction_and_project_foreign_keys(self):
        state = self.root / "v14"
        with patch.object(schema_migrations, "SCRIPTS", tuple(s for s in schema_migrations.SCRIPTS if s[0] <= 14)):
            old = Store(state)
            old.execute("INSERT INTO projects VALUES ('p','project','/p','{}',0,0)")
            old.execute("INSERT INTO maintenance_rules VALUES ('p','rule','{}',1)")
            old.close()
        scripts = schema_migrations.scripts()
        failed = [(v, sql + b"INVALID DDL;\n" if v == 15 else sql) for v, sql in scripts]
        with patch.object(schema_migrations, "scripts", return_value=failed), self.assertRaises(sqlite3.OperationalError):
            Store(state)
        db = sqlite3.connect(state / "state.sqlite3")
        self.assertEqual(db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], 14)
        self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='project_knowledge'").fetchone())
        db.close()
        current = Store(state)
        self.addCleanup(current.close)
        self.assertEqual(current.schema_migrations()[-1]["version"], schema_migrations.SCRIPTS[-1][0])
        self.assertEqual(current.one("SELECT id FROM maintenance_rules")["id"], "rule")
        self.assertEqual(current.query("PRAGMA foreign_key_check"), [])
        item = self.add()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.execute("INSERT INTO knowledge_events(project,knowledge_id,kind,evidence_json,created) "
                               "VALUES ('elsewhere',?,'hit','{}',0)", (item,))

    def test_merged_at_invalidates_a_symbol_without_false_positives_for_unrelated_changes(self):
        path = self.repo / "delivery.py"
        path.write_text('PR_FIELDS = ("url,state,"\n             "mergeCommit")\n')
        first = self.save_fixture("initial fields")
        premise = {"path": "delivery.py", "op": "field_is_absent", "field": "mergedAt", "symbol": "PR_FIELDS"}
        identifier = self.knowledge.record(self.project, "repository_fact", "Missing merge time", "Time unavailable",
                                           branch="main", snapshot=self.repo, paths=["delivery.py"],
                                           symbols=[{"path": "delivery.py", "symbol": "PR_FIELDS"}], predicates=[premise])
        path.write_text(path.read_text() + "OTHER = 1\n")
        second = self.save_fixture("unrelated")
        self.assertEqual(self.knowledge.detect_changes(self.project, "main", self.repo, self.repo, first, second),
                         {identifier: "verified"})
        self.assertTrue(self.knowledge.retrieve(self.project, "main", self.repo, ["delivery.py"], ""))
        path.write_text('PR_FIELDS = "url,state,mergeCommit,mergedAt"\n')
        third = self.save_fixture("add mergedAt")
        self.assertEqual(changed_paths(self.repo, second, third), ["delivery.py"])
        self.assertEqual(self.knowledge.detect_changes(self.project, "main", self.repo, self.repo, second, third),
                         {identifier: "invalid"})
        self.assertEqual(self.status(identifier), "needs_reverify")
        self.assertEqual(self.knowledge.retrieve(self.project, "main", self.repo, ["delivery.py"], ""), [])
        self.assertEqual(self.store.one("SELECT commit_sha FROM knowledge_events WHERE kind='invalidated'")["commit_sha"],
                         third)
        with self.assertRaises(ValueError):
            self.knowledge.reverify(self.project, identifier, self.repo, branch="main", reason="still wrong")
        self.assertEqual(verify_predicate(self.repo, {**premise, "op": "field_is_present"}), "verified")

    def test_baseline_refresh_invalidates_outside_task_scope_and_respects_branch(self):
        prod = self.add()
        local = self.add(branch="topic")
        self.knowledge.refresh(self.project, "main", self.repo, self.repo, self.before)
        (self.repo / "calculator.py").write_text("# corrected\n")
        current = self.save_fixture("replace calculator")
        self.knowledge.refresh(self.project, "main", self.repo, self.repo, current)
        self.assertEqual(self.status(prod), "needs_reverify")
        self.assertEqual(self.status(local), "confirmed")
        git(self.repo, "checkout", "-q", "-b", "topic")
        with self.assertRaisesRegex(ValueError, "main branch"):
            self.add(title="unmerged")
        self.assertEqual(self.knowledge.branch(self.project, self.repo, current), "topic")
        with patch("adaptive_rsi.knowledge.changed_paths") as diff:
            self.knowledge.refresh(self.project, "main", self.repo, self.repo, current)
        diff.assert_not_called()

    def test_ast_and_text_predicates_fail_closed_for_unknown_binding_or_unsafe_source(self):
        python = analyzer_for("calculator.py")
        before = (self.repo / "calculator.py").read_text()
        self.assertEqual(python.references(before), {"a", "b"})
        self.assertEqual(python.changed_symbols(before, before + "# comment\n"), set())
        self.assertEqual(python.changed_symbols(before, before.replace("-", "+")), {"add"})
        self.assertEqual(analyzer_for("x.go").changed_symbols("one", "two"), {"<file>"})
        for op, field in (("symbol_exists", {"symbol": "add"}), ("symbol_absent", {"symbol": "subtract"}),
                          ("text_contains", {"text": "a - b"}), ("text_absent", {"text": "a + b"}),
                          ("path_exists", {})):
            self.assertEqual(verify_predicate(self.repo, {"op": op, "path": "calculator.py", **field}), "verified")
        js = self.repo / "script.js"
        js.write_text("function add() {}")
        self.assertEqual(verify_predicate(self.repo, {"path": js.name, "op": "text_contains", "text": "add"}), "verified")
        (self.repo / "bad.py").write_text("if")
        (self.repo / "dynamic.py").write_text("FIELDS = getter()")
        (self.repo / "link.py").symlink_to(self.repo / "calculator.py")
        (self.repo / "append.py").write_text("FIELDS = 'name'\nFIELDS += ',mergedAt'\n")
        self.assertEqual(verify_predicate(self.repo, {"op": "field_is_absent", "symbol": "FIELDS",
                                                      "path": "append.py", "field": "mergedAt"}), "unverified")
        for path in ("bad.py", "link.py", "missing.py", "script.js", "../outside.py", ".git/config"):
            with self.subTest(path=path):
                self.assertEqual(verify_predicate(self.repo, {"path": path, "op": "symbol_absent", "symbol": "x"}),
                                 "unverified")
        self.assertEqual(verify_predicate(self.repo, {"op": "field_is_absent", "symbol": "FIELDS",
                                                      "path": "dynamic.py", "field": "x"}), "unverified")

    def test_model_switch_branch_isolation_and_snapshot_reverification(self):
        prod = self.add(triggers=["Addition"])
        local = self.add(branch="feature", content="local")
        old = compatibility(self.runtime.config(self.project))
        self.runtime.configure({"models": {"implementation": {"model": "gpt-5.4"}}}, self.project)
        self.assertNotEqual(compatibility(self.runtime.config(self.project)), old)
        self.assertEqual(self.active(), [prod])
        self.assertEqual(self.active("feature"), [local])
        self.assertEqual(self.knowledge.retrieve(self.project, "main", self.repo, ["calculator.py"], "other"), [])
        (self.repo / "calculator.py").write_text("def add(a,b): return a+b\n")
        self.assertEqual(self.active(), [])
        self.assertEqual(self.status(prod), "needs_reverify")
        self.assertEqual(self.status(local), "confirmed")
        self.knowledge.reverify(self.project, prod, self.repo, branch="main", reason="checked new formula")
        self.assertEqual(self.active(), [prod])
        self.assertTrue(self.store.one("SELECT seq FROM knowledge_events WHERE kind='reverified'"))

    def test_conflict_supersession_revocation_and_retrospective_share_one_truth(self):
        (self.repo / "calculator.py").write_text("# add\n")
        head = self.save_fixture("fix")
        preview = retrospective_preview(self.store, self.record, self.before)
        rule = {"sha": head, "paths": ["calculator.py"], "rule": "Arithmetic", "reason": "wrong", "validation": "sign"}
        confirm_retrospective(self.store, self.record, self.before, preview["token"], [rule])
        original, = self.active()
        with self.assertRaises(ValueError):
            self.add(branch="feature", supersedes=original)
        replacement = self.add(content="corrected", supersedes=original)
        self.assertEqual(self.active(), [replacement])
        self.assertEqual(self.status(original), "superseded")
        self.assertEqual(applicable_rules(self.store, self.project, ["calculator.py"], self.repo, head), [])
        self.knowledge.revoke(self.project, replacement, "incorrect assumption")
        self.assertEqual(self.active(), [])
        revoked = self.store.one("SELECT evidence_json FROM knowledge_events WHERE kind='revoked'")
        self.assertEqual(json.loads(revoked["evidence_json"])["reason"], "incorrect assumption")
        left, right = self.add(content="left"), self.add(content="right")
        self.knowledge.consolidate(self.project)
        self.assertEqual([self.status(left), self.status(right)], ["needs_reverify"] * 2)

    def test_consolidation_is_bounded_and_preserves_infrequent_severe_knowledge(self):
        keep = [self.add(title=risk, risk_level=risk) for risk in ("critical", "high")]
        stale = self.add(title="rare", risk_level="low")
        self.add(title="duplicate")
        self.add(title="duplicate")
        self.store.execute("UPDATE project_knowledge SET created=0,updated=0")
        self.assertEqual(self.knowledge.consolidate(self.project, max_items=1)["examined"], 1)
        self.knowledge.consolidate(self.project, max_items=5)
        self.assertEqual(self.status(stale), "compressed")
        self.assertEqual([self.status(i) for i in keep], ["confirmed"] * 2)
        self.assertCountEqual([row["status"] for row in self.store.query(
            "SELECT status FROM project_knowledge WHERE title='duplicate'")], ["confirmed", "superseded"])

    def test_classifier_is_version_bound_and_uses_positive_evidence(self):
        versions = {"base_sha": "0" * 40, "initial_candidate_sha": "1" * 40, "agent_revised_sha": "2" * 40,
                    "external_heads": ["3" * 40, "4" * 40], "external_head_sha": "4" * 40, "merge_sha": "5" * 40,
                    "post_merge_outcome": "verified"}
        def classify(body, head="2" * 40, **kw):
            return learning.classify_rework(versions, ["x.py"], reviews=[
                {"head": head, "state": "CHANGES_REQUESTED", "body": body}], **kw)
        self.assertEqual(classify("incorrect boundary"), "correctness_fix")
        revised = {**versions, "external_head_sha": None, "external_heads": []}
        self.assertEqual(learning.classify_rework(revised, ["x.py"], reviews=[
            {"head": "1" * 40, "state": "CHANGES_REQUESTED", "body": "incorrect boundary"}]), "correctness_fix")
        self.assertEqual(learning.classify_rework(revised, ["x.py"]), "unclassified")
        self.assertEqual(classify("incorrect boundary", head="1" * 40), "unclassified")
        self.assertEqual(classify("格式调整"), "style_preference")
        self.assertEqual(classify("需求变更"), "requirement_change")
        self.assertEqual(classify("remove", original_paths=["x.py", "y.py"], final_paths=["y.py"]), "scope_shrink")
        self.assertEqual(classify("bug", original_paths=["z.py"]), "unrelated")
        self.assertEqual(classify(""), "unclassified")
        self.assertEqual(classify("no bug"), "unclassified")
        self.assertEqual(learning.classify_rework({**versions, "post_merge_outcome": "regressed"}, ["x.py"],
                                                  reviews=[{"head": "2" * 40, "state": "CHANGES_REQUESTED",
                                                            "body": "wrong result"}]), "unclassified")
        self.assertEqual(classify("", retries=[{"check": "unit", "failed_sha": "2" * 40, "passed_sha": "4" * 40}]),
                         "correctness_fix")
        self.assertEqual(learning.classify_rework(versions, ["tests/test_x.py"], added_tests=["tests/test_x.py"]),
                         "verification_addition")

    def test_takeover_extraction_confirmation_and_ignore_are_idempotent(self):
        file = self.repo / "calculator.py"
        file.write_text("def add(a,b): return a*b\n")
        agent = self.save_fixture("candidate")
        file.write_text("def add(a,b): return a+b\n")
        human = self.save_fixture("correction")
        versions = {"base_sha": self.before, "initial_candidate_sha": agent, "external_head_sha": human,
                    "external_heads": [human], "merge_sha": human, "post_merge_outcome": None}
        review = {"state": "CHANGES_REQUESTED", "head": agent, "body": "incorrect sign"}
        extract = lambda **kw: learning.extract_rework(self.store, self.record, versions, **kw)
        self.assertIsNone(extract(branch="main"))
        self.assertIsNone(extract(branch="main", reviews=[dict(review, body="nit: naming")]))
        draft = extract(branch="main", reviews=[review])
        self.assertEqual(self.active(), [])
        self.assertEqual(draft, extract(branch="main", reviews=[review]))
        decided = learning.decide_candidate(self.store, self.project, draft, reviewer="maintainer", decision="confirmed")
        self.assertEqual(self.active(), [decided])
        with self.assertRaises(ValueError):
            learning.decide_candidate(self.store, self.project, draft, reviewer="maintainer", decision="ignored")
        other = extract(branch="feature", reviews=[review])
        learning.decide_candidate(self.store, self.project, other, reviewer="maintainer", decision="ignored")
        self.assertEqual(self.active("feature"), [])
        self.assertEqual(extract(branch="feature", reviews=[review]), other)
        self.assertEqual(self.store.one("SELECT status FROM learning_candidates WHERE id=?", (other,))["status"], "ignored")

    def test_maintenance_extracts_only_observed_matching_ci_corrections(self):
        from adaptive_rsi.delivery import _observe_takeover, record_pr_feedback

        file = self.repo / "calculator.py"
        file.write_text("def add(a,b): return a*b\n")
        agent = self.save_fixture("candidate")
        file.write_text("def add(a,b): return a+b\n")
        human = self.save_fixture("fix")
        self.runtime.pause(self.project, False)
        task = self.runtime.goal(self.project, "fix arithmetic")
        run = self.store.claim(self.project, self.runtime.config(self.project))
        self.store.transition(run["id"], "pr_open", {"pr": "pr"}, True)
        run = self.store.one("SELECT * FROM runs WHERE id=?", (run["id"],))
        policy = {"base": self.before, "branch": "main", "head": agent}
        self.store.put_setting("run-baseline:" + run["id"], {"branch": "main", "sha": self.before})
        record_pr_feedback(self.store, run, "pr", {"headRefOid": agent,
                           "statusCheckRollup": [{"name": "arithmetic", "conclusion": "FAILURE"}]})
        merged = {"headRefOid": human, "state": "MERGED", "baseRefName": "main", "baseRefOid": self.before,
                  "mergeCommit": {"oid": human}, "statusCheckRollup": [{"name": "arithmetic", "conclusion": "SUCCESS"}]}
        self.assertTrue(_observe_takeover(self.store, run, {"pr": "pr"}, policy, merged, 100, True))
        draft, = learning.learn_recent(self.store, self.record)
        self.assertEqual(learning.learn_recent(self.store, self.record), [draft])
        row = self.store.one("SELECT * FROM learning_candidates WHERE id=?", (draft,))
        self.assertEqual((row["category"], row["branch"], row["status"]), ("correctness_fix", "main", "pending"))
        self.assertIn("arithmetic", row["validation_gap"])
        self.assertEqual(self.active(), [])
        item = learning.decide_candidate(self.store, self.project, draft, reviewer="owner", decision="confirmed")
        self.assertEqual(self.active(), [item])
        lineage = self.store.one("SELECT run_id,task_id FROM knowledge_events WHERE kind='confirmed'")
        self.assertEqual(lineage, {"run_id": run["id"], "task_id": task})

    def test_history_seeds_require_reachable_commits_and_changed_code_and_tests(self):
        self.assertEqual(learning.seed_history(self.store, self.record), [])
        (self.repo / "adaptive_rsi").mkdir()
        (self.repo / "adaptive_rsi/delivery.py").write_text("pass\n")
        (self.repo / "tests/test_delivery.py").write_text("# regression\n")
        sha = self.save_fixture("real lesson")
        with patch.object(learning, "SEEDS", [(sha, "delivery", "rule", "verification gap")]):
            seed, = learning.seed_history(self.store, self.record)
            self.assertEqual(learning.seed_history(self.store, self.record), [seed])
        row = self.store.one("SELECT * FROM learning_candidates WHERE id=?", (seed,))
        self.assertEqual((row["commit_sha"], row["reason"], row["status"]), (sha, "real lesson", "pending"))

    def test_guardrail_requires_independent_human_and_a_complete_clean_replay(self):
        engine = learning.Guardrails(self.store)
        source = self.add(provenance={"commit_sha": self.before})
        def compile_guard():
            return engine.compile(self.project, source, "Require conclusions", "conclusive_arms", proposed_by="author")
        with self.assertRaises(ValueError):
            compile_guard()
        (self.repo / "notes").write_text("another observation")
        second = self.save_fixture("independent lesson")
        self.add(provenance={"commit_sha": second})
        self.knowledge.consolidate(self.project)
        asset = compile_guard()
        bad = {"commit_sha": self.before, "decisions": ["error", "fail"], "state": "complete"}
        good = dict(bad, state="insufficient_evidence")
        exception = dict(bad, decisions=["fail", "fail"], interaction_only=["x"])
        check = lambda: engine.check(self.project, asset, "main", bad)
        self.assertEqual(check(), {"blocked": False})
        with self.assertRaises(ValueError):
            engine.promote(self.project, asset, "enforce")
        engine.promote(self.project, asset, "advise")
        self.assertIn("evidence", check())
        with self.assertRaises(ValueError):
            engine.replay(self.project, asset, [bad], [good], [])
        engine.replay(self.project, asset, [bad], [good], [bad])
        with self.assertRaisesRegex(ValueError, "replay"):
            engine.promote(self.project, asset, "enforce", receipt="reviewed")
        report = engine.replay(self.project, asset, [bad], [good], [exception])
        self.assertEqual((report["detection_rate"], report["false_positive_rate"]), (1, 0))
        self.assertGreaterEqual(report["elapsed_seconds"], 0)
        for identity in (None, {"type": "model", "id": "robot"}, {"type": "human", "id": "author"}):
            engine.verify_human = lambda *args: identity
            with self.assertRaisesRegex(ValueError, "human"):
                engine.promote(self.project, asset, "enforce", receipt="self-approval")
        def verify(project, identifier, digest, receipt):
            self.assertEqual((project, identifier, digest, receipt), (self.project, asset, report["digest"], "proof"))
            return {"type": "human", "id": "independent"}
        engine.verify_human = verify
        engine.promote(self.project, asset, "enforce", receipt="proof")
        self.assertTrue(check()["blocked"])
        self.assertEqual(engine.check(self.project, asset, "main", good), {"blocked": False})
        hit = self.store.one("SELECT max(seq) n FROM knowledge_events WHERE kind='guardrail_hit'")["n"]
        self.assertFalse(self.store.query("SELECT 1 FROM knowledge_events WHERE kind='prevented_regression'"))
        engine.verify_human = lambda *args: {"type": "human", "id": "reviewer"}
        engine.adjudicate(self.project, hit, confirmed=True, receipt="receipt")
        with self.assertRaises(ValueError):
            engine.adjudicate(self.project, hit, confirmed=True, receipt="receipt")
        self.assertEqual(self.store.one("SELECT proven_count FROM project_knowledge WHERE id=?", (source,))["proven_count"], 1)
        self.assertEqual(self.store.one("SELECT true_catches FROM guardrail_assets")["true_catches"], 1)
        self.assertFalse(self.store.query("SELECT 1 FROM calls"))
        self.knowledge.revoke(self.project, source, "expired")
        with self.assertRaises(ValueError):
            check()
