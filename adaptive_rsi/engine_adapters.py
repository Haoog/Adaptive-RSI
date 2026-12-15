"""Explicit engine dispatch shared by configuration, discovery and execution.

Adapters are immutable. Cancellation belongs to one invocation, never to a
shared provider (multiple projects may use it at the same time).
"""
from dataclasses import dataclass
import os
import platform
import shutil
from types import MappingProxyType


CLAUDE_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
PI_TOKEN = "PI_ANTHROPIC_API_KEY"
WRITE_ROLES = ("implementation", "implementer")
READ_ROLES = ("planning", "review", "analysis", "triage", "acceptance", "evolution", "probe",
              "planner", "reviewer", "risk_review", "analyzer", "discovery", "delegation")
ALL_ROLES = READ_ROLES + ("implementation", "implementer")


class EngineError(RuntimeError):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(code + ": " + detail)


@dataclass(frozen=True)
class EngineAdapter:
    protocol: str
    unit: str
    binary: str = ""
    configurable: bool = True
    allowed_roles: tuple = ALL_ROLES
    events: str = "tool"
    restriction: str = "workspace_tools"

    @property
    def capabilities(self):
        return {"structured_output": True, "event_granularity": self.events,
                "tool_restriction": self.restriction, "isolation": "cli_worker" if self.binary else "workspace",
                "usage_visibility": "reported", "allowed_roles": list(self.allowed_roles)}

    def roles(self, config=None):
        return self.allowed_roles

    def require_role(self, role, config=None):
        if role not in self.roles(config):
            raise EngineError("write_not_enabled", self.protocol + " cannot execute role " + role)

    def discover(self, locate=None):
        return (locate or shutil.which)(self.binary) if self.binary else None

    def diagnose(self, config=None):
        return {"protocol": self.protocol, "billing_source": self.unit,
                "engine_capabilities": self.capabilities}

    def available(self):
        return not self.binary or bool(self.discover() or platform.system() == "Linux" and shutil.which("docker"))

    def catalog(self, provider, key=None, config=None):
        raise EngineError("catalog_unavailable", self.protocol)

    def invoke(self, agent, role, prompt, workspace, project, run, config, route, provider, cancel, protected):
        raise EngineError("unsupported_protocol", self.protocol)

    @staticmethod
    def cancel(signal):
        signal.set()


class HTTPAdapter(EngineAdapter):
    def catalog(self, provider, key=None, config=None):
        from .catalog import http_models
        models, truncated = http_models(provider, key)
        return {"models": models, "truncated": truncated}

    def invoke(self, agent, role, prompt, workspace, project, run, config, route, provider, cancel, protected):
        from .native import NativeAgent
        return NativeAgent(agent.store).invoke(role, prompt, workspace, project, run, config, route,
                                               provider, cancel, protected)


class CodexAdapter(HTTPAdapter):
    def catalog(self, provider, key=None, config=None):
        if self.protocol == "codex_login":
            from .catalog import codex_models
            models, truncated = codex_models()
            return {"models": models, "truncated": truncated}
        return super().catalog(provider, key, config)

    def invoke(self, agent, role, prompt, workspace, project, run, config, route, provider, cancel, protected):
        return agent._invoke_codex(role, prompt, workspace, project, run, config, route, provider, cancel, protected)


class OpenCodeAdapter(EngineAdapter):
    def catalog(self, provider, key=None, config=None):
        from .catalog import opencode_models
        return opencode_models(config)

    def invoke(self, agent, role, prompt, workspace, project, run, config, route, provider, cancel, protected):
        from .opencode import OpenCodeAgent
        return OpenCodeAgent(agent.store).invoke(role, prompt, workspace, project, run, config, route, cancel, protected)


class PrintAdapter(EngineAdapter):
    def roles(self, config=None):
        settings = (config or {}).get("cli_writes", {})
        enabled = isinstance(settings, dict) and settings.get(self.protocol) is True
        return ALL_ROLES if enabled and self.restriction == "tool_allowlist" else READ_ROLES

    def diagnose(self, config=None):
        token = CLAUDE_TOKEN if self.protocol == "claude_code" else PI_TOKEN
        roles = self.roles(config)
        return {**super().diagnose(), "credential_source": token,
                "credential_status": "configured" if os.environ.get(token) else "missing",
                "engine_capabilities": {**self.capabilities, "allowed_roles": list(roles)},
                "write_status": "requires_isolated_snapshot_and_tools" if "implementation" in roles
                                else "write_not_enabled"}


class ClaudeCodeAdapter(PrintAdapter):

    def catalog(self, provider, key=None, config=None):
        # Local aliases, never an Anthropic /models request or an inference probe.
        return {"models": [{"id": alias, "name": alias, "efforts": ["default"]}
                           for alias in ("sonnet", "opus", "haiku")], "truncated": False, "source": "aliases"}

    def invoke(self, agent, role, prompt, workspace, project, run, config, route, provider, cancel, protected):
        self.require_role(role, config)
        from .claude_code import invoke
        return invoke(agent.store, role, prompt, workspace, project, run, config, route, cancel, protected)


class PiAdapter(PrintAdapter):
    @property
    def capabilities(self):
        return {**super().capabilities, "usage_visibility": "unknown"}

    def catalog(self, provider, key=None, config=None):
        from .catalog import pi_models
        return pi_models(config)

    def invoke(self, agent, role, prompt, workspace, project, run, config, route, provider, cancel, protected):
        from .pi_agent import invoke
        return invoke(agent.store, role, prompt, workspace, project, run, config, route, cancel, protected)


ENGINES = MappingProxyType({entry.protocol: entry for entry in (
    CodexAdapter("codex", "codex_session", "codex", restriction="sandbox", events="turn"),
    CodexAdapter("codex_login", "codex_session", "codex", False, restriction="sandbox", events="turn"),
    OpenCodeAdapter("opencode", "opencode_session", "opencode", False, restriction="sandbox", events="step"),
    ClaudeCodeAdapter("claude_code", "claude_code_session", "claude", False, READ_ROLES, "session_only", "tool_allowlist"),
    PiAdapter("pi", "pi_session", "pi", False, READ_ROLES, "session_only", "tool_allowlist"),
    *(HTTPAdapter(name, "http_request") for name in
      ("responses", "chat_completions", "anthropic", "gemini", "ollama")),
)})


def engine_for(protocol):
    if protocol not in ENGINES:
        raise EngineError("unsupported_protocol", str(protocol))
    return ENGINES[protocol]
