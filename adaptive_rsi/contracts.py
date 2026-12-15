"""Stable API contracts for clients and automated checks."""

API_VERSION = 2

CAPABILITIES = {
    "guardrail-lifecycle": "compile, replay, promote and retire project guardrails",
    "memory-utility": "randomized memory evidence and staged outcomes",
    "desktop-queue": "paged desktop task queue and readiness",
    "single-goal": "explicit single-task execution on paused projects",
    "candidate-review-version": "version-bound patch review and approval",
    "settlement-reconcile": "reconcile uncertain model requests before retry",
    "task-revisions": "conditional task revision and retry with replayable receipts",
    "project-preview": "preview a repository path on the runtime",
    "event-cursor": "compare the state snapshot with the project event stream",
    "operation-history": "list recent backup and restore-check receipts",
    "operations": "background operation receipts, progress and safe cancellation",
    "desktop-update-drain": "serialized application replacement after runtime work drains",
    "task-batch": "preview, approval and restore of grouped tasks",
    "config-history": "read and undo configuration history with revision checks",
    "config-repair": "explicit repair of invalid project or global settings",
    "config-revisions": "optimistic concurrency for settings changes",
    "state-snapshot": "related state fields read from one database snapshot",
    "documented-state": "JSON schema for the state response",
    "diagnostics-preview": "minimal allowlisted diagnostic preview with explicit-consent export",
    "shutdown-progress": "readable graceful shutdown phase and remaining work",
}

def _guardrail_body(required, **fields):
    return {"type": "object", "additionalProperties": False, "required": ["project", "id", "source", *required],
            "properties": {"project": {"type": "string"}, "id": {"type": "string"},
                           "source": {"const": "human:console"}, **fields}}


_CASES = {"type": "array", "minItems": 1, "items": {"type": "object"}}
GUARDRAIL_REQUESTS = {
    "guardrails/compile": _guardrail_body(
        ["name", "kind"], name={"type": "string", "maxLength": 200},
        kind={"enum": ["conclusive_arms", "activation_parity", "human_takeover"]},
        tier={"enum": ["observe", "advise", "enforce"], "description": "Requested only. Starts in observe."}),
    "guardrails/replay": _guardrail_body(["mistakes", "correct", "exceptions"],
                                         mistakes=_CASES, correct=_CASES, exceptions=_CASES),
    "guardrails/promote": _guardrail_body(
        ["tier"], tier={"enum": ["advise", "enforce"]},
        replay_digest={"type": "string", "pattern": "^[0-9a-f]{64}$", "description": "Required for enforce"},
        approval_receipt={"type": "string", "maxLength": 4096, "description": "For the host identity verifier"}),
    "guardrails/retire": _guardrail_body(["reason"], reason={"type": "string", "minLength": 1, "maxLength": 2000}),
}

ERRORS = {
    "task_revision_conflict": "Task or latest run changed. Refresh before submitting again.",
    "invalid_configuration": "A configuration field name, type or value is invalid",
    "invalid_request": "The request body or parameters are invalid",
    "config_revision_conflict": "Settings changed in another window",
    "session_required": "The local console session must be reopened",
    "session_required_rate_limited": "Too many unauthenticated console requests; retry shortly",
    "internal_error": "The request could not be completed",
}


def descriptor():
    return {"api_version": API_VERSION, "capabilities": sorted(CAPABILITIES),
            "errors": ERRORS}
