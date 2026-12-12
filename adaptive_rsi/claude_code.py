"""Claude Code print-mode worker. No host profile, HTTP key, or write tools."""
import json
import os
from pathlib import Path
import platform
import time

from .agent import SCHEMAS, validate_output
from .cli_worker import cli_home, run_cli
from .engine_adapters import CLAUDE_TOKEN, EngineError, engine_for
from .process import Cancelled, capture_cancel
from .provider_health import ModelFailure, cli_failure
from .usage import native_usage


ALIASES = {"planner": "planning", "reviewer": "review", "risk_review": "review",
           "analyzer": "analysis", "discovery": "analysis"}


def invoke(store, role, prompt, workspace, project, run, config, route, cancel, protected):
    from .model_center import _cli_path
    adapter = engine_for("claude_code")
    adapter.require_role(role)
    if cancel and cancel():
        raise Cancelled("Claude Code cancelled")
    if route.get("effort", "default") != "default":
        raise EngineError("default_effort_required", adapter.protocol)
    token = os.environ.get(CLAUDE_TOKEN)
    if not token:
        raise ModelFailure("Missing " + CLAUDE_TOKEN, "auth")
    binary = adapter.binary
    if platform.system() == "Darwin" and config["sandbox"]["backend"] != "docker":
        projects = {Path(row["path"]).resolve() for row in store.query("SELECT path FROM projects") if row["path"]}
        binary = _cli_path(binary, projects | {Path(workspace).resolve()})
        if not binary:
            raise EngineError("provider_runtime_missing", "Claude Code CLI")
    schema = SCHEMAS[ALIASES.get(role, role)]
    argv = [binary, "-p", "--output-format", "json", "--permission-mode", "plan",
            "--model", route["model"], "--no-session-persistence", "--strict-mcp-config",
            "--setting-sources", "user", "--settings", '{"disableAllHooks":true}',
            "--disable-slash-commands", "--tools", "Read,Glob,Grep", "--allowedTools", "Read,Glob,Grep",
            "--json-schema", json.dumps(schema, separators=(",", ":"))]
    call = store.reserve_call(project, run, role, route, config)
    started = time.monotonic()
    try:
        store.event("model", role + ": claude_code / " + route["model"], project, run)
        with cli_home(workspace) as home:
            result, cancelled = capture_cancel(
                run_cli, argv, workspace, home, config, cancel=cancel, protected=protected, read_only=True,
                environment={CLAUDE_TOKEN: token, "CLAUDE_CONFIG_DIR": str(home / ".claude"),
                             "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
                state=store.root, timeout=config["deadlines"]["model_seconds"] or 3600,
                protocol=adapter.protocol, input_data=prompt.encode("utf-8"))
        # Never persist raw CLI output or pass model text into provider diagnostics.
        for field in ("stdout", "stderr"):
            result[field] = (result.get(field) or "").replace(token, "[REDACTED]")
        try:
            envelope = json.loads(result["stdout"])
        except (ValueError, RecursionError):
            envelope = None
        usage = native_usage("anthropic", envelope)
        store.record_usage(call, run, usage, time.monotonic() - started)
        if usage is not None or isinstance(envelope, dict) and envelope.get("type") == "result":
            store.execute("UPDATE calls SET remote_attempt=1 WHERE id=?", (call,))
        if cancelled:
            raise cancelled
        problem = cli_failure("Claude Code", {**result, "stdout": ""})
        if problem:
            raise problem
        if not isinstance(envelope, dict) or envelope.get("type", "result") != "result":
            raise ModelFailure("Claude Code returned invalid JSON", "tool_format")
        if envelope.get("is_error") or envelope.get("subtype", "success") != "success":
            raise ModelFailure("Claude Code did not complete the request", "execution")
        try:
            data = envelope["structured_output"] if "structured_output" in envelope else json.loads(envelope["result"])
            validate_output(data, schema)
        except (ValueError, TypeError, KeyError, RuntimeError):
            raise ModelFailure("Claude Code returned invalid structured output", "tool_format") from None
        return data
    except Exception:
        store.execute("UPDATE calls SET state='failed',seconds=? WHERE id=?", (time.monotonic() - started, call))
        raise
