"""Isolated pi print mode. Only the final JSON object crosses the boundary."""
import json
import os
import re
import time

from .settlement import CallSettlement
from .agent import SCHEMAS, validate_output
from .claude_code import ALIASES
from .cli_worker import cli_home, print_binary, run_print
from .engine_adapters import PI_TOKEN, WRITE_ROLES, EngineError, engine_for
from .process import capture_cancel
from .provider_health import ModelFailure, cli_failure


FLAGS = ("--no-session", "--no-extensions", "--no-mcp", "--no-skills",
         "--no-prompt-templates", "--no-context-files", "--no-approve")


def invoke(store, role, prompt, workspace, project, run, config, route, cancel=None, protected=()):
    adapter = engine_for("pi")
    write = role in WRITE_ROLES
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", route["model"]):
        raise EngineError("invalid_model", "pi")
    binary = print_binary(store, adapter, role, workspace, run, config, route, cancel, protected,
                          ("--tools", "--print", *FLAGS))
    token = os.environ.get(PI_TOKEN)
    if not token:
        raise ModelFailure("Missing " + PI_TOKEN, "auth")
    schema = SCHEMAS[ALIASES.get(role, role)]
    request = prompt + "\nReturn only one JSON object matching this schema:\n" + json.dumps(schema)
    tools = "read,grep,find,ls" + (",edit,write" if write else "")
    argv = [binary, "--print", *FLAGS, "--provider", "anthropic", "--model", route["model"], "--tools", tools]
    call = store.reserve_call(project, run, role, route, config)
    settlement = CallSettlement(store, call)
    started = time.monotonic()
    try:
        store.event("model", role + ": pi / " + route["model"], project, run,
                    {"event_granularity": adapter.events})
        with cli_home(workspace) as home:
            settlement.start()
            result, cancelled = capture_cancel(
                run_print, store, run, role, argv, workspace, home, config, cancel=cancel, protected=protected,
                environment={"PI_CODING_AGENT_DIR": str(home / ".pi/agent"), "ANTHROPIC_API_KEY": token},
                timeout=config["deadlines"]["model_seconds"] or 3600, protocol="pi", input_data=request.encode())
        for field in ("stdout", "stderr"):
            result[field] = (result.get(field) or "").replace(token, "[REDACTED]")
        if cancelled:
            raise cancelled
        problem = cli_failure("pi", {**result, "stdout": ""})
        if problem:
            raise problem
        try:
            data = json.loads(result["stdout"])
            validate_output(data, schema)
        except (TypeError, ValueError, RuntimeError):
            raise ModelFailure("pi returned invalid structured output", "tool_format") from None
        settlement.finish()
        store.record_usage(call, run, None, time.monotonic() - started)
        return data
    except Exception as exc:
        if write:
            exc.fallback_allowed = False
        settlement.failed(exc, time.monotonic() - started)
        raise
