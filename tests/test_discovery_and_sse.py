"""Phase A contracts, using only temporary projects and simulated catalogs."""
import copy
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from adaptive_rsi import model_center
from adaptive_rsi.config import DEFAULTS, merge, validate
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.server import Server
from adaptive_rsi.store import Store
from tests.test_runtime import fixture


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)

    def test_read_only_bounded_catalogs_cli_and_environment(self):
        connections = {}
        secret = "never-include-this-secret"

        def connect(host, port, timeout):
            self.assertEqual(host, "127.0.0.1")
            self.assertLessEqual(timeout, 1.5)
            con = connections[port] = MagicMock()
            response = con.getresponse.return_value.__enter__.return_value
            response.status = 302 if port == 1234 else 200
            response.read.return_value = json.dumps({
                "models": [{"name": "local:1"}], "data": [{"id": "test/" + str(i), "note": secret}
                                                         for i in range(60)]}).encode()
            return con

        for name in ("codex", "opencode", "claude", "pi"):
            cli = self.root / name
            cli.write_text("#!/bin/sh\nexit 1\n")
            cli.chmod(0o700)
        env = {"PATH": "." + os.pathsep + str(self.root), "OPENAI_API_KEY": secret,
               "HTTP_PROXY": "http://proxy.invalid/", "UNRELATED_KEY": secret}
        with patch.dict(os.environ, env, clear=True), patch("subprocess.Popen") as spawn, \
                patch("adaptive_rsi.model_center.http.client.HTTPConnection", side_effect=connect) as client, \
                patch.object(model_center.CodexAgent, "invoke") as invoke, \
                patch.object(model_center.Credentials, "get") as get:
            before = self.store.query("SELECT * FROM settings")
            result = model_center.discover(self.store, DEFAULTS)
            self.assertEqual(result, model_center.discover(self.store, DEFAULTS))
            self.assertEqual(client.call_count, 3)
            model_center.discover(self.store, DEFAULTS, force=True)
            self.assertEqual(client.call_count, 6)
            self.assertEqual(before, self.store.query("SELECT * FROM settings"))
            for mocked in (spawn, invoke, get):
                mocked.assert_not_called()
        self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(set(connections), {11434, 1234, 3425})
        for port, con in connections.items():
            con.request.assert_called_once_with("GET", "/api/tags" if port == 11434 else "/v1/models",
                                                 headers={"Accept": "application/json"})
        items = {item["id"]: item for item in result["items"]}
        self.assertEqual({i["id"] for i in items.values() if i["kind"] == "env"},
                         {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY",
                          "OPENROUTER_API_KEY", "OPENCODE_API_KEY"})
        self.assertTrue(items["OPENAI_API_KEY"]["present"])
        self.assertFalse(items["GEMINI_API_KEY"]["present"])
        self.assertEqual(items["ollama"]["models"], ["local:1"])
        self.assertFalse(items["lmstudio"]["present"])
        self.assertEqual(len(items["magpie"]["models"]), 24)
        for name in ("claude", "pi", "codex", "opencode"):
            item = items[name]
            self.assertEqual(item["path"], str((self.root / name).resolve()))
            self.assertEqual(item["login_status"], "unknown")
            if name in ("pi", "claude"):
                self.assertFalse(item["execution_ready"])
                self.assertEqual(item["status"], "detected_not_enabled")

    def test_cli_path_rejects_managed_projects_and_writable_shims(self):
        shim = self.root / "codex"
        shim.write_text("#!/bin/sh\nexit 1\n")
        shim.chmod(0o777)
        with patch.dict(os.environ, {"PATH": str(self.root)}):
            self.assertIsNone(model_center._cli_path("codex", set()))
            shim.chmod(0o700)
            self.assertIsNone(model_center._cli_path("codex", {self.root.resolve()}))
            self.assertEqual(model_center._cli_path("codex", set()), str(shim.resolve()))

    def test_catalog_restricts_effort_and_rejects_disabled_models(self):
        provider = model_center.BUILTINS[0]
        key = "model-center:global:openai:" + model_center.provider_identity(provider)
        self.store.put_setting(key, {"models": [
            {"id": "gpt-6-luna", "efforts": ["low", "high"], "unit_price": 0},
            {"id": "disabled", "enabled": False}]})
        selection = {"provider": "openai", "model": "gpt-6-luna"}
        request = {"preset": "deep_flagship", "selection": selection}
        preview = model_center.preview(self.store, DEFAULTS, request)
        self.assertTrue(preview["price_known"])
        self.assertEqual(preview["models"]["planning"]["effort"], "high")
        selection["model"] = "disabled"
        with self.assertRaises(model_center.CenterError):
            model_center.preview(self.store, DEFAULTS, request)
        selection.update(model="gpt-6-luna", delivery={"auto_merge": True})
        with self.assertRaises(model_center.CenterError):
            model_center.preview(self.store, DEFAULTS, request)

    def test_presets_use_real_route_keys_and_only_supported_efforts(self):
        config = copy.deepcopy(DEFAULTS)
        for preset, expected in [("fast_saver", "medium"), ("balanced", "high"), ("deep_flagship", "max")]:
            result = model_center.compile_preset(preset, {"provider": "openai", "model": "gpt-6-luna"}, config)
            self.assertEqual(set(result["models"]), set(DEFAULTS["models"]))
            self.assertEqual(set(result["diff"]), {"planner", "implementer", "reviewer", "analyzer", "evolution"})
            self.assertEqual(result["models"]["planning"]["effort"], expected)
            for item in result["diff"].values():
                self.assertIn(item["after"]["effort"], item["supported_efforts"])
                self.assertFalse(item["price_known"])
            validate(merge(config, result["values"]))
            self.assertEqual(set(result["values"]), {"models"})
        self.assertEqual(config, DEFAULTS)
        result = model_center.compile_preset("fast_saver", {"provider": "openai", "model": "gpt-6-luna",
            "economy": {"provider": "ollama", "model": "local:1"}}, config)
        self.assertEqual(result["models"]["analysis"]["effort"], "default")
        self.assertEqual(result["models"]["evolution"]["provider"], "ollama")
        with self.assertRaises(model_center.CenterError):
            model_center.compile_preset("balanced", {"provider": "pi", "model": "unknown"}, config)

    def test_preset_cross_review_and_single_eligible_model(self):
        seed = {"provider": "openai", "model": "gpt-6-luna"}
        catalogs = {"openai": {"gpt-6-luna": {}, "off": {"enabled": False}, "gone": {"missing": True}},
                    "opencode": {"bad": {}, "photo/image": {"kind": "image"}}}
        for preset in ("balanced", "deep_flagship"):
            single = model_center.compile_preset(preset, seed, DEFAULTS, catalogs=catalogs)["models"]
            self.assertEqual(single["review"], single["implementation"])
            mixed = model_center.compile_preset(preset, seed, DEFAULTS, catalogs={
                **catalogs, "openai": {"gpt-6.1-sol": {}}, "claude_code": {"sonnet": {}}})["models"]
            self.assertEqual(mixed["implementation"]["model"], seed["model"])
            self.assertEqual(mixed["review"], {"provider": "claude_code", "model": "sonnet",
                                               "effort": "default", "fallback": None})
            same_engine = model_center.compile_preset(preset, seed, DEFAULTS, catalogs={
                "openai": {"gpt-6.1-sol": {}}})["models"]
            self.assertEqual(same_engine["review"]["model"], "gpt-6.1-sol")

    def test_saver_uses_price_lightweight_and_local_candidates_without_inference(self):
        seed = {"provider": "openai", "model": "gpt-6-luna"}
        for options, expected in [
            ({"openai": {"regular": {}, "gpt-mini": {}}}, "gpt-mini"),
            ({"openai": {"standard": {"unit_price": 5}, "free": {"unit_price": 0}}}, "free"),
            ({"ollama": {"local:3b": {}}, "openai": {"gpt-mini": {}}}, "local:3b"),
        ]:
            result = model_center.compile_preset("fast_saver", seed, DEFAULTS, catalogs=options)
            for key in ("analysis", "evolution"):
                self.assertEqual(result["models"][key]["model"], expected)
            self.assertEqual(result["models"]["implementation"]["model"], seed["model"])
            self.assertFalse(result["paid_probe"])

    def test_role_overrides_keep_effort_and_backup_and_enforce_write_roles(self):
        seed = {"provider": "openai", "model": "gpt-6-luna"}
        review = {**seed, "effort": "low", "fallback": {"provider": "pi", "model": "opus", "effort": "default"}}
        catalogs = {"ollama": {"lite": {}}}
        for selection in ({**seed, "reviewer": review}, {**seed, "roles": {"review": review}}):
            result = model_center.compile_preset("balanced", selection, DEFAULTS, catalogs=catalogs)
            self.assertEqual(result["models"]["review"], review)
            self.assertIsNot(result["models"]["review"]["fallback"], review["fallback"])
        for provider in ("pi", "claude_code"):
            cli = {"provider": provider, "model": "opus", "effort": "default"}
            for route in (cli, {**seed, "fallback": cli}):
                with self.assertRaisesRegex(model_center.CenterError, "write_not_enabled"):
                    model_center.compile_preset("balanced", seed, DEFAULTS, roles={"implementer": route})
                enabled = merge(DEFAULTS, {"cli_writes": {provider: True}})
                model_center.compile_preset("balanced", seed, enabled, roles={"implementation": route})
        for override in ({"nobody": review}, {"reviewer": {**seed, "secret": "bad"}},
                         {"analysis": {**seed, "fallback": review}}):
            with self.assertRaises(model_center.CenterError):
                model_center.compile_preset("balanced", seed, DEFAULTS, roles=override)

    def test_preview_uses_discovered_and_saved_models_without_fetching(self):
        seed = {"provider": "openai", "model": "gpt-6-luna"}
        config = merge(DEFAULTS, {"providers": [{"id": "partner", "name": "Partner", "protocol": "responses",
                                               "base_url": "https://example.invalid", "env_key": ""}]})
        self.store.put_setting("model-preferences:global:partner", {"models": [{"id": "other"}]})
        with patch.object(model_center, "_cli_path", return_value=None), \
                patch.object(model_center, "_local_catalog", side_effect=[["local:3b"], None, None]):
            model_center.discover(self.store, config)
        with patch.object(model_center, "_local_catalog") as fetch, patch.object(model_center.CodexAgent, "invoke") as invoke:
            balanced = model_center.preview(self.store, config, {"preset": "balanced", "selection": seed})
            self.assertEqual(balanced["models"]["review"]["provider"], "partner")
            config["providers"][0]["env_key"] = "MISSING_FIXTURE_TOKEN"
            with patch.dict(os.environ, {}, clear=True):
                alternate = model_center.preview(self.store, config, {"preset": "balanced", "selection": seed})
            self.assertEqual(alternate["models"]["review"]["provider"], "ollama")
            fast = model_center.preview(self.store, config, {"preset": "fast_saver", "selection": seed})
            self.assertEqual(fast["models"]["analysis"]["provider"], "ollama")
            fetch.assert_not_called()
            invoke.assert_not_called()

    def test_atomic_changes_and_rollback(self):
        with self.store.connect() as db:
            db.execute("INSERT INTO projects VALUES ('p','p','/p','{}',1,0)")
            db.execute("INSERT INTO runs(id,project,state) VALUES ('aa','p','planning')")
            db.execute("INSERT INTO phase_times(run,phase,started) VALUES ('aa','planning',1)")
            db.execute("INSERT INTO calls(id,run,project,role,state) VALUES ('id','aa','p','planning','reserved')")
            db.execute("UPDATE calls SET state='completed',tokens=4,seconds=.32 WHERE id='id'")
            db.execute("INSERT INTO learning_candidates(id,project,branch,category,commit_sha,paths_json,rule,"
                       "reason,validation_gap,evidence_json,status,created,updated) VALUES "
                       "('l','p','main','scope_shrink','abc','[]','private','private','','{}','pending',1,1)")
            db.execute("INSERT INTO project_knowledge(id,project,branch,kind,title,content,scope_json,provenance_json,"
                       "validity_json,risk_level,status,created,updated) VALUES "
                       "('k','p','main','repository_fact','private','private','{}','{}','{}','low','confirmed',1,1)")
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 6)
        rows = self.store.events_since(0, "p")
        self.assertEqual([r["kind"] for r in rows], ["run", "phase", "call", "call", "learning", "knowledge"])
        self.assertEqual(rows[3]["duration_ms"], 320)
        self.assertNotIn("private", str(self.store.query("SELECT * FROM events")))
        with self.assertRaises(RuntimeError), self.store.connect() as db:
            db.execute("UPDATE learning_candidates SET status='ignored'")
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 7)
            raise RuntimeError("rollback")
        self.assertEqual(rows, self.store.events_since(0, "p"))


class ServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "state")
        self.runtime = Runtime(self.store)
        self.addCleanup(self.runtime.close)
        self.server = Server(self.runtime)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True).start()

    def request(self, path, body=None, **extra):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        self.addCleanup(conn.close)
        headers = {"Cookie": self.server.cookie + "=" + self.server.token, "Origin": self.server.origin,
                   "X-RSI-CSRF": self.server.csrf, "Content-Type": "application/json", **extra}
        conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), headers)
        response = conn.getresponse()
        self.addCleanup(response.close)
        return response

    def test_preview_is_csrf_guarded_read_only_then_saves_once(self):
        path = "/api/models/preset/preview"
        body = {"selection": {"provider": "magpie", "model": "fixture/model"}, "preset": "balanced"}
        before = self.store.query("SELECT * FROM settings")
        with patch.object(model_center.CodexAgent, "invoke") as invoke, \
                patch.object(model_center, "_local_catalog", return_value=[]):
            self.assertFalse(json.load(self.request("/api/models/discover"))["paid_probe"])
            self.assertEqual(self.request(path, body, **{"X-RSI-CSRF": ""}).status, 403)
            preview = json.load(self.request(path, body))
            invoke.assert_not_called()
        self.assertEqual(before, self.store.query("SELECT * FROM settings"))
        self.assertEqual(len(preview["diff"]), 5)
        payload = {"values": preview["values"], "revision": preview["revision"]}
        self.assertEqual(self.request("/api/config", payload).status, 200)
        self.assertEqual(self.runtime.config()["models"], preview["models"])
        self.assertEqual(self.request("/api/config", payload).status, 400)

    def test_matrix_preview_preserves_all_routes_and_rejects_stale_save(self):
        roles = copy.deepcopy(DEFAULTS["models"])
        roles["analysis"] = {"provider": "ollama", "model": "mini", "effort": "default", "fallback": None}
        roles["review"]["fallback"] = {"provider": "pi", "model": "opus", "effort": "default"}
        with patch.object(model_center.CodexAgent, "invoke") as invoke:
            preview = json.load(self.request("/api/models/preset/preview", {
                "preset": "deep_flagship", "selection": {"roles": roles}}))
            self.assertEqual(preview["values"], {"models": roles})
            payload = {"revision": preview["revision"], "values": preview["values"]}
            self.assertEqual(self.request("/api/config", payload).status, 200)
            self.assertEqual(self.runtime.config()["models"], roles)
            self.assertEqual(self.request("/api/config", payload).status, 400)
            invoke.assert_not_called()

    def test_project_preview_and_duplicate_leave_paused(self):
        root = fixture(self.root / "repo")
        data = {"path": str(root / "tests" / "..")}
        preview = json.load(self.request("/api/projects/preview", data))
        self.assertEqual(preview["path"], str(root.resolve()))
        self.assertFalse(preview["existing"])
        self.assertFalse(self.store.query("SELECT id FROM projects"))
        result = json.load(self.request("/api/projects", {**data, "enabled": False}))
        self.assertTrue(result["paused"])
        self.assertTrue(json.load(self.request("/api/projects/preview", data))["existing"])

    def test_static_csp_no_traversal_and_legacy_root(self):
        dist = self.server.desktop_root = self.root / "dist"
        self.assertEqual(self.request("/desktop/").status, 404)
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("fixture")
        (dist / "assets/test.js").write_text("js")
        (self.root / "private").write_text("secret")
        (dist / "escape").symlink_to(self.root / "private")
        self.assertEqual(self.request("/desktop").getheader("Location"), "/desktop/")
        response = self.request("/desktop/")
        self.assertEqual(response.read(), b"fixture")
        self.assertIn("script-src 'self'", response.getheader("Content-Security-Policy"))
        self.assertEqual(self.request("/desktop/assets/test.js").read(), b"js")
        for name in ("../private", "%2e%2e%2fprivate", "escape", "%5C..%5Cprivate", "//private", "%00"):
            self.assertEqual(self.request("/desktop/" + name).status, 404)
        self.assertIn(b"app.js", self.request("/").read())

    def frame(self, response):
        lines = []
        while True:
            line = response.readline()
            self.assertTrue(line, "stream closed")
            if line == b"\n":
                return b"".join(lines).decode()
            lines.append(line)

    def test_resume_forward_merge_filter_and_redaction(self):
        for p in ("p", "other", "p", "p"):
            self.store.event("phase", "secret", p, data={"stage": "planning", "prompt": "secret"})
        for state in ("started", "completed"):
            self.store.event("native_tool", "secret", "p", data={
                "state": state, "tool": "read_file", "invocation": "secret", "seconds": .4, "role": "review"})
        stream = self.request("/api/events/stream?project=p&since=6", **{"Last-Event-ID": "1"})
        self.assertIn("text/event-stream", stream.getheader("Content-Type"))
        snapshot = self.frame(stream)
        self.assertIn("event: snapshot", snapshot)
        self.assertIn(self.store.runtime_epoch, snapshot)
        self.assertIn('"latest_seq": 6', snapshot)
        frames = [self.frame(stream) for _ in range(3)]
        self.assertEqual([frame.splitlines()[0] for frame in frames], ["id: 4", "id: 5", "id: 6"])
        self.assertNotIn("secret", str(frames))
        self.assertIn('"tool": "read_file"', frames[1])
        self.store.event("secret", "secret", "p", data={"stage": "secret", "tool": "secret"})
        self.assertNotIn("secret", self.frame(stream))

    def test_resync_and_heartbeat(self):
        for _ in range(3):
            self.store.event("project", "private")
        self.store.execute("DELETE FROM events WHERE seq<3")
        for query in ("since=0", "since=4", "runtime_epoch=previous"):
            stream = self.request("/api/events/stream?" + query)
            self.assertIn("event: snapshot", self.frame(stream))
            self.assertIn("event: resync", self.frame(stream))
            stream.close()
        with patch("adaptive_rsi.server.STREAM_HEARTBEAT", .02):
            stream = self.request("/api/events/stream")
            self.frame(stream)
            self.assertEqual(self.frame(stream), ": heartbeat\n")
            self.store.runtime_epoch = "changed"
            self.assertIn("event: resync", self.frame(stream))

    def test_rotation_closes_an_idle_stream_and_rejects_the_old_session(self):
        token = self.server.token
        stream = self.request("/api/events/stream")
        self.assertIn("event: snapshot", self.frame(stream))
        self.server.rotate_session()
        self.assertEqual(stream.read(), b"")
        self.assertEqual(self.request("/api/events/stream", Cookie=self.server.cookie + "=" + token).status, 401)

    def test_private_tool_history_is_projected_and_bounded(self):
        run = "1234567890abcdef"
        with self.store.connect() as db:
            db.execute("INSERT INTO projects VALUES ('p','p','/p','{}',1,0)")
            db.execute("INSERT INTO runs(id,project,state,config,started) VALUES (?,'p','planning','{}',0)", (run,))
            db.executemany("INSERT INTO events(project,run,kind,message,data,created) "
                           "VALUES ('p',?,'native_tool','private',?,?)",
                           [(run, json.dumps({"state": "completed", "tool": "read_file", "role": "planning",
                                               "invocation": "private", "prompt": "private", "seconds": .01}), i)
                            for i in range(513)])
        data = json.load(self.request("/api/run?tools=1&id=" + run))
        self.assertTrue(data["tools_truncated"])
        self.assertEqual(len(data["tools"]), 512)
        self.assertEqual(data["tools"][0]["created"], 1)
        self.assertEqual(data["tools"][-1]["duration_ms"], 10)
        self.assertNotIn("private", str(data["tools"]))
        self.assertNotIn("tools", json.load(self.request("/api/run?id=" + run)))

    def test_auth_capacity_and_disconnect(self):
        path = "/api/events/stream"
        self.assertEqual(self.request(path, Cookie="").status, 401)
        self.assertEqual(self.request(path, Origin="https://invalid.example").status, 403)
        self.assertEqual(self.request(path + "?since=-1").status, 400)
        connections = [self.request(path) for _ in range(8)]
        for response in connections:
            self.assertIn("event: snapshot", self.frame(response))
        self.assertEqual(self.request(path).status, 429)
        self.assertEqual(self.request("/api/health").status, 200)
        for response in connections:
            response.close()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and (self.server._stream_gate._value != 8 or
                                               self.server._connection_gate._value != 64):
            time.sleep(.01)
        self.assertEqual(self.server._stream_gate._value, 8)
        self.assertEqual(self.server._connection_gate._value, 64)
