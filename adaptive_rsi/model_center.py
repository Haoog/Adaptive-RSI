"""管理供应商配置、持久模型目录和用户主动发起的能力测试。"""
import copy
import http.client
import json
import os
import platform
import re
import socket
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .engine_adapters import engine_for
from .agent import CodexAgent, model_capabilities, normalize_capability_override
from .catalog import CatalogError, list_models, normalize
from .config import BUILTIN_PROVIDERS as BUILTINS, fingerprint, merge, validate
from .credentials import CredentialError, Credentials
from .store import encode, provider_identity, uid
from .usage import PRICE_FIELDS, unit_prices
from .provider_health import ProviderHealth, error_code
from . import __version__
from .config import compatibility


NON_AGENT = {"embedding", "embeddings", "image", "audio", "rerank"}
CREDENTIAL_MODES = {"keychain", "session", "file"}
MAX_RETIRED_REFERENCES = 4096
_UNSET_INHERIT = object()


class CenterError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__("Model center: " + code)


# Discovery is deliberately independent of credential epochs, plugin execution,
# and the remote catalog fetcher. Even a GET must not provision an epoch salt.
_ENV_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY",
             "OPENROUTER_API_KEY", "OPENCODE_API_KEY")
_LOCAL = (("ollama", "Ollama", 11434, "/api/tags"), ("lmstudio", "LM Studio", 1234, "/v1/models"),
          ("magpie", "Magpie", 3425, "/v1/models"))
_MAGPIE = {"id": "magpie", "name": "Magpie", "base_url": "http://127.0.0.1:3425/v1",
           "protocol": "chat_completions", "credential": "none", "env_key": ""}
_DISCOVERY_LOCK = threading.Lock()
_ROLE_KEYS = {"planner": "planning", "implementer": "implementation", "reviewer": "review",
              "analyzer": "analysis", "evolution": "evolution"}
_EFFORTS = ("default", "low", "medium", "high", "xhigh", "max", "ultra")


def _cli_path(name, projects):
    # Reject relative entries, project-local shims and writable executables.
    # Never run a CLI to infer login state or enumerate its plugins.
    cwd = Path.cwd()
    # A packaged macOS application can start in / or the home directory.
    # Exclude project trees explicitly, not every descendant of the cwd.
    excluded = projects | ({cwd} if (cwd / ".git").exists() else set())
    for raw in os.get_exec_path():
        if not os.path.isabs(raw):
            continue
        try:
            folder = Path(raw).resolve(strict=True)
            entry = folder / (name + ".exe" if os.name == "nt" else name)
            binary = entry.resolve(strict=True)
            if not binary.is_file() or not os.access(binary, os.X_OK):
                continue
            if folder == cwd or excluded.intersection((*entry.parents, *binary.parents)):
                return None
            if hasattr(os, "getuid"):
                for part in (folder, binary.parent, binary):
                    info = part.stat()
                    if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o002:
                        return None
            return str(binary)
        except (OSError, RuntimeError):
            continue
    return None


def _local_catalog(spec):
    provider, _, port, path = spec
    # HTTPConnection neither follows redirects nor honors proxy environment
    # variables. Bound the entire response, including slow-drip bodies.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1.2)
    timer = None
    try:
        deadline = time.monotonic() + 1.4
        connection.connect()
        sock = connection.sock

        def interrupt():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(max(0, deadline - time.monotonic()), interrupt)
        timer.start()
        connection.request("GET", path, headers={"Accept": "application/json"})
        with connection.getresponse() as response:
            if response.status != 200:
                return None
            raw = response.read(262145)
            if len(raw) > 262144:
                return None
        payload = json.loads(raw)
        rows = payload.get("models" if provider == "ollama" else "data") if isinstance(payload, dict) else None
        if isinstance(rows, list):
            return [m["id"] for m in normalize(rows, provider) if m.get("kind") not in NON_AGENT][:24]
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        pass
    finally:
        if timer:
            timer.cancel()
        connection.close()
    return None


def _saved_catalog(store, provider, project=None):
    identity = provider_identity(provider)
    directory, _ = store.catalog_entry(project, provider["id"], identity, identity)
    rows = directory.get("models") if isinstance(directory, dict) else None
    return {m["id"]: m for m in rows if isinstance(m, dict) and isinstance(m.get("id"), str)
            and re.fullmatch(r"[a-zA-Z0-9._/:-]{1,256}", m["id"])} if isinstance(rows, list) else {}


def _usable(entry):
    return entry.get("enabled", True) and not entry.get("missing") and entry.get("kind") not in NON_AGENT


def discover(store, config, *, force=False):
    """Return bounded, read-only observations scoped to this runtime."""
    saved = store.setting("config", {})
    configured = bool(saved.get("models"))
    key = fingerprint({"models": config["models"], "providers": config["providers"],
                       "configured": configured, "cli_writes": config.get("cli_writes")})
    with _DISCOVERY_LOCK:
        cached = getattr(store, "_discovery", None)
        if not force and cached and cached[0] == key and time.monotonic() < cached[1]:
            return copy.deepcopy(cached[2])
        checked = time.time()
        items = []

        def add(identifier, kind, label, present, ready, basis, action, models=(), **fields):
            items.append({"id": identifier, "source": kind, "kind": kind, "label": label,
                          "runtime_scope": "runtime", "execution_ready": ready, "present": present,
                          "login_status": "unknown", "models": list(models)[:24],
                          "capabilities": {"routing": ready, "verified": False},
                          "confidence_basis": basis, "checked_at": checked, "next_action": action,
                          "status": "detected" if present else "missing", **fields})

        projects = {Path(row["path"]) for row in store.query("SELECT path FROM projects") if row["path"]}
        for spec in BUILTINS:
            adapter = engine_for(spec["protocol"])
            if not adapter.binary:
                continue
            name, provider = adapter.binary, spec["id"]
            path = adapter.discover(lambda binary: _cli_path(binary, projects))
            detail = adapter.diagnose(config)
            enabled = bool(path and detail.get("credential_status") != "missing")
            models = []
            if enabled:
                catalog = _saved_catalog(store, spec)
                models = [mid for mid, entry in catalog.items() if _usable(entry)]
                for route in config["models"].values():
                    if route.get("provider", "openai") == provider and route["model"] not in catalog:
                        if route["model"] not in models:
                            models.append(route["model"])
                if adapter.protocol in ("claude_code", "pi"):
                    models.extend(m["id"] for m in adapter.catalog(spec, config=config)["models"]
                                  if m["id"] not in catalog and m["id"] not in models)
            add(name, "cli", spec["name"], bool(path), enabled, "executable" if path else "not_found",
                "select_model" if enabled else ("configure" if path else "install"),
                models, provider=provider, path=path, **detail,
                capabilities={**detail["engine_capabilities"], "routing": enabled, "verified": False},
                model_source="local_aliases_or_configured" if provider in ("claude_code", "pi") else "saved_or_configured",
                status="detected_not_enabled" if path and not enabled else ("detected" if path else "missing"))
        with ThreadPoolExecutor(max_workers=3) as pool:
            for spec, models in zip(_LOCAL, pool.map(_local_catalog, _LOCAL)):
                provider, label, port, _ = spec
                if provider == "magpie":
                    # Reuse an existing matching gateway. Never direct a detected
                    # loopback model to a different service that happens to own this ID.
                    fallback = None if any(p["id"] == "magpie" for p in config["providers"]) else "magpie"
                    provider = next((p["id"] for p in config["providers"]
                                     if p["base_url"].rstrip("/") == _MAGPIE["base_url"]
                                     and p.get("protocol") == "chat_completions"), fallback)
                ready = bool(models and provider)
                add(spec[0], "loopback", label, models is not None, ready,
                    "local_catalog" if models is not None else "unavailable",
                    "select_model" if ready else ("configure" if models is not None else "start_service"),
                    models or [], provider=provider, port=port)
        for name in _ENV_KEYS:
            present = name in os.environ
            detail = {"protocol": "anthropic", "credential_source": name,
                      "billing_source": "http_request"} if name == "ANTHROPIC_API_KEY" else {}
            add(name, "env", name, present, False, "presence_only", "configure" if present else "set_key", **detail)
        result = {"items": items, "checked_at": checked, "configured": configured,
                  "paid_probe": False}
        store._discovery = key, time.monotonic() + 15, copy.deepcopy(result)
        return result


def _efforts(provider, model, entry):
    protocol = provider.get("protocol", "codex")
    known = entry.get("efforts")
    if protocol in ("gemini", "anthropic", "ollama", "claude_code", "pi") or provider["id"] in ("magpie", "lmstudio"):
        return ["default"]
    if protocol == "opencode" or isinstance(known, list) and known:
        return ["default"] + [e for e in _EFFORTS[1:] if isinstance(known, list) and e in known
                              and not (e == "ultra" and "luna" in model.lower())]
    return model_capabilities(model, protocol)["efforts"]


def _preset_candidates(config, providers, catalogs, discovery, project, unavailable):
    """Use only observed IDs, saved catalogs and routes on saved services."""
    ready = {}
    for item in (discovery or {}).get("items", []):
        pid = item.get("provider")
        if pid not in providers or not item.get("execution_ready"):
            continue
        if item.get("id") == "magpie" and (providers[pid]["base_url"].rstrip("/") != _MAGPIE["base_url"]
                                           or providers[pid].get("protocol") != _MAGPIE["protocol"]):
            continue
        ready[pid] = item["models"]
    saved = {p["id"] for p in config["providers"]}
    for pid in providers:
        if pid in unavailable or (discovery and pid not in saved and pid not in ready):
            continue
        if project and pid == "magpie" and pid not in saved:
            continue
        catalog = catalogs.get(pid, {})
        ids = dict.fromkeys([*catalog, *ready.get(pid, [])])
        if pid in saved:
            for route in config["models"].values():
                for item in (route, route.get("fallback")):
                    if item and item.get("provider") == pid:
                        ids[item["model"]] = None
        for mid in ids:
            entry = catalog.get(mid, {})
            if not _usable(entry) or not re.fullmatch(r"[a-zA-Z0-9._/:-]{1,256}", mid):
                continue
            if pid == "opencode" and "/" not in mid or pid == "pi" and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", mid):
                continue
            yield pid, mid


def _small_model(mid):
    return bool(re.search(r"(?:^|[-_./:])(mini|nano|flash|lite|small|haiku|fast|[1-8]b)(?:$|[-_./:])", mid.lower()))


def _family(mid):
    return re.split(r"[-_.:0-9]", mid.rsplit("/", 1)[-1].lower())[0]


def _economy_rank(pair, providers, catalogs):
    pid, mid = pair
    entry = catalogs.get(pid, {}).get(mid, {})
    price = unit_prices({"input": entry.get("unit_price")}).get("input")
    prices = unit_prices(entry.get("prices"))
    if price is None and "input" in prices and "output" in prices:
        price = (prices["input"] + prices["output"]) / 2
    local = providers[pid]["base_url"].startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:"))
    # Unknown prices never become zero. Keep the seed on a tie.
    return (not local, price if price is not None else float("inf"), not _small_model(mid))


def compile_preset(preset, selection, config, *, catalogs=None, discovery=None, roles=None, project=None,
                   unavailable=()):
    """Compile a recommendation or a fully specified matrix without mutating config."""
    if preset not in ("fast_saver", "balanced", "deep_flagship") or not isinstance(selection, dict):
        raise CenterError("invalid_routes")
    aliases = {**_ROLE_KEYS, **{key: key for key in _ROLE_KEYS.values()}}
    if set(selection) - {"provider", "model", "economy", "roles", *aliases}:
        raise CenterError("invalid_routes")
    explicit = {}
    for group in ({k: v for k, v in selection.items() if k in aliases}, selection.get("roles", {}),
                  roles if roles is not None else {}):
        if not isinstance(group, dict) or set(group) - aliases.keys():
            raise CenterError("invalid_routes")
        for role, choice in group.items():
            key = aliases[role]
            if key in explicit or not isinstance(choice, dict):
                raise CenterError("invalid_routes")
            explicit[key] = choice

    catalogs = catalogs or {}
    providers = {p["id"]: p for p in [*BUILTINS, *config["providers"]]}
    register = "magpie" not in providers
    if register:
        providers["magpie"] = _MAGPIE
    models, diff, values = {}, {}, {}
    seed = {k: selection.get(k) for k in ("provider", "model")}
    base = explicit.get("implementation", seed)
    if not all(isinstance(base.get(k), str) for k in seed):
        raise CenterError("invalid_model")
    anchor = base["provider"], base["model"]
    if anchor[0] not in providers:
        raise CenterError("unknown_provider")
    candidates = [] if len(explicit) == len(_ROLE_KEYS) else list(
        _preset_candidates(config, providers, catalogs, discovery, project, unavailable))

    def recommend(key):
        if key in explicit:
            return explicit[key]
        if key == "review" and preset != "fast_saver":
            # Prefer a different model family, then a distinct ID, then a different engine.
            def rank(pair):
                return (_family(pair[1]) == _family(anchor[1]), pair[1] == anchor[1],
                        _small_model(pair[1]), pair[0] == anchor[0])
            pair = min((p for p in candidates if p != anchor), key=rank, default=anchor)
        elif key in ("analysis", "evolution") and preset == "fast_saver":
            if "economy" in selection:
                return selection["economy"]
            pair = min([anchor, *candidates], key=lambda p: _economy_rank(p, providers, catalogs))
        else:
            return seed if seed["provider"] is not None else base
        return {"provider": pair[0], "model": pair[1]}

    def resolve(choice, key, level, backup=False):
        if not isinstance(choice, dict) or set(choice) - {"provider", "model", "effort", "fallback"}:
            raise CenterError("invalid_routes")
        provider, model = choice.get("provider"), choice.get("model")
        if not isinstance(provider, str) or not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9._/:-]{1,256}", model):
            raise CenterError("invalid_model")
        if provider not in providers:
            raise CenterError("unknown_provider")
        if provider == "magpie" and register:
            values["providers"] = copy.deepcopy([*config["providers"], _MAGPIE])
        entry = catalogs.get(provider, {}).get(model, {})
        if not _usable(entry):
            raise CenterError("invalid_model")
        spec = providers[provider]
        if key not in engine_for(spec.get("protocol", "codex")).roles(config):
            raise CenterError("write_not_enabled")
        efforts = _efforts(spec, model, entry)
        levels = _EFFORTS[:_EFFORTS.index(level) + 1]
        effort = choice.get("effort", next((e for e in reversed(levels) if e in efforts), efforts[0]))
        route = {"provider": provider, "model": model, "effort": effort}
        if not backup or "fallback" in choice:
            route["fallback"] = None
        if choice.get("fallback") is not None:
            if backup:
                raise CenterError("invalid_routes")
            route["fallback"] = resolve(choice["fallback"], key, level, True)[0]
        return route, efforts, entry

    for role, key in _ROLE_KEYS.items():
        auxiliary = role in ("analyzer", "evolution")
        level = {"fast_saver": "low" if auxiliary else "medium",
                 "balanced": "medium" if auxiliary else "high",
                 "deep_flagship": "high" if auxiliary else "ultra"}[preset]
        route, efforts, entry = resolve(recommend(key), key, level)
        models[key] = route
        prices = unit_prices(entry.get("prices"))
        price = unit_prices({"input": entry.get("unit_price")}).get("input")
        before = copy.deepcopy(config["models"][key])
        diff[role] = {"key": key, "before": before, "after": route, "changed": before != route,
                      "supported_efforts": efforts, "unit_price": price, "prices": prices,
                      "price_known": price is not None or set(prices) == set(PRICE_FIELDS)}
    values["models"] = models
    validate(merge(config, values))
    return {"preset": preset, "models": models, "values": values, "diff": diff,
            "price_known": all(row["price_known"] for row in diff.values()), "paid_probe": False}


def preview(store, config, body):
    project = body.get("project") or None
    selection = body.get("selection", {} if "roles" in body else None)
    if not isinstance(selection, dict):
        raise CenterError("invalid_routes")
    routes = selection.get("roles", body.get("roles"))
    needed = None
    if isinstance(routes, dict) and set(routes) == set(_ROLE_KEYS.values()):
        # The desktop sends this shape on every manual edit. Do not scan unrelated catalogs.
        needed = {item["provider"] for route in routes.values() if isinstance(route, dict)
                  for item in (route, route.get("fallback"))
                  if isinstance(item, dict) and isinstance(item.get("provider"), str)}
    catalogs = {p["id"]: _saved_catalog(store, p, project)
                for p in [*BUILTINS, *config["providers"]] if needed is None or p["id"] in needed}
    # Availability checks for automatic recommendations must not read credential files
    # or open Keychain. Explicit routes stay editable even during a session outage.
    credentials = Credentials(store.root)
    unavailable = {p["id"] for p in config["providers"] if needed is None
                   and p.get("credential", "env") in ("env", "session") and credentials.status(p) == "missing"}
    # Reuse this runtime's observations. A preview never probes a port or runs a CLI.
    cached = getattr(store, "_discovery", None)
    discovery = cached[2] if cached else None
    result = compile_preset(body.get("preset"), selection, config, catalogs=catalogs,
                            discovery=discovery, roles=body.get("roles"), project=project, unavailable=unavailable)
    return {**result, "revision": store.config_revision(project)}


class ModelCenter:
    def __init__(self, runtime):
        self.runtime, self.store = runtime, runtime.store
        self.credentials = Credentials(self.store.root)
        self.lock = threading.RLock()
        self.busy = 0
        self.catalog_inflight = set()

    def provider(self, provider_id, project=None):
        config = self.runtime.config(project)
        provider = next((p for p in [*BUILTINS, *config["providers"]] if p["id"] == provider_id), None)
        if not provider:
            raise CenterError("unknown_provider")
        return provider

    def signature(self, provider):
        return provider_identity(provider, self.credentials.epoch(provider))

    def key(self, provider, project=None, signature=None):
        return "model-center:" + (project or "global") + ":" + provider["id"] + ":" + (signature or self.signature(provider))

    def _save_directory(self, key, provider, project, directory):
        fields = {"id", "name", "name_override", "enabled", "manual", "favorite", "unit_price", "prices",
                  "capability_override"}
        raw_models = directory.get("models")
        preferences = {"models": [{name: value for name, value in model.items() if name in fields}
                                  for model in raw_models if isinstance(model, dict)] if isinstance(raw_models, list) else [],
                       "fetched": None, "truncated": directory.get("truncated", False)}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, encode(directory)))
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)",
                       ("model-preferences:" + (project or "global") + ":" + provider["id"], encode(preferences)))
            self.store.event("models", "Model directory updated", project or None, db=db)

    def directory(self, provider, project=None, cache_key=None):
        cache_key = cache_key or self.key(provider, project)
        # 与 reserve_call 共享同一解析顺序：本范围目录、偏好、历史无代次目录，
        # 再到同签名的全局目录。历史目录不带探测结果，避免轮换后复用旧证据。
        signature = cache_key.rsplit(":", 1)[-1]
        value, legacy = self.store.catalog_entry(project, provider["id"], signature, provider_identity(provider))
        if value is not None and legacy:
            value = copy.deepcopy(value)
            value["fetched"] = None
            models = value.get("models")
            if isinstance(models, list):
                for model in models:
                    if isinstance(model, dict):
                        for key in ("verified", "probes", "last_attempt"):
                            model.pop(key, None)
        return copy.deepcopy(value or {"models": [], "fetched": None, "truncated": False})

    def _capability(self, provider, model):
        """单一解析入口：目录展示、诊断和后续原生调用接线共享同一覆盖语义。"""
        try:
            return model_capabilities(model["id"], provider.get("protocol", "codex"),
                                      model.get("capability_override"))
        except (TypeError, ValueError):
            # 历史或手工损坏的覆盖不能让整个目录不可读；忽略覆盖并显式标记。
            result = model_capabilities(model["id"], provider.get("protocol", "codex"))
            result["override_error"] = True
            return result

    def capabilities(self, provider_id, model_id, project=None):
        provider = self.provider(provider_id, project)
        directory = self.directory(provider, project)
        entry = next((model for model in directory.get("models", [])
                      if isinstance(model, dict) and model.get("id") == model_id), None)
        return self._capability(provider, entry or {"id": model_id})

    def snapshot(self, project=None):
        config = self.runtime.config(project)
        items = []
        for provider in [*BUILTINS, *config["providers"]]:
            directory = self.directory(provider, project)
            known = {m["id"] for m in directory.get("models", []) if isinstance(m, dict) and "id" in m}
            for route in config["models"].values():
                for item in [route, route.get("fallback")]:
                    if item and item.get("provider", "openai") == provider["id"] and item["model"] not in known:
                        directory.setdefault("models", []).append(
                            {"id": item["model"], "name": item["model"], "enabled": True,
                             "manual": False, "missing": bool(directory["fetched"]), "configured": True})
                        known.add(item["model"])
            for model in directory.get("models", []):
                if isinstance(model, dict):
                    # 只在本快照中附加解析结果，不写回目录，避免把推导值固化。
                    model["capabilities"] = self._capability(provider, model)
            builtin = provider["id"] in {p["id"] for p in BUILTINS}
            items.append({**engine_for(provider.get("protocol", "codex")).diagnose(config), **provider, "builtin": builtin, "credential_status": "opencode" if provider["id"] == "opencode" else "login" if provider["id"] == "openai"
                          else self.credentials.status(provider), "catalog": directory,
                          "health": ProviderHealth(self.store).status(config, provider["id"], project or "model-center")})
        task_proofs = {}
        if project:
            for role, route in config["models"].items():
                provider = self.provider(route.get("provider", "openai"), project)
                call = {"role": role, "provider": provider["id"], "model": route["model"], "effort": route["effort"]}
                key = "task-proof:" + project + ":" + fingerprint({"call": call, "provider": self.signature(provider)})
                proof = self.store.setting(key)
                if proof:
                    task_proofs[role] = proof
        override = self.store.one("SELECT config FROM projects WHERE id=?", (project,)) if project else None
        try:
            overrides = json.loads(override["config"]).get("models", {}) if override and isinstance(
                json.loads(override["config"]), dict) else {}
        except (TypeError, ValueError):
            overrides = {}
        return {"providers": items, "models": config["models"], "task_proofs": task_proofs, "overrides": overrides,
                "keychain": platform.system() == "Darwin", "project": project,
                "global_models": self.runtime.config()["models"]}

    def _credential_in_use(self, reference, mode):
        """当前配置和未结束运行的封存配置都可能继续使用旧凭据。"""
        references = self._credential_references()
        return references is None or (reference, mode) in references

    def _credential_references(self):
        configs = [self.runtime.config()]
        for row in self.store.query("SELECT id FROM projects"):
            try:
                configs.append(self.runtime.config(row["id"]))
            except (ValueError, KeyError, TypeError):
                return None
        for row in self.store.query("SELECT config FROM runs WHERE ended IS NULL"):
            try:
                config = json.loads(row["config"])
            except (ValueError, TypeError):
                return None
            if (not isinstance(config, dict) or not isinstance(config.get("providers"), list)
                    or any(not isinstance(provider, dict) for provider in config["providers"])):
                # 无法证明旧快照不再引用凭据时，保守保留，待快照修复或运行结束后重试。
                return None
            configs.append(config)
        return {(provider["secret_ref"], provider.get("credential")) for config in configs
                for provider in config["providers"] if provider.get("secret_ref")}

    def _pending_credentials(self):
        try:
            pending = self.store.setting("credential-cleanup-pending", {})
        except (ValueError, TypeError):
            raise CenterError("invalid_credential_registry") from None
        if not isinstance(pending, dict) or len(pending) > MAX_RETIRED_REFERENCES:
            raise CenterError("invalid_credential_registry")
        normalized = {}
        for reference, modes in pending.items():
            try:
                Credentials.check_reference(reference)
            except CredentialError:
                raise CenterError("invalid_credential_registry") from None
            # 兼容最初的 reference -> mode 格式，新的条目保留同一引用的各存储后端。
            modes = [modes] if isinstance(modes, str) else modes
            if (not isinstance(modes, list) or not 1 <= len(modes) <= len(CREDENTIAL_MODES)
                    or any(not isinstance(mode, str) or mode not in CREDENTIAL_MODES for mode in modes)):
                raise CenterError("invalid_credential_registry")
            normalized[reference] = sorted(set(modes))
        return normalized

    def _retire_credential(self, provider):
        if provider and provider.get("credential") in CREDENTIAL_MODES and provider.get("secret_ref"):
            # 在创建凭据或改变配置前持久登记；不保存密钥材料。
            pending = self._pending_credentials()
            reference, mode = provider["secret_ref"], provider["credential"]
            Credentials.check_reference(reference)
            if reference not in pending and len(pending) >= MAX_RETIRED_REFERENCES:
                raise CenterError("credential_registry_full")
            pending[reference] = sorted(set(pending.get(reference, []) + [mode]))
            self.store.put_setting("credential-cleanup-pending", pending)

    def _forget_credential(self, provider):
        pending = self._pending_credentials()
        reference, mode = provider["secret_ref"], provider["credential"]
        modes = pending.get(reference, [])
        if mode in modes:
            modes.remove(mode)
            if not modes:
                del pending[reference]
            self.store.put_setting("credential-cleanup-pending", pending)

    def cleanup_credentials(self):
        """重试清理已登记且没有当前配置或未结束运行引用的凭据。"""
        with self.runtime.dispatch_lock:
            if self.runtime.updates.is_busy():
                return
            pending = self._pending_credentials()
            references = self._credential_references()
            if references is None:
                return
            attempts = 0
            for reference, modes in list(pending.items()):
                for mode in list(modes):
                    if (reference, mode) in references:
                        continue
                    if attempts >= 32:
                        break
                    attempts += 1
                    try:
                        self.credentials.delete(reference, mode)
                    except (CredentialError, OSError):
                        self.store.event("credential_cleanup_failed",
                                         "Retired provider credential could not be deleted; cleanup will retry")
                    else:
                        modes.remove(mode)
                if not modes:
                    del pending[reference]
                if attempts >= 32:
                    break
            self.store.put_setting("credential-cleanup-pending", pending)

    def save_provider(self, data, authentication, project=None):
        with self.runtime.dispatch_lock:
            return self._save_provider(data, authentication, project)

    def _save_provider(self, data, authentication, project=None):
        if not isinstance(data, dict) or not isinstance(authentication, dict):
            raise CenterError("invalid_provider")
        if set(data) - {"id", "name", "base_url", "protocol", "env_key"} or set(authentication) - {"mode", "value"}:
            raise CenterError("invalid_provider")
        self._pending_credentials()
        config = self.runtime.config(project)
        provider = {**data}
        provider.setdefault("id", "provider_" + uid()[:10])
        old = next((p for p in config["providers"] if p["id"] == provider["id"]), None)
        mode = authentication.get("mode", "none")
        if mode not in ["keychain", "session", "file", "env", "none"]:
            raise CenterError("invalid_mode")
        provider["credential"] = mode
        provider["env_key"] = provider.get("env_key", "") if mode == "env" else ""
        secret = authentication.get("value", "")
        if not isinstance(secret, str):
            raise CredentialError("invalid_key")
        fresh = False
        if mode in ["keychain", "session", "file"]:
            if secret:
                provider["secret_ref"] = uuid.uuid4().hex
                fresh = True
            elif old and old.get("credential") == mode and old.get("base_url") == provider.get("base_url") and old.get("protocol", "codex") == provider.get("protocol", "codex"):
                provider["secret_ref"] = old["secret_ref"]
            else:
                raise CredentialError("missing_key")
        providers = [provider if p["id"] == provider["id"] else p for p in config["providers"]]
        if not old:
            providers.append(provider)
        updated = merge(config, {"providers": providers})
        validate(updated)
        if not project:
            for row in self.store.query("SELECT config FROM projects"):
                # 写入侧校验：行数据损坏时直接暴露错误，不静默降级通过验证。
                validate(merge(updated, json.loads(row["config"])))
        registered = False
        try:
            if old and (old.get("secret_ref"), old.get("credential")) != (provider.get("secret_ref"), mode):
                self._retire_credential(old)
            if fresh:
                self._retire_credential(provider)
                registered = True
                self.credentials.put(provider["secret_ref"], mode, secret)
            self.runtime.configure({"providers": providers}, project)
        except BaseException:
            if registered:
                try:
                    # configure 可能在配置已提交、事件写入失败时抛出；先证明新密钥未被引用。
                    if not self.runtime.updates.is_busy() and not self._credential_in_use(provider["secret_ref"], mode):
                        self.credentials.delete(provider["secret_ref"], mode)
                        self._forget_credential(provider)
                except Exception:
                    # 持久意向保留供维护重试，不以回滚故障覆盖原始异常。
                    pass
            raise
        if fresh:
            self._forget_credential(provider)
        if old and self.signature(old) != self.signature(provider):
            previous = self.directory(old, project)
            preferences = [{k: v for k, v in model.items() if k in ["id", "name", "name_override", "enabled", "manual",
                                                                      "favorite", "unit_price", "prices",
                                                                      "capability_override"]}
                           for model in previous.get("models", []) if isinstance(model, dict)]
            for model in preferences:
                model["missing"] = not model.get("manual", False)
            self._save_directory(self.key(provider, project), provider, project, {"models": preferences, "fetched": None, "truncated": False})
        self.cleanup_credentials()
        return {"id": provider["id"], "saved": True}

    def remove_provider(self, provider_id, project=None):
        with self.runtime.dispatch_lock:
            return self._remove_provider(provider_id, project)

    def _remove_provider(self, provider_id, project=None):
        self._pending_credentials()
        config = self.runtime.config(project)
        removed = self.provider(provider_id, project)
        if provider_id in {p["id"] for p in BUILTINS}:
            raise CenterError("builtin_provider")
        providers = [p for p in config["providers"] if p["id"] != provider_id]
        self._retire_credential(removed)
        try:
            self.runtime.configure({"providers": providers}, project)
        except ValueError:
            raise CenterError("provider_in_use") from None
        self.cleanup_credentials()
        self.store.execute("DELETE FROM settings WHERE key=?", ("model-preferences:" + (project or "global") + ":" + provider_id,))
        return {"removed": True}

    @staticmethod
    def _has_custom_name(model):
        # 旧目录没有标记；仅将手动模型中不同于 ID 的名称视为用户名称。
        return model.get("name_override", bool(model.get("manual") and model.get("name")
                                               and model["name"] != model["id"]))

    def fetch(self, provider_id, project=None):
        key = (project, provider_id)
        # Register in-flight work and check update admission in the same critical
        # section, so a directory request cannot start after the barrier was
        # declared idle, nor look idle while the request is running.
        with self.runtime.dispatch_lock:
            if self.runtime.updates.is_busy():
                raise CenterError("update_in_progress")
            with self.lock:
                if key in self.catalog_inflight or len(self.catalog_inflight) >= 4:
                    raise CenterError("catalog_busy")
                self.catalog_inflight.add(key)
        try:
            return self._fetch(provider_id, project)
        finally:
            with self.lock:
                self.catalog_inflight.discard(key)

    def _fetch(self, provider_id, project=None):
        with self.runtime.dispatch_lock:
            if self.runtime.updates.is_busy():
                raise CenterError("update_in_progress")
        provider = self.provider(provider_id, project)
        signature = self.signature(provider)
        key = self.key(provider, project, signature=signature)
        try:
            secret = None if provider["id"] in {p["id"] for p in BUILTINS} else self.credentials.get(provider)
            if provider_id == "opencode":
                result = list_models(provider_id, secret, config=self.runtime.config(project))
            else:
                result = list_models(provider_id if provider["id"] in {p["id"] for p in BUILTINS} else provider, secret)
        except (CatalogError, CredentialError) as exc:
            with self.runtime.dispatch_lock, self.lock:
                if not self.runtime.updates.is_busy() and self.signature(self.provider(provider_id, project)) == signature:
                    previous = self.directory(provider, project, cache_key=key)
                    previous.update(error=exc.code, attempted=time.time())
                    self._save_directory(key, provider, project, previous)
            raise
        with self.runtime.dispatch_lock, self.lock:
            if self.runtime.updates.is_busy():
                raise CenterError("update_in_progress")
            if self.signature(self.provider(provider_id, project)) != signature:
                raise CenterError("connection_changed")
            previous = self.directory(provider, project, cache_key=key)
            before = {m["id"]: m for m in previous.get("models", []) if isinstance(m, dict) and "id" in m}
            models = []
            for model in result.get("models", []):
                if not isinstance(model, dict) or "id" not in model:
                    continue
                old = before.pop(model["id"], {})
                custom_name = self._has_custom_name(old)
                models.append({**model, "enabled": old.get("enabled", model.get("kind") not in NON_AGENT),
                               "manual": old.get("manual", False), "missing": False, "name_override": custom_name,
                               **({"name": old["name"]} if custom_name else {}),
                               **{k: old[k] for k in ["verified", "probes", "last_attempt", "favorite", "unit_price",
                                                      "prices", "capability_override"] if k in old}})
            retained = sorted(before.values(), key=lambda model: not (model.get("manual") or model.get("favorite") or
                              model.get("name_override") or model.get("unit_price") is not None or bool(model.get("prices")) or
                              bool(model.get("capability_override"))))
            omitted = len(models) + len(retained) > 2000
            if omitted and any(m.get("manual") or m.get("favorite") or m.get("name_override") or m.get("unit_price") is not None
                               or bool(m.get("prices")) or bool(m.get("capability_override"))
                               for m in retained[max(0, 2000 - len(models)):]):
                raise CenterError("too_many_models")
            models.extend({**model, "missing": not model.get("manual", False)} for model in retained[:max(0, 2000 - len(models))])
            directory = {"models": models, "fetched": time.time(), "truncated": result.get("truncated", False) or omitted}
            self._save_directory(key, provider, project, directory)
        return directory

    def _apply_capability_override(self, model, raw, provider):
        """按字段合并人工覆盖；None/空值只清除该字段，校验失败不写入。"""
        if raw is None:
            model.pop("capability_override", None)
            return
        if not isinstance(raw, dict):
            raise CenterError("invalid_capability")
        merged = dict(model.get("capability_override") or {})
        for key, value in raw.items():
            if value is None or (key in ("source_url", "note") and isinstance(value, str)
                                 and not value.strip()):
                merged.pop(key, None)
            else:
                merged[key] = value
        if not merged:
            model.pop("capability_override", None)
            return
        try:
            normalize_capability_override(merged)
            # 人工覆盖的日期由服务器写入，表示本次覆盖/核对时间；客户端不能伪造供应商变更日期。
            merged["updated_at"] = time.strftime("%Y-%m-%d")
            normalized = normalize_capability_override(merged)
            model_capabilities(model["id"], provider.get("protocol", "codex"), normalized)
        except (TypeError, ValueError):
            raise CenterError("invalid_capability") from None
        model["capability_override"] = normalized

    def edit_model(self, provider_id, data, project=None):
        if not isinstance(data, dict) or set(data) - {"id", "name", "enabled", "manual", "favorite", "unit_price", "prices",
                                                      "capability_override"} or not re.fullmatch(r"[a-zA-Z0-9._/:-]{1,256}", str(data.get("id", ""))):
            raise CenterError("invalid_model")
        if "enabled" in data and type(data["enabled"]) is not bool or "manual" in data and type(data["manual"]) is not bool:
            raise CenterError("invalid_model")
        if "name" in data and (not isinstance(data["name"], str)
                               or len(data["name"].strip()) > 160 and data["name"].strip() != data["id"]):
            raise CenterError("invalid_model")
        if "favorite" in data and type(data["favorite"]) is not bool:
            raise CenterError("invalid_model")
        if "unit_price" in data and data["unit_price"] is not None and (type(data["unit_price"]) not in [int, float] or not 0 <= data["unit_price"] <= 1000000):
            raise CenterError("invalid_model")
        prices_update = None
        if "prices" in data:
            raw = data["prices"]
            if raw is None:
                prices_update = {}
            elif not isinstance(raw, dict) or set(raw) - set(PRICE_FIELDS):
                raise CenterError("invalid_model")
            else:
                try:
                    cleaned = unit_prices(raw, strict=True)
                except ValueError:
                    raise CenterError("invalid_model") from None
                prices_update = ({} if not raw or
                                 (set(raw) == set(PRICE_FIELDS) and all(value is None for value in raw.values()))
                                 else {field: cleaned.get(field) for field in PRICE_FIELDS if field in raw})
        with self.lock:
            provider = self.provider(provider_id, project)
            key = self.key(provider, project)
            directory = self.directory(provider, project, cache_key=key)
            if not isinstance(directory.get("models"), list):
                directory["models"] = []
            model = next((m for m in directory["models"] if isinstance(m, dict) and m.get("id") == data["id"]), None)
            if not model:
                if len(directory["models"]) >= 1500:
                    raise CenterError("too_many_models")
                model = {"id": data["id"], "name": data["id"], "enabled": True, "manual": True, "missing": False}
                directory["models"].append(model)
            if model.get("kind") in NON_AGENT and data.get("enabled"):
                raise CenterError("unsupported_model_kind")
            if "name" in data:
                name = data["name"].strip()
                model.update(name=name or data["id"], name_override=bool(name and name != data["id"]))
            model.update({k: v for k, v in data.items() if k in ["enabled", "favorite", "unit_price"]})
            if prices_update is not None:
                if not prices_update:
                    model.pop("prices", None)
                else:
                    merged = dict(model["prices"]) if isinstance(model.get("prices"), dict) else {}
                    for field, price in prices_update.items():
                        if price is None:
                            merged.pop(field, None)
                        else:
                            merged[field] = price
                    if merged:
                        model["prices"] = merged
                    else:
                        model.pop("prices", None)
            if "capability_override" in data:
                self._apply_capability_override(model, data["capability_override"], provider)
            if data.get("manual"):
                model.update(manual=True, missing=False)
            self._save_directory(key, provider, project, directory)
        return {"saved": True}

    def resume_provider(self, provider_id, project=None):
        self.provider(provider_id, project)
        ProviderHealth(self.store).reset(self.runtime.config(project), provider_id, project or "model-center")
        self.store.event("provider_resumed", "Provider resumed by user", project, data={"provider": provider_id})
        return {"saved": True, "resumed_tasks": self.runtime.resume_provider_tasks(provider_id, project)}

    def diagnose(self, provider_id, model_id, project=None):
        """Read-only route diagnostics; no paid model call or network probe is made."""
        config = self.runtime.config(project)
        provider = self.provider(provider_id, project)
        capabilities = self.capabilities(provider_id, model_id, project)
        health = ProviderHealth(self.store).diagnostics(
            config, provider_id, project or "model-center", model_id)
        directory = self.directory(provider, project)
        entry = next((item for item in directory.get("models", []) if item.get("id") == model_id), None)
        credential = self.credentials.status(provider)
        source = provider.get("env_key") or provider.get("credential", "none")
        return {**engine_for(provider.get("protocol", "codex")).diagnose(),
                "provider": provider_id, "model": model_id,
                "capabilities": capabilities, "health": health,
                "credential_status": credential, "credential_source": source, "catalog": {
                    "fetched": bool(directory.get("fetched")),
                    "present": entry is not None,
                    "missing": bool(entry and entry.get("missing")),
                    "truncated": bool(directory.get("truncated")),
                },
                "paid_probe": False}

    def save_routes(self, routes, project=None, inherit=_UNSET_INHERIT):
        with self.runtime.dispatch_lock:
            return self._save_routes(routes, project, inherit)

    def _save_routes(self, routes, project, inherit):
        global_models = self.runtime.config()["models"]
        if not isinstance(routes, dict) or set(routes) != set(global_models):
            raise CenterError("invalid_routes")
        if inherit is not _UNSET_INHERIT:
            if (not project or not isinstance(inherit, list)
                    or any(not isinstance(role, str) or role not in global_models for role in inherit)):
                raise CenterError("invalid_routes")
            # 在同一配置锁内解析继承意图，旧草稿值不能成为项目覆盖。
            routes = {**routes, **{role: copy.deepcopy(global_models[role]) for role in inherit}}
        config = self.runtime.config(project)
        validate(merge(config, {"models": routes}))
        if project:
            override = json.loads(self.runtime.project(project)["config"])
            override.pop("models", None)
            global_models = self.runtime.config()["models"]
            differences = {role: route for role, route in routes.items() if route != global_models[role]}
            if differences:
                override["models"] = differences
            validate(merge(self.runtime.config(), override))
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE projects SET config=? WHERE id=?", (encode(override), project))
                key = "config-revision:" + project
                row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
                revision = int(row["value"]) if row and str(row["value"]).isdigit() else 0
                db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, str(revision + 1)))
                db.execute("INSERT INTO events(project,run,kind,message,data,created) "
                           "VALUES (?,NULL,'config','Model routes updated',?,?)",
                           (project, encode({"models": differences}), time.time()))
            self.runtime.wake.set()
        else:
            self.runtime.configure({"models": routes})
        return {"saved": True, "models": self.runtime.config(project)["models"]}

    def probe(self, provider_id, model_id, effort="default", project=None):
        config = self.runtime.config(project)
        route = {"provider": provider_id, "model": model_id, "effort": effort, "fallback": None}
        validate(merge(config, {"models": {"planning": route}}))
        provider = self.provider(provider_id, project)
        signature = self.signature(provider)
        key = self.key(provider, project, signature=signature)
        config = copy.deepcopy(config)
        config["models"]["probe"] = route
        run = "model-test-" + uid()
        with self.runtime.dispatch_lock:
            if self.runtime.updates.is_busy():
                raise CenterError("update_in_progress")
            if self.busy >= 4:
                raise CenterError("probe_busy")
            self.busy += 1
        try:
            with tempfile.TemporaryDirectory(prefix="rsi-model-test-") as workspace:
                expected = "RSI_OK"
                prompt = 'Call finish with {"summary":"RSI_OK"}. Do not read files or run commands.'
                if engine_for(provider.get("protocol", "codex")).binary:
                    expected = uuid.uuid4().hex
                    (Path(workspace) / "probe.txt").write_text(expected)
                    prompt = 'Read probe.txt using a file-reading tool. Return JSON with summary equal to its exact content. Do not modify files or run other commands.'
                result = CodexAgent(self.store).invoke("probe", prompt,
                                                       workspace, project or "model-center", run, config, protected=[p["path"] for p in self.store.query("SELECT path FROM projects")])
            if result != {"summary": expected}:
                raise CenterError("probe_failed")
            with self.runtime.dispatch_lock, self.lock:
                if self.signature(self.provider(provider_id, project)) != signature:
                    raise CenterError("connection_changed")
                self.edit_model(provider_id, {"id": model_id}, project)
                directory = self.directory(provider, project, cache_key=key)
                model = next((m for m in directory.get("models", []) if isinstance(m, dict) and m.get("id") == model_id), None)
                if model is None:
                    model = {"id": model_id, "name": model_id}
                    directory.setdefault("models", []).append(model)
                model["verified"] = {"at": time.time(), "effort": effort, "kind": "structured_tool",
                                     "version": __version__, "compatibility": compatibility(config)}
                model.pop("last_attempt", None)
                model.setdefault("probes", {})[effort] = {**model["verified"], "state": "pass"}
                self._save_directory(key, provider, project, directory)
            return {"verified": model["verified"], "calls": self.store.query("SELECT state,tokens,seconds FROM calls WHERE run=?", (run,))}
        except Exception as exc:
            code = "default_effort_required" if "requires effort=default" in str(exc) else error_code(exc)
            try:
                with self.runtime.dispatch_lock, self.lock:
                    if self.signature(self.provider(provider_id, project)) == signature:
                        self.edit_model(provider_id, {"id": model_id}, project)
                        directory = self.directory(provider, project, cache_key=key)
                        model = next((m for m in directory.get("models", []) if isinstance(m, dict) and m.get("id") == model_id), None)
                        if model is None:
                            model = {"id": model_id, "name": model_id}
                            directory.setdefault("models", []).append(model)
                        proof = {"at": time.time(), "effort": effort, "state": "fail", "code": code}
                        if code in ["budget_exhausted", "provider_paused", "missing_key", "keychain_locked", "keychain_unavailable", "keychain_failed", "default_effort_required"]:
                            model["last_attempt"] = proof
                        else:
                            model.pop("last_attempt", None)
                            model.setdefault("probes", {})[effort] = proof
                            if model.get("verified", {}).get("effort") == effort:
                                model.pop("verified", None)
                        self._save_directory(key, provider, project, directory)
            except Exception:
                # 失败记录写入不成功时，绝不用目录更新错误掩盖原始探测错误。
                pass
            raise CenterError(code) from None
        finally:
            with self.runtime.dispatch_lock:
                self.busy -= 1
