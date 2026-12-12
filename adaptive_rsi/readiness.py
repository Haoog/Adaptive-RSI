"""Read-only preflight. Detection is deliberately separate from execution proof."""
import platform
import shutil
import time
from pathlib import Path

from .adapters import check_scope
from .config import BUILTIN_PROVIDERS, check_compatibility, check_detection_enabled
from .agent import CodexAgent
from .process import Sandbox, run_process


def verified_check_proof(store, project, config, *, expected_checks=None):
    proof = store.setting("verified-checks:" + project["id"])
    # The legacy digest was identical for enabled and disabled detection.
    # Without that input the receipt cannot establish which checks were required.
    if not isinstance(proof, dict) or proof.get("compatibility") != check_compatibility(config):
        return None
    checks = proof.get("checks")
    if not isinstance(checks, list) or not checks or type(proof.get("at")) not in (int, float):
        return None
    for check in checks:
        if not isinstance(check, dict) or not isinstance(check.get("cwd", "."), str):
            return None
        argv = check.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
            return None
    from .gitops import git
    try:
        if proof.get("base") != git(project["path"], "rev-parse", "HEAD"):
            return None
        if expected_checks is None:
            expected_checks, _ = check_scope(config, project["path"])
        if checks == expected_checks:
            return proof
    except (RuntimeError, OSError, ValueError):
        pass
    return None


def github_capabilities(repo):
    """Inspect repository permissions without exercising any write capability."""
    import json
    import re
    result = {"read": "unknown", "write": "unknown", "actions_write": "unknown",
              "pull_requests_write": "unknown", "test_write_performed": False}
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or ""):
        return result
    try:
        response = run_process(["gh", "api", "repos/" + repo, "--method", "GET"], timeout=10)
        if response["exit_code"] or response.get("error"):
            return result
        data = json.loads(response["stdout"])
        if not isinstance(data, dict):
            return result
        result["read"] = "available"
        permission = (data.get("permissions") or {}).get("push")
        if isinstance(permission, bool):
            result["write"] = "available" if permission else "unavailable"
        # Repository push permission does not prove fine-grained token scopes,
        # Actions dispatch permission, or permission to modify workflow files.
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return result


def budget(store, project, config, required=1, run=None):
    # 保留旧调用方的数据结构；用量只记录，不参与准入判断。
    return {"ready": True, "remaining": None, "minimum": required,
            "unit": "recorded_usage", "estimate": False}


def opencode_status(config, opencode_checks):
    container = platform.system() != "Darwin" or config["sandbox"]["backend"] == "docker"
    binary = shutil.which("opencode")
    image = config["sandbox"]["worker_image"]
    key = ("docker:" + image) if container else binary
    if not key:
        return None
    if key not in opencode_checks:
        from .opencode import OpenCodeCompatibilityError, detect_opencode
        try:
            if not container and binary:
                opencode_checks[key] = ("ready", detect_opencode(binary))
            elif shutil.which("docker"):
                from .cli_worker import clean_environment
                inspected = run_process(["docker", "image", "inspect", image], timeout=10)
                if inspected["exit_code"] or inspected["error"]:
                    return None
                opencode_checks[key] = ("ready", detect_opencode(
                    "opencode", argv=["docker", "run", "--rm", image, "opencode", "--version"],
                    env=clean_environment()))
            else:
                return None
        except OpenCodeCompatibilityError as exc:
            opencode_checks[key] = ("failed", exc)
    return opencode_checks[key]


def route_runtime(config, provider, agent, cache):
    """Check the same local executables and worker image before both admission paths."""
    from .engine_adapters import ENGINES
    adapter = ENGINES.get(provider.get("protocol", "codex"))
    if not adapter or not getattr(agent, "available", CodexAgent.available)(provider):
        return "provider_runtime_missing", None
    status = opencode_status(config, cache) if adapter.protocol == "opencode" else None
    if status and status[0] == "failed":
        return status[1].code, status
    if adapter.binary and (agent is None or isinstance(agent, CodexAgent)):
        from .cli_worker import worker_available
        if not worker_available(config, adapter.binary):
            return "worker_missing", status
    return None, status


def inspect(runtime, project, config=None, workspace=None, required=4, run=None):
    config = config or runtime.config(project["id"])
    root = Path(workspace or project["path"])
    checks, full_checks = check_scope(config, root)
    def item(code, ready, detail, action=None, reason=None, **fields):
        value = {"code": code, "ready": bool(ready), "detail": detail, **fields}
        if action:
            value["action"] = action
        if reason:
            value["reason"] = reason
        return value

    checks_detail = "Project checks are configured."
    if not checks:
        checks_detail = ("No project checks are configured. Add fixed checks in Project Settings."
                         if check_detection_enabled(config) else
                         "Automatic check detection is disabled. Add fixed checks in Project Settings "
                         "or enable detected_checks in configuration before running tasks.")
    items = [item("checks", bool(checks), checks_detail, None if checks else "settings",
                  reason=None if checks else "checks_missing")]
    try:
        backend = Sandbox(runtime.store.root, config).backend()
        items.append(item("sandbox", True, "Execution backend is available: " + backend + ".", backend=backend))
        if backend == "seatbelt":
            missing = sorted({c["argv"][0] for c in full_checks + config["environment"]["setup"]
                              if not shutil.which(c["argv"][0]) and not (root / c.get("cwd", ".") / c["argv"][0]).is_file()})
            items.append(item("tools", not missing, "Missing executable(s): " + ", ".join(missing) if missing else
                               "Required executables are available.", "install" if missing else None,
                               reason="tools_missing" if missing else None, missing=missing))
    except RuntimeError as exc:
        items.append(item("sandbox", False, str(exc) or "No supported execution backend is available.", "install",
                          reason="sandbox_unavailable"))
    # Seed contents are frozen and checked again before paid calls in the pipeline.
    missing_seeds = sorted(p for p in config["environment"]["seed_paths"] if not (Path(project["path"]) / p).is_dir())
    items.append(item("dependencies", not missing_seeds,
                      "Missing dependency seed path(s): " + ", ".join(missing_seeds) if missing_seeds else
                      "Configured dependency paths are available.", "settings" if missing_seeds else None,
                      reason="dependencies_missing" if missing_seeds else None, missing=missing_seeds))
    providers = {p["id"]: p for p in BUILTIN_PROVIDERS + config["providers"]}
    opencode_checks = {}

    from .adaptive_routing import admit_routes, route_candidate, route_constraints
    from .provider_health import ProviderHealth
    from .store import decode_object
    health_service = ProviderHealth(runtime.store)

    def route_diagnostic(route, role, candidate):
        provider_id = route.get("provider", "openai")
        provider = providers.get(provider_id)
        detail = "Model route " + provider_id + "/" + route.get("model", "") + " at effort " + route.get("effort", "default")
        route_fields = {"provider": provider_id, "model": route.get("model"), "effort": route.get("effort")}
        if not provider:
            return False, detail + " references an unknown provider.", "models", "provider_unknown", {**route_fields, "probe": {"state": "unavailable"}}
        from .engine_adapters import ENGINES
        adapter = ENGINES.get(provider.get("protocol", "codex"))
        if not adapter or role not in adapter.roles(config):
            reason = "write_not_enabled" if adapter else "unsupported_protocol"
            return False, detail + " " + reason, "models", reason, {**route_fields, "probe": {"state": "unavailable"}}
        if adapter.protocol in ("pi", "claude_code"):
            route_fields.update(adapter.diagnose(config))
        if candidate["runtime_error"] == "provider_runtime_missing":
            return False, detail + " is unavailable because its provider runtime is missing.", "install", "provider_runtime_missing", {**route_fields, "probe": {"state": "unavailable"}}
        health = candidate["health"]
        if not health["ready"]:
            return False, detail + " is paused after repeated provider failures.", "models", "provider_paused", {**route_fields, "probe": {"state": "unavailable"}}
        if not candidate["credentials"]:
            label = " environment variable " + provider["env_key"] if provider.get("env_key") else "s"
            return False, detail + " is missing credential" + label + ".", "models", "credentials_missing", {**route_fields, "probe": {"state": "unavailable"}}
        if health["half_open"]:
            detail += " A single half-open recovery attempt is eligible."
        opencode = candidate["opencode"]
        if opencode and opencode[0] == "failed":
            exc = opencode[1]
            version = exc.version or "unknown"
            route_fields.update({"opencode_version": version, "compatibility": "unsupported"})
            return (False, detail + " detected OpenCode " + version +
                    "; the command parameters are incompatible. Upgrade Adaptive RSI or temporarily use OpenCode 1.19.3. "
                    "Adaptive RSI does not upgrade or downgrade OpenCode automatically.",
                    "install", exc.code, {**route_fields, "probe": {"state": "unavailable"}})
        if opencode and opencode[0] == "ready":
            capabilities = opencode[1]
            route_fields.update({"opencode_version": capabilities.version, "compatibility": "supported"})
            detail += " Detected OpenCode " + capabilities.version + " with compatible command parameters."
        if candidate["runtime_error"] == "worker_missing":
            return False, detail + " needs the " + adapter.binary + " worker and configured execution image.", "install", "worker_missing", {**route_fields, "probe": {"state": "unavailable"}}
        probe = {"state": "unverified", "effort": route.get("effort", "default")}
        reason = "model_unverified"
        catalog_warning = ""
        try:
            directory = runtime.model_center.directory(provider, project["id"])
            model = next((m for m in directory.get("models", []) if m.get("id") == route["model"]), None)
            if directory.get("fetched") and (not model or model.get("missing")):
                catalog_warning = " The selected model is absent from the latest catalog; verify that the provider exposes it."
                reason = "catalog_missing"
            if model:
                probe = (model.get("probes", {}) or {}).get(route.get("effort"), probe)
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        if probe.get("state") == "fail":
            probe_detail = "The last tool test failed for the selected effort."
            reason = "model_probe_failed"
        elif probe.get("state") != "pass":
            probe_detail = "No tool test is recorded for the selected effort; this readiness check made no model call."
        else:
            probe_detail = "The selected effort has a passing tool test."
        return (True, detail + " is configured. " + probe_detail + catalog_warning,
                "models" if probe.get("state") != "pass" or catalog_warning else None, reason,
                {**route_fields, "probe": probe, "signature": runtime.model_center.signature(provider)})

    task_proofs = runtime.store.setting("task-proof-current:" + project["id"], {})
    model_evidence = []
    task = runtime.store.one("SELECT t.overrides FROM runs r JOIN tasks t ON t.id=r.task "
                             "WHERE r.id=? AND r.project=?", (run, project["id"])) if run else None
    overrides = decode_object(task["overrides"]) if task else {}
    for role in ["planning", "implementation", "review"]:
        route = config["models"][role]
        routes = [route] + ([route["fallback"]] if route.get("fallback") else [])
        restrictions, bounds = route_constraints(runtime.store, project["id"], run, role, overrides)
        candidates = [route_candidate(runtime.store, health_service, project["id"], config, providers, role, r, bounds,
                                      agent=runtime.agent, runtime_cache=opencode_checks) for r in routes]
        diagnostics = [route_diagnostic(r, role, c) for r, c in zip(routes, candidates)]
        allowed, excluded, _ = admit_routes(role, candidates, **restrictions)
        primary = diagnostics[0]
        ready = bool(allowed)
        use_fallback = ready and allowed[0] > 0
        selected = diagnostics[allowed[0]] if ready else primary
        detail = selected[1]
        if use_fallback:
            detail = "Primary route unavailable (" + primary[1] + "); fallback is ready. " + selected[1]
        elif not ready and primary[0]:
            detail = "Route requires operator intervention: " + excluded[0][2]
        flags = {"fallback_allowed": 1 in allowed, "using_fallback": use_fallback,
                 "fallback_reason": excluded[0][2] if use_fallback else None}
        proof = task_proofs.get(role) if isinstance(task_proofs, dict) else None
        task_verified = bool(proof and proof.get("provider") == selected[4]["provider"] and
                             proof.get("model") == selected[4]["model"] and
                             proof.get("effort") == selected[4]["effort"] and
                             proof.get("signature") == selected[4].get("signature"))
        items.append(item("model", ready, detail, selected[2],
                          reason=selected[3] if ready or not primary[0] else excluded[0][2], **flags, role=role,
                          provider=selected[4]["provider"], model=selected[4]["model"],
                          effort=selected[4]["effort"], probe=selected[4]["probe"], fallback=route.get("fallback"),
                          **{key: selected[4][key] for key in ("opencode_version", "compatibility", "write_status", "engine_capabilities")
                             if key in selected[4]}))
        model_evidence.append({**flags, "role": role, "provider": selected[4]["provider"], "model": selected[4]["model"],
                               "effort": selected[4]["effort"], "configured": ready,
                               **{key: selected[4][key] for key in ("opencode_version", "compatibility", "write_status", "engine_capabilities")
                                  if key in selected[4]},
                               "tool_tested": selected[4]["probe"].get("state") == "pass",
                               "task_verified": task_verified})
    usage = budget(runtime.store, project["id"], config, required, run)
    verified = verified_check_proof(runtime.store, project, config, expected_checks=checks) is not None
    protection = None
    capabilities = None
    if config["delivery"]["mode"] == "pr" and config["github"]["repository"]:
        capabilities = github_capabilities(config["github"]["repository"])
        items.append(item("github_write", capabilities["write"] == "available",
                          "Repository write permission: " + capabilities["write"] +
                          ". Pull request and Actions token permissions remain unverified; no test write was performed.",
                          "settings", reason="github_write_" + capabilities["write"]))
    if config["delivery"]["auto_merge"] and config["github"]["repository"]:
        from .delivery import merge_protection
        protection = merge_protection(config)
    return {"ready": all(i["ready"] for i in items), "items": items, "checks": checks, "merge_protection": protection,
            "execution_verified": verified, "model_evidence": model_evidence, "github_capabilities": capabilities,
            "checked_at": time.time(), "budget": usage}
