"""Review the sealed Git delta over HTTP, then publish that commit to a real local bare remote."""
import base64
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from adaptive_rsi import candidate_artifacts
from adaptive_rsi.batching import execute as batch
from adaptive_rsi.config import fingerprint
from adaptive_rsi.gitops import git
from adaptive_rsi.server import Server
from tests import test_discovery_and_sse as http
from tests import test_generation_publication as publication
from tests import test_runtime as runtime_tests


class ReviewHTTP:
    request = http.ServerTest.request

    def start_server(self):
        self.server = Server(self.runtime)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True).start()

    def read(self, path, body=None):
        response = self.request("/api/" + path, body)
        payload = response.read()
        self.assertEqual(response.status, 200, payload[:500])
        return payload if path.startswith("patch?") and "&offset=" not in path else json.loads(payload)

    def rejected(self, path, status, code, body=None):
        response = self.request("/api/" + path, body)
        data = json.load(response)
        self.assertEqual((response.status, data["error_code"]), (status, code), data)
        self.assertNotIn(str(self.store.root), str(data))


class ReplayReview(ReviewHTTP, publication.PublicationFixture):
    def setUp(self):
        super().setUp()
        self.start_server()
        self.identifier = self.run["id"]
        self.query = "?id=" + self.identifier
        self.artifact = self.run_dir / "candidate.patch"
        self.artifact.write_text(self.patch + "\n")
        # Change the file mode on main. The same edits now have different binary diff headers.
        git(self.repo, "update-index", "--chmod=+x", "calculator.py")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "mode")
        self.current = git(self.repo, "rev-parse", "HEAD")
        git(self.remote.bare, "fetch", "--quiet", str(self.repo), "HEAD:refs/heads/main")

    def replay(self):
        self.assert_needs_reapproval(self.run_publication_job())
        return self.read("run" + self.query + "&desktop=1")

    def test_two_git_deltas_one_reviewed_commit_and_no_fallback(self):
        a = self.read("run" + self.query)["candidate_review"]
        self.assertEqual(a["kind"], "original")
        original = self.query + "&revision=" + a["revision"]
        self.assertEqual(self.read("patch" + original), self.artifact.read_bytes())
        run = self.replay()
        review, record = run["candidate_review"], self.record()
        self.assertEqual(review, self.read("run" + self.query)["candidate_review"])
        self.assertEqual(review["kind"], "replay")
        self.assertEqual(run["delivery_record"]["state"], "invalidated")
        self.assertTrue(run["delivery_record"]["can_approve"])
        self.assertEqual(run["delivery_record"]["revision"], review["revision"])
        self.assertEqual(review["base"], self.current)
        self.assertNotEqual(a["revision"], review["revision"])
        self.assertNotEqual(a["patch_hash"], review["patch_hash"])
        self.assertNotEqual(record["generation"], Path(record["directory"]).name)
        self.assertEqual(run["result"]["evaluation"], record["evaluation"])
        self.assertEqual(run["result"]["patch_hash"], record["patch_hash"])
        for key in ("generation", "commit", "tree", "patch_hash", "evaluation"):
            self.assertEqual(review[key], record[key])
        for path in ("patch", "diff-files", "patch-chunk"):
            route, suffix = ("patch", "&offset=0") if path == "patch-chunk" else (path, "")
            self.rejected(route + original + suffix, 409, "candidate_revision_conflict")
            self.rejected(route + self.query + suffix, 428, "candidate_revision_required")
        self.rejected("deliver", 409, "candidate_revision_conflict", {"run": self.identifier, "revision": a["revision"]})
        self.rejected("deliver", 428, "candidate_revision_required", {"run": self.identifier})
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (self.approval,))["state"], "blocked")
        repo = Path(record["directory"]) / "candidate"
        expected = git(repo, "diff", self.current, record["commit"], "--binary", "--no-ext-diff", "--no-textconv")
        self.assertEqual(fingerprint(expected), review["patch_hash"])
        current = self.query + "&revision=" + review["revision"]
        self.assertEqual(self.read("patch" + current), (expected + "\n").encode())
        index = self.read("diff-files" + current)
        self.assertEqual([row["path"] for row in index], self.files)
        for row in index:
            self.assertIn("b/" + row["path"], expected.splitlines()[row["line"] - 1])
        chunk = self.read("patch" + current + "&offset=0")
        self.assertEqual(base64.b64decode(chunk["data"]), (expected + "\n").encode())
        self.assertIn(review["revision"], chunk["version"])
        grant = {"run": self.identifier, "revision": review["revision"]}
        self.assertEqual(self.read("deliver", grant), {"id": self.approval})
        self.rejected("deliver", 409, "candidate_revision_conflict", grant)
        receipt = self.read("run" + self.query)["delivery_record"]["approval"]
        self.assertEqual(receipt["role"], "console_operator")
        self.assertEqual(self.store.one("SELECT state FROM tasks WHERE id=?", (self.approval,))["state"], "queued")
        self.assertEqual(fingerprint(receipt["version"]), review["revision"])
        self.assertEqual(receipt["version"]["candidate"]["commit"], record["commit"])
        job = self.run_publication_job()
        self.assertEqual(job["state"], "completed", job["result"])
        push = self.store.setting("delivery-push:" + self.identifier)
        head = git(self.remote.bare, "rev-parse", "refs/heads/" + push["branch"])
        self.assertEqual(head, review["commit"])
        self.assertEqual(self.read("run" + self.query)["delivery_record"]["receipt"]["head"], head)
        self.assert_original_evidence()

    def test_sealed_evidence_and_directory_boundary_and_concurrent_drift(self):
        review = self.replay()["candidate_review"]
        record = self.record()
        directory = Path(record["directory"])
        evidence = directory / "replay-evidence.json"
        sealed = evidence.read_bytes()
        route = "patch" + self.query + "&revision=" + review["revision"]
        evidence.unlink()
        self.rejected(route, 404, "candidate_artifact_missing")
        evidence.write_text("{}")
        self.rejected(route, 409, "candidate_evidence_mismatch")
        self.rejected("deliver", 409, "candidate_evidence_mismatch",
                      {"run": self.identifier, "revision": review["revision"]})
        evidence.write_bytes(sealed)
        repo = directory / "candidate"
        git(repo, "update-ref", record["ref"], self.current)
        self.rejected(route, 409, "candidate_evidence_mismatch")
        git(repo, "update-ref", record["ref"], record["commit"])
        target = directory.rename(self.root / "outside")
        directory.symlink_to(target, target_is_directory=True)
        self.rejected(route, 409, "candidate_evidence_mismatch")
        directory.unlink()
        target.rename(directory)

        def advance(*args, **kwargs):
            self.assertTrue(kwargs["local_only"])
            self.assertEqual(self.store.wal_diagnostics()["active_snapshots"], 0)
            if "diff" in args:
                self.store.execute("UPDATE tasks SET body=body||' updated' WHERE id=?", (self.task["id"],))
            return git(*args, **kwargs)

        with patch.object(candidate_artifacts, "git", side_effect=advance):
            self.rejected(route + "&offset=0", 409, "candidate_revision_conflict")
        drifted = self.read("run" + self.query)["delivery_record"]
        self.assertFalse(drifted["can_approve"])
        self.rejected("deliver", 409, "candidate_revision_conflict",
                      {"run": self.identifier, "revision": drifted["revision"]})
        self.assertEqual(self.remote.pushes, 0)

    def test_original_missing_tamper_batch_and_transaction_race(self):
        # Start from the verified original before its first manual grant.
        self.store.execute("DELETE FROM settings WHERE key=?", ("delivery-approval:" + self.identifier,))
        self.store.execute("DELETE FROM tasks WHERE id=?", (self.approval,))
        review = self.read("run" + self.query)["candidate_review"]
        route = "patch" + self.query + "&revision=" + review["revision"]
        grant = {"run": self.identifier, "revision": review["revision"]}
        preview = batch(self.runtime, self.project_id, [self.task["id"]], "approve")
        self.assertEqual(preview["candidates"][0]["revision"], review["revision"])
        original_version = self.read(route + "&offset=0")["version"]
        self.artifact.touch()
        self.assertEqual(self.read(route + "&offset=2")["version"], original_version)
        self.artifact.unlink()
        self.rejected(route, 404, "candidate_artifact_missing")
        self.rejected("deliver", 404, "candidate_artifact_missing", grant)
        self.artifact.write_text(self.patch + "\nextra\n")
        self.rejected(route + "&offset=2", 409, "candidate_evidence_mismatch")
        self.rejected(route, 409, "candidate_evidence_mismatch")
        self.rejected("deliver", 409, "candidate_evidence_mismatch", grant)
        attempt = batch(self.runtime, self.project_id, [self.task["id"]], "approve", "tamper",
                        preview=False, expected=preview["revision"])
        self.assertEqual(attempt["receipts"][0]["state"], "rejected")
        self.artifact.write_text(self.patch + "\n")

        deliver = self.runtime._deliver

        def journal_before_write(*args):
            self.store.put_setting("delivery-push:" + self.identifier, {})
            return deliver(*args)

        with patch.object(self.runtime, "_deliver", side_effect=journal_before_write):
            self.rejected("deliver", 409, "candidate_revision_conflict", grant)
        self.rejected("deliver", 409, "candidate_revision_conflict", grant)
        self.assertIsNone(self.store.one("SELECT id FROM tasks WHERE source='system_publish'"))


class SensitiveReview(ReviewHTTP, unittest.TestCase):
    def setUp(self):
        runtime_tests.RuntimeTest.setUp(self)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.runtime.close)
        self.start_server()

    def test_real_sensitive_change_releases_only_this_patch_for_checks(self):
        class SensitiveEdit(runtime_tests.FakeAgent):
            version = "first"

            def invoke(self, role, prompt, workspace, *args, **kwargs):
                result = super().invoke(role, prompt, workspace, *args, **kwargs)
                if role == "planning":
                    result["scope"].append("auth.py")
                if role == "implementation":
                    (workspace / "auth.py").write_text("MODE = '" + self.version + "'\n")
                return result

        self.runtime.agent = SensitiveEdit()
        task, run = runtime_tests.RuntimeTest.claim(self)
        self.runtime.process(run)
        query = "?id=" + run["id"]
        first = self.read("run" + query + "&desktop=1")
        self.assertEqual(first["state"], "blocked", first["result"])
        self.assertIsNone(first["delivery_record"])
        review = first["candidate_review"]
        self.assertTrue(review["can_review"])
        self.assertEqual((review["kind"], review["paths"]), ("static_review", ["auth.py"]))
        self.rejected("patch" + query, 428, "candidate_revision_required")
        patch_bytes = self.read("patch" + query + "&revision=" + review["revision"])
        self.assertIn(b"MODE = 'first'", patch_bytes)
        self.assertEqual(fingerprint(patch_bytes.decode().removesuffix("\n")), review["patch_hash"])
        self.rejected("deliver", 409, "candidate_revision_conflict", {"run": run["id"], "revision": review["revision"]})
        body = {"task": task, "candidate_review": run["id"], "reason": "Checked auth.py"}
        retry = "retry?revision=" + review["revision"]
        self.assertEqual(self.request("/api/" + retry, {**body, "reason": " "}).status, 400)
        self.rejected("retry?revision=old", 409, "candidate_revision_conflict", body)
        artifact = Path(first["path"]) / "candidate.patch"
        artifact.write_bytes(patch_bytes + b"changed")
        self.rejected(retry, 409, "candidate_evidence_mismatch", body)
        self.assertIsNone(self.store.setting("candidate-risk-approved:" + task))
        artifact.write_bytes(patch_bytes)
        self.assertTrue(self.read(retry, body)["saved"])
        self.assertEqual(self.store.setting("candidate-risk-approved:" + task)["token"],
                         first["result"]["candidate_static_review"]["approval"])
        self.assertIsNone(self.store.one("SELECT id FROM tasks WHERE source='system_publish'"))
        # Evict the saved implementation so the next attempt produces a different real patch.
        self.store.execute("DELETE FROM stages WHERE run=? AND stage='implementation'", (run["id"],))
        self.runtime.agent.version = "second"
        next_run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(next_run)
        changed = self.read("run?id=" + next_run["id"])
        self.assertEqual(changed["state"], "blocked", changed["result"])
        self.assertNotEqual(review["patch_hash"], changed["candidate_review"]["patch_hash"])
        self.assertNotEqual(review["revision"], changed["candidate_review"]["revision"])
        self.rejected(retry, 409, "candidate_revision_conflict", body)
        self.assertFalse(any(role == "review" for role, _ in self.runtime.agent.roles))
        # The accepted, unchanged retry runs the real checks and reaches a separate PR gate.
        body["candidate_review"] = next_run["id"]
        self.assertTrue(self.read("retry", body)["saved"])
        approved_run = self.store.claim(self.project, self.runtime.config(self.project))
        self.runtime.process(approved_run)
        verified = self.read("run?id=" + approved_run["id"])
        self.assertEqual(verified["state"], "awaiting_approval", verified["result"])
        self.assertEqual(verified["result"]["evaluation"]["decision"], "pass")
        self.assertEqual(verified["candidate_review"]["patch_hash"], changed["candidate_review"]["patch_hash"])
        self.assertNotEqual(verified["delivery_record"]["revision"], changed["candidate_review"]["revision"])
        self.assertIsNone(self.store.one("SELECT id FROM tasks WHERE source='system_publish'"))
