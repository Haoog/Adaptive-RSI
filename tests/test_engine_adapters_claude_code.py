import copy
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from adaptive_rsi.agent import CodexAgent
from adaptive_rsi.catalog import list_models
from adaptive_rsi.config import DEFAULTS, validate
from adaptive_rsi.engine_adapters import CLAUDE_TOKEN, ENGINES, EngineError, engine_for
from adaptive_rsi.model_center import CenterError, compile_preset, discover
from adaptive_rsi.process import Cancelled
from adaptive_rsi.provider_health import ModelFailure
from adaptive_rsi.runtime import Runtime
from adaptive_rsi.store import Store


def response(**fields):
    envelope = {"type": "result", "subtype": "success", "is_error": False,
                "result": '{"findings":[]}', "usage": {"input_tokens": 3, "output_tokens": 7,
                "cache_creation_input_tokens": 5, "cache_read_input_tokens": 2}, **fields}
    return {"exit_code": 0, "stdout": json.dumps(envelope), "stderr": "", "error": None}


class AdapterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "snapshot"
        self.workspace.mkdir()
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.agent = CodexAgent(self.store)
        self.route = {"provider": "claude_code", "model": "sonnet", "effort": "default", "fallback": None}
        self.config = validate({"models": {"analysis": self.route}, "deadlines": {"model_seconds": 321}})
        for mock in [patch.dict(os.environ, {CLAUDE_TOKEN: "only-for-the-cli", "ANTHROPIC_API_KEY": "http-secret"}),
                     patch("adaptive_rsi.model_center._cli_path", return_value="/trusted/claude"),
                     patch("platform.system", return_value="Darwin"),
                     patch("adaptive_rsi.process.Sandbox.worker", side_effect=lambda argv, *a, **k: argv)]:
            mock.start()
            self.addCleanup(mock.stop)
        spawn = patch("subprocess.Popen", side_effect=AssertionError("No real subprocess"))
        self.spawn = spawn.start()
        self.addCleanup(spawn.stop)
        mock = patch("adaptive_rsi.cli_worker.run_process", return_value=response())
        self.execute = mock.start()
        self.addCleanup(mock.stop)

    def invoke(self, role="analysis", cancel=None):
        self.config["models"][role] = self.route
        return self.agent.invoke(role, "private prompt", self.workspace, "project", "run", self.config, cancel)

    def test_registry_is_explicit_and_unknown_protocol_fails_closed(self):
        for adapter in ENGINES.values():
            self.assertTrue(all(callable(getattr(adapter, f)) for f in
                                ("discover", "diagnose", "catalog", "invoke", "cancel")))
            self.assertEqual(set(adapter.capabilities), {"structured_output", "event_granularity", "tool_restriction",
                                                          "isolation", "usage_visibility", "allowed_roles"})
        self.config["providers"] = [{"id": "future", "protocol": "future"}]
        self.route["provider"] = "future"
        with patch("adaptive_rsi.native.NativeAgent.invoke") as native, self.assertRaisesRegex(EngineError, "unsupported_protocol"):
            self.invoke()
        native.assert_not_called()
        self.execute.assert_not_called()

    def test_discovery_and_credentials_are_separate(self):
        http = {"id": "anth", "name": "HTTP", "env_key": "ANTHROPIC_API_KEY",
                "protocol": "anthropic", "base_url": "https://example.org/v1", "credential": "env"}
        runtime = Runtime(self.store)
        runtime.configure({"providers": [http]})
        with patch("adaptive_rsi.model_center._local_catalog", return_value=None), patch("adaptive_rsi.catalog.http_models") as network:
            found = discover(self.store, self.config)
            cli = next(i for i in found["items"] if i.get("protocol") == "claude_code")
            self.assertTrue(cli["execution_ready"])
            self.assertEqual(cli["write_status"], "write_not_enabled")
            self.assertIn("planner", cli["capabilities"]["allowed_roles"])
            self.assertNotIn("implementation", cli["capabilities"]["allowed_roles"])
            self.assertNotIn("http-secret", json.dumps(found))
            self.assertNotIn("only-for-the-cli", json.dumps(found))
            self.assertTrue(list_models("claude_code")["models"])
            network.assert_not_called()
        with self.assertRaisesRegex(ValueError, "reserved"):
            validate({"providers": [{**http, "env_key": CLAUDE_TOKEN}]})
        del os.environ[CLAUDE_TOKEN]
        diagnosis = runtime.model_center.diagnose("claude_code", "sonnet")
        self.assertEqual(diagnosis["credential_status"], "missing")
        self.assertEqual(diagnosis["billing_source"], "claude_code_session")
        self.assertEqual(runtime.model_center.diagnose("anth", "sonnet")["credential_status"], "configured")
        with self.assertRaisesRegex(ModelFailure, CLAUDE_TOKEN):
            self.invoke()
        self.execute.assert_not_called()

    def test_read_only_worker_and_usage(self):
        self.assertEqual(self.invoke(), {"findings": []})
        args, kwargs = self.execute.call_args
        argv = args[0]
        self.assertEqual(argv[1:6], ["-p", "--output-format", "json", "--permission-mode", "plan"])
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Glob,Grep")
        self.assertIn("--strict-mcp-config", argv)
        self.assertNotIn("private prompt", argv)
        self.assertEqual(kwargs["input_data"], b"private prompt")
        self.assertEqual(kwargs["timeout"], 321)
        self.assertNotIn("ANTHROPIC_API_KEY", kwargs["env"])
        self.assertEqual(kwargs["env"][CLAUDE_TOKEN], "only-for-the-cli")
        self.assertFalse(Path(kwargs["env"]["HOME"]).exists())
        call = self.store.one("SELECT * FROM calls")
        self.assertEqual((call["state"], call["tokens"], call["remote_attempt"], call["unit"]),
                         ("completed", 17, 1, "claude_code_session"))
        self.spawn.assert_not_called()

    def test_structured_output_and_schema_validation(self):
        self.execute.return_value = response(structured_output={"findings": []}, result="")
        self.assertEqual(self.invoke("discovery"), {"findings": []})
        for result in [response(structured_output={"findings": [1]}), response(result="{}"),
                       response(is_error=True), {**response(), "stdout": "not JSON"}]:
            self.execute.return_value = result
            with self.assertRaises(ModelFailure):
                self.invoke()
        self.assertEqual(len(self.store.query("SELECT * FROM calls WHERE state='failed'")), 4)

    def test_cancel_retains_usage_and_timeout_is_classified(self):
        signal = threading.Event()
        engine_for("claude_code").cancel(signal)
        with self.assertRaises(Cancelled):
            self.invoke(cancel=signal.is_set)
        self.execute.assert_not_called()
        self.execute.side_effect = Cancelled("stop", response())
        with self.assertRaises(Cancelled):
            self.invoke()
        self.assertEqual(self.store.one("SELECT tokens,state FROM calls"), {"tokens": 17, "state": "failed"})
        self.execute.side_effect = None
        self.execute.return_value = {**response(), "error": "Command timed out", "exit_code": -1}
        with self.assertRaises(ModelFailure) as problem:
            self.invoke()
        self.assertEqual(problem.exception.code, "timeout")

    def test_write_roles_blocked_before_spawn_and_reservation(self):
        for role in ("implementation", "implementer", "unknown_role"):
            with self.assertRaisesRegex(EngineError, "write_not_enabled"):
                self.invoke(role)
        for route in [self.route, {**DEFAULTS["models"]["implementation"], "fallback": self.route}]:
            with self.assertRaisesRegex(ValueError, "write_not_enabled"):
                validate({"models": {"implementation": route}})
        with self.assertRaisesRegex(CenterError, "write_not_enabled"):
            compile_preset("balanced", {"provider": "claude_code", "model": "sonnet"}, copy.deepcopy(DEFAULTS))
        self.assertFalse(self.store.query("SELECT * FROM calls"))
        self.execute.assert_not_called()

    def test_docker_snapshot_is_read_only_with_stdin_and_private_home(self):
        self.config["sandbox"]["backend"] = "docker"
        self.execute.side_effect = [{"exit_code": 0}, response(), {"exit_code": 0}]
        self.invoke()
        argv = self.execute.call_args_list[1].args[0]
        self.assertEqual(argv[:3], ["docker", "run", "-i"])
        self.assertIn("claude", argv)
        mounts = [argv[i+1] for i,arg in enumerate(argv) if arg == "--mount"]
        self.assertIn("readonly", mounts[0])
        self.assertIn("/.rsi-agent/home-", mounts[1])
        self.assertNotIn("only-for-the-cli", str(argv))
        self.assertNotIn("ANTHROPIC_API_KEY", argv)
        self.assertEqual(self.execute.call_args_list[1].kwargs["input_data"], b"private prompt")
        self.assertIn("--force", self.execute.call_args_list[-1].args[0])

    def test_bad_write_fallback_refused_even_if_primary_is_ready(self):
        self.config["models"]["implementation"] = {**DEFAULTS["models"]["implementation"],
                                                     "fallback": self.route}
        with self.assertRaisesRegex(EngineError, "write_not_enabled"):
            self.agent.invoke("implementation", "task", self.workspace, "p", "r", self.config)
        self.execute.assert_not_called()

    def test_cancellation_result_redacts_oauth_token(self):
        outcome = response()
        outcome["stderr"] = os.environ[CLAUDE_TOKEN]
        self.execute.side_effect = Cancelled("stop", outcome)
        with self.assertRaises(Cancelled) as error:
            self.invoke()
        self.assertNotIn(os.environ[CLAUDE_TOKEN], str(error.exception.result))
