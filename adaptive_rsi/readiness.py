"""Read-only preflight. Detection is deliberately separate from execution proof."""
import os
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

    def opencode_status():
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

    def route_diagnostic(route, role):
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
        from .agent import CodexAgent
        available = getattr(runtime.agent, "available", CodexAgent.available)(provider)
        if not available:
            return False, detail + " is unavailable because its provider runtime is missing.", "install", "provider_runtime_missing", {**route_fields, "probe": {"state": "unavailable"}}
        if provider.get("credential", "env") == "env" and provider.get("env_key"):
            if not os.environ.get(provider["env_key"]):
                return False, detail + " is missing credential environment variable " + provider["env_key"] + ".", "models", "credentials_missing", {**route_fields, "probe": {"state": "unavailable"}}
        if provider.get("credential") in ["keychain", "session", "file"]:
            from .credentials import Credentials
            try:
                if not Credentials(runtime.store.root).get(provider):
                    return False, detail + " is missing usable credentials.", "models", "credentials_missing", {**route_fields, "probe": {"state": "unavailable"}}
            except Exception as exc:
                return False, detail + " is missing usable credentials (" + str(exc) + ").", "models", "credentials_missing", {**route_fields, "probe": {"state": "unavailable"}}
        from .provider_health import ProviderHealth
        health = ProviderHealth(runtime.store).admission(config, provider_id, project["id"])
        if not health["ready"]:
            return False, detail + " is paused after repeated provider failures.", "models", "provider_paused", {**route_fields, "probe": {"state": "unavailable"}}
        if health["half_open"]:
            detail += " A single half-open recovery attempt is eligible."
        opencode = opencode_status() if provider.get("protocol") == "opencode" else None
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
        if adapter.binary and isinstance(runtime.agent, CodexAgent):
            from .cli_worker import worker_available
            binary = adapter.binary
            if not worker_available(config, binary):
                return False, detail + " needs the " + binary + " worker and configured execution image.", "install", "worker_missing", {**route_fields, "probe": {"state": "unavailable"}}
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
    for role in ["planning", "implementation", "review"]:
        route = config["models"][role]
        primary = route_diagnostic(route, role)
        fallback = route_diagnostic(route["fallback"], role) if route.get("fallback") else None
        selected = primary if primary[0] or not fallback or not fallback[0] else fallback
        ready = primary[0] or bool(fallback and fallback[0])
        detail = selected[1]
        if not primary[0] and fallback and fallback[0]:
            detail = "Primary route unavailable (" + primary[1] + "); fallback is ready. " + fallback[1]
        proof = task_proofs.get(role) if isinstance(task_proofs, dict) else None
        task_verified = bool(proof and proof.get("provider") == selected[4]["provider"] and
                             proof.get("model") == selected[4]["model"] and
                             proof.get("effort") == selected[4]["effort"] and
                             proof.get("signature") == selected[4].get("signature"))
        items.append(item("model", ready, detail, selected[2],
                          reason=selected[3], role=role, provider=selected[4]["provider"], model=selected[4]["model"],
                          effort=selected[4]["effort"], probe=selected[4]["probe"], fallback=route.get("fallback"),
                          **{key: selected[4][key] for key in ("opencode_version", "compatibility", "write_status", "engine_capabilities")
                             if key in selected[4]}))
        model_evidence.append({"role": role, "provider": selected[4]["provider"], "model": selected[4]["model"],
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
