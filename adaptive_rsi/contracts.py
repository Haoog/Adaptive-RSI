"""Stable API contracts for clients and automated checks."""

API_VERSION = 2

CAPABILITIES = {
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
