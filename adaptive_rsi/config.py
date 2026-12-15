import copy
import json
import re
from urllib.parse import urlsplit

from .engine_adapters import CLAUDE_TOKEN, PI_TOKEN, ENGINES, engine_for


class WriteNotEnabled(ValueError):
    code = "write_not_enabled"


class InvalidDeploymentHealth(ValueError):
    # Health URL cannot supply a usable origin or port.
    pass


BUILTIN_PROVIDERS = [
    {"id": "openai", "name": "Codex", "protocol": "codex_login", "base_url": "", "env_key": ""},
    {"id": "opencode", "name": "OpenCode", "protocol": "opencode", "base_url": "", "env_key": ""},
    {"id": "ollama", "name": "Ollama", "protocol": "ollama", "base_url": "http://127.0.0.1:11434", "env_key": ""},
    {"id": "lmstudio", "name": "LM Studio", "protocol": "chat_completions", "base_url": "http://127.0.0.1:1234/v1", "env_key": ""},
    {"id": "claude_code", "name": "Claude Code CLI", "protocol": "claude_code", "base_url": "",
     "env_key": CLAUDE_TOKEN, "credential": "env"},
    {"id": "pi", "name": "pi CLI", "protocol": "pi", "base_url": "",
     "env_key": PI_TOKEN, "credential": "env"},
]

DEFAULTS = {
    "sources": {"inspection": True, "issues": True},
    "inspection": {"module_paths": []},
    "schedule": {"light_minutes": 60, "issues_minutes": 60, "deep_minutes": 60,
                 "weight": 1, "working_hours": [0, 24], "timezone": "Asia/Shanghai"},
    "providers": [],
    "cli_writes": {"claude_code": False, "pi": False},
    "models": {
        "analysis": {"provider": "openai", "model": "gpt-6.1-sol", "effort": "high", "fallback": None},
        "planning": {"provider": "openai", "model": "gpt-6.1-sol", "effort": "high", "fallback": None},
        "implementation": {"provider": "openai", "model": "gpt-6-luna", "effort": "max", "fallback": None},
        "review": {"provider": "openai", "model": "gpt-6.1-sol", "effort": "high", "fallback": None},
        "evolution": {"provider": "openai", "model": "gpt-6.1-sol", "effort": "high", "fallback": None},
    },
    "review": {"block_on": "medium"},
    "recovery": {"provider_retry_minutes": 0, "reuse_sealed_checkpoints": False},
    "deadlines": {"preparation_seconds": 900, "model_seconds": 3600, "evaluation_seconds": 3600},
    "triage": {"policy": "Prioritize evidenced defects and meaningful user benefit; avoid cosmetic churn and speculative rewrites."},
    "updates": {"mode": "notify", "interval_minutes": 1440, "auto_policy": "patch", "require_provenance": False},
    "limits": {"daily_calls": 0, "run_calls": 0, "run_seconds": 0,
               "command_seconds": 3600, "concurrency": 1, "retries": 1,
               "max_output_mb": 12, "max_changed_files": 0, "retention_days": 30,
               "min_free_disk_mb": 0, "min_available_memory_mb": 0},
    "sandbox": {"backend": "auto", "image": "python:3.12-slim",
                "worker_image": "adaptive-rsi-worker:local", "memory_mb": 2048,
                "cpus": 2, "pids": 128},
    "github": {"repository": "", "labels": [], "exclude_labels": ["wontfix", "duplicate"],
               "max_issues": 100},
    "delivery": {"mode": "local", "auto_merge": False, "base_branch": "", "feedback_minutes": 1440,
                 "release": {"enabled": False, "workflow": "", "ref": "", "sha": ""},
                 "deploy": {"enabled": False, "workflow": "", "ref": "", "sha": "", "health_url": "", "automatic_rollback": False,
                            "health_attempts": 1, "health_interval_seconds": 10, "health_warmup_seconds": 0,
                            "health_consecutive_successes": 1, "health_urls": [],
                            "rollback_data_policy": "manual", "rollback_recovery_notes": ""}},
    "checks": [],
    # 行为类任务默认可以在没有具名回归测试的情况下开工；打开后要求计划先说出
    # 「哪些既有测试钉住了不能变的行为」，说不出来就当作规格没想清楚，不进实现。
    "specification": {"require_preserved_tests": False},
    # 探测到的检查默认仍会加入完整检查面，防止候选缩小检查范围；探测对当前
    # 运行环境明显不适用时（例如容器里没有对应工具链），可以显式关掉。
    "detected_checks": True,
    "validation": {"controls": [], "affected_check_scheduling": False},
    "environment": {"seed_paths": [], "setup": [], "max_seed_mb": 1024},
    "evolution": {"enabled": True, "every_completed": 5, "auto_promote": True,
                  "min_cases_per_split": 3, "repeats": 2, "max_calls": 0,
                  "max_cost_ratio": 1.25, "max_holdout_uses": 3, "ablation_cases": 0,
                  "allow_synthetic_promotion": False,
                  "monitor_tasks": 5, "archive_limit": 50},
}


def merge(*layers):
    result = {}
    for layer in layers:
        if not isinstance(layer, dict):
            raise ValueError("Configuration layer must be an object")
        for key, value in layer.items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = merge(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
    return result


def within_hours(hour, hours):
    start, end = hours
    return start <= hour < end if start < end else hour >= start or hour < end


def _validate(config, *, _ignore_invalid_health_urls=False):
    def shape(values, template, path=""):
        for key, value in values.items():
            if key not in template:
                raise ValueError("Unknown setting: " + path + key)
            expected = template[key]
            if isinstance(expected, dict):
                if not isinstance(value, dict):
                    raise ValueError(path + key + " must be an object")
                shape(value, expected, path + key + ".")
            elif expected is not None and not (type(value) is type(expected) or
                                               type(expected) is float and type(value) in [int, float]):
                raise ValueError(path + key + " has the wrong type")
    shape(config, DEFAULTS)
    config = merge(DEFAULTS, config)
    from pathlib import PurePosixPath
    module_paths = config["inspection"]["module_paths"]
    if len(module_paths) > 100:
        raise ValueError("At most 100 inspection module path rules are allowed")
    modules = set()
    for rule in module_paths:
        if not isinstance(rule, dict) or set(rule) != {"cwd", "paths"}:
            raise ValueError("Inspection module rules require cwd and paths")
        cwd, paths = rule["cwd"], rule["paths"]
        if relative_path(cwd) != str(PurePosixPath(cwd)) or cwd in modules:
            raise ValueError("Inspection module cwd must be unique and normalized")
        if not isinstance(paths, list) or not 1 <= len(paths) <= 32:
            raise ValueError("Inspection module rules require 1 to 32 paths")
        for path in paths:
            if relative_path(path) != str(PurePosixPath(path)) or path == ".":
                raise ValueError("Inspection paths must be normalized project-relative files or directories")
        modules.add(cwd)
    controls = config["validation"]["controls"]
    if len(controls) > 32:
        raise ValueError("At most 32 maintainer controls are allowed")
    identifiers = set()
    for control in controls:
        if not isinstance(control, dict) or set(control) != {"id", "criterion", "source", "files"}:
            raise ValueError("Controls require id, criterion, source and files")
        for key in ("id", "criterion", "source"):
            if not isinstance(control[key], str) or not control[key].strip() or len(control[key]) > 2000:
                raise ValueError("Control identity and descriptions must be nonempty bounded text")
        if control["id"] in identifiers:
            raise ValueError("Controls require unique IDs")
        identifiers.add(control["id"])
        if not isinstance(control["files"], list) or not 1 <= len(control["files"]) <= 64:
            raise ValueError("Controls require 1..64 fixture files")
        total = 0
        paths = set()
        for item in control["files"]:
            if not isinstance(item, dict) or set(item) != {"path", "content"} or not isinstance(item["content"], str):
                raise ValueError("Control files require path and text content")
            path = relative_path(item["path"])
            if path in paths:
                raise ValueError("Control file paths must be unique")
            paths.add(path)
            total += len(item["content"].encode("utf-8"))
        if total > 1024 * 1024:
            raise ValueError("Control fixture too large")
    if any(type(value) is not int or not 1 <= value <= 86400 for value in config['deadlines'].values()):
        raise ValueError('Stage deadlines must be 1..86400 seconds')
    if type(config.get("detected_checks")) is not bool:
        raise ValueError("detected_checks must be true or false")
    if type((config.get("specification") or {}).get("require_preserved_tests")) is not bool:
        raise ValueError("specification.require_preserved_tests must be true or false")
    if not 0 <= config["recovery"]["provider_retry_minutes"] <= 1440:
        raise ValueError("provider_retry_minutes must be 0..1440")
    if type(config["recovery"].get("reuse_sealed_checkpoints")) is not bool:
        raise ValueError("reuse_sealed_checkpoints must be true or false")
    # 旧额度字段仅用于读取历史配置，不再阻断运行；command_seconds 是安全超时而非额度，单独保留。
    for key in ["daily_calls", "run_calls", "run_seconds", "max_changed_files"]:
        config["limits"][key] = 0
    config["evolution"]["max_calls"] = 0
    if config["limits"]["command_seconds"] == 0:
        # 0.5.104 及之前把它当作额度清零；0 视为缺省，恢复安全超时。
        config["limits"]["command_seconds"] = DEFAULTS["limits"]["command_seconds"]
    if not 60 <= config["limits"]["command_seconds"] <= 86400:
        raise ValueError("Invalid command timeout: command_seconds must be 60..86400")
    if any(not 0 <= config['limits'][key] <= 1048576 for key in ('min_free_disk_mb', 'min_available_memory_mb')):
        raise ValueError('Resource admission thresholds must be 0..1048576 MiB')
    providers = {p["id"] for p in BUILTIN_PROVIDERS}
    if len(config["providers"]) > 100:
        raise ValueError("Too many model providers")
    for provider in config["providers"]:
        if not isinstance(provider, dict) or set(provider) - {"id", "name", "base_url", "env_key", "protocol", "credential", "secret_ref"} or not {"id", "name", "base_url", "env_key"}.issubset(provider):
            raise ValueError("Provider requires id, name, base_url, env_key and optional protocol; never store API keys")
        if not all(isinstance(value, str) for value in provider.values()):
            raise ValueError("Provider fields must be strings")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", provider["id"]) or provider["id"] in providers:
            raise ValueError("Invalid, duplicate or reserved provider id")
        providers.add(provider["id"])
        endpoint = urlsplit(provider["base_url"])
        local = endpoint.hostname in ["localhost", "127.0.0.1", "::1"]
        if any(c.isspace() or ord(c) < 32 for c in provider["base_url"]) or \
                not endpoint.hostname or endpoint.username is not None or endpoint.password is not None or \
                endpoint.query or endpoint.fragment or not (endpoint.scheme == "https" or endpoint.scheme == "http" and local):
            raise ValueError("Provider URL requires HTTPS (HTTP allowed on loopback), without credentials or query")
        if not provider["name"].strip() or len(provider["name"]) > 100:
            raise ValueError("Provider requires a short display name")
        if provider["env_key"] and not re.fullmatch(r"[A-Z_][A-Z0-9_]*", provider["env_key"]):
            raise ValueError("env_key must be an environment variable name, not a secret")
        if provider["env_key"] in (CLAUDE_TOKEN, PI_TOKEN):
            raise ValueError("CLI credentials are reserved for their own CLI")
        adapter = ENGINES.get(provider.get("protocol", "codex"))
        if not adapter or not adapter.configurable:
            raise ValueError("Unsupported model protocol")
        mode = provider.get("credential", "env")
        if mode not in ["env", "keychain", "session", "file", "none"]:
            raise ValueError("Unsupported credential mode")
        if mode in ["keychain", "session", "file"]:
            if provider["env_key"] or not re.fullmatch(r"[a-f0-9]{32}", provider.get("secret_ref", "")):
                raise ValueError("Stored credentials require a reference, not an environment variable or key")
        elif provider.get("secret_ref"):
            raise ValueError("Unexpected credential reference")
    engines = {p["id"]: engine_for(p.get("protocol", "codex")) for p in BUILTIN_PROVIDERS + config["providers"]}
    for role, route in config["models"].items():
        for item in [route, route.get("fallback")]:
            if item is None:
                continue
            if not isinstance(item, dict) or set(item) - {"provider", "model", "effort", "fallback"} or \
                    not isinstance(item.get("model"), str) or not re.fullmatch(r"[a-zA-Z0-9._/:-]+", item["model"]):
                raise ValueError("Invalid model route for " + role)
            if not isinstance(item.get("provider", "openai"), str) or item.get("provider", "openai") not in providers:
                raise ValueError("Unknown model provider for " + role)
            if item is not route and item.get("fallback") is not None:
                raise ValueError("Nested fallback routes are not supported")
            adapter = engines[item.get("provider", "openai")]
            if role not in adapter.roles(config):
                raise WriteNotEnabled("write_not_enabled: " + adapter.protocol + " / " + role)
            if adapter.protocol in ("claude_code", "pi") and item.get("effort") != "default":
                raise ValueError("default_effort_required: " + adapter.protocol)
            if adapter.protocol == "pi" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", item["model"]):
                raise ValueError("pi requires a plain Anthropic model ID")
            if adapter.protocol == "opencode":
                if "/" not in item["model"]:
                    raise ValueError("OpenCode model requires provider/model")
                if not isinstance(item.get("effort"), str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", item["effort"]):
                    raise ValueError("Invalid OpenCode model variant for " + role)
            elif item.get("effort") not in ["default", "low", "medium", "high", "xhigh", "max", "ultra"]:
                raise ValueError("Invalid reasoning effort for " + role)
            if "luna" in item["model"] and item["effort"] == "ultra":
                raise ValueError("Luna supports max, not ultra")
    if config["review"]["block_on"] not in ["low", "medium", "high"]:
        raise ValueError("Review blocking threshold must be low, medium or high")
    if not config["triage"]["policy"].strip() or len(config["triage"]["policy"]) > 4000:
        raise ValueError("Triage policy requires 1..4000 characters")
    if config["updates"]["mode"] not in ["manual", "notify", "automatic"] or not 60 <= config["updates"]["interval_minutes"] <= 525600:
        raise ValueError("Invalid update mode or interval (minimum 60 minutes)")
    if config["updates"]["auto_policy"] not in ["patch", "minor", "stable"]:
        raise ValueError("Automatic update policy must be patch, minor or stable")
    for name in ["light_minutes", "issues_minutes", "deep_minutes"]:
        if not 5 <= config["schedule"][name] <= 525600:
            raise ValueError(name + " must be between 5 and 525600")
    hours = config["schedule"]["working_hours"]
    if (len(hours) != 2 or not all(type(x) is int for x in hours) or
            not 0 <= hours[0] < 24 or not 0 <= hours[1] <= 24 or hours[0] == hours[1]):
        raise ValueError("working_hours requires different start/end hours in 0..24; start must be below 24")
    from zoneinfo import ZoneInfo
    ZoneInfo(config["schedule"]["timezone"])
    for key, value in config["limits"].items():
        zero_allowed = key in ["retries", "daily_calls", "run_calls", "run_seconds", "max_changed_files",
                               "min_free_disk_mb", "min_available_memory_mb"]
        if value < (0 if zero_allowed else 1) or value > 10000000:
            raise ValueError("Invalid positive limit: " + key)
    if config["limits"]["concurrency"] > 4:
        raise ValueError("Maximum concurrency is 4")
    if config["sandbox"]["backend"] not in ["auto", "seatbelt", "docker"]:
        raise ValueError("Unsupported sandbox")
    for image in [config["sandbox"]["image"], config["sandbox"]["worker_image"]]:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/:@-]*", image):
            raise ValueError("Invalid container image")
    for key in ["memory_mb", "cpus", "pids"]:
        if config["sandbox"][key] < 1:
            raise ValueError("Sandbox limits must be positive")
    repo = config["github"]["repository"]
    if repo and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Repository must be owner/name")
    if not 1 <= config["github"]["max_issues"] <= 1000:
        raise ValueError("max_issues must be 1..1000")
    for field in ["labels", "exclude_labels"]:
        if not all(isinstance(x, str) and len(x) <= 100 for x in config["github"][field]):
            raise ValueError("Invalid issue labels")
    if not 1 <= config["schedule"]["weight"] <= 10:
        raise ValueError("Project weight must be 1..10")
    delivery = config["delivery"]
    if delivery["mode"] not in ["local", "pr"] or delivery["auto_merge"] and delivery["mode"] != "pr":
        raise ValueError("Automatic merge requires PR delivery")
    for kind in ["release", "deploy"]:
        target = delivery[kind]
        if target["workflow"] and not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", target["workflow"]):
            raise ValueError("Automation workflow must be a fixed .github/workflows YAML file")
        if target["ref"] and (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", target["ref"]) or
                              ".." in target["ref"] or "//" in target["ref"] or target["ref"].endswith("/")):
            raise ValueError("Automation requires a fixed trusted tag")
        if target["sha"] and not re.fullmatch(r"[a-f0-9]{40}", target["sha"]):
            raise ValueError("Automation requires the trusted workflow tag's full commit SHA")
        if target["enabled"] and (not repo or not all(target[k] for k in ["workflow", "ref", "sha"])):
            raise ValueError("Release/deploy requires an explicit project and a pinned workflow tag")
    additional = delivery["deploy"]["health_urls"]
    if (len(additional) > 7 or any(not isinstance(url, str) or not url for url in additional) or
            additional and not delivery["deploy"]["health_url"]):
        raise ValueError("Additional deployment health URLs require a primary URL and at most seven HTTPS targets")
    urls = [delivery["deploy"]["health_url"], *additional]
    if len([url for url in urls if url]) != len(set(url for url in urls if url)):
        raise ValueError("Deployment health URLs must be unique")
    for url in urls:
        if url == "":
            continue
        try:
            try:
                health = urlsplit(url)
            except ValueError:
                raise InvalidDeploymentHealth(
                    "Deployment health URL requires a valid HTTPS address and a port between 1 and 65535"
                ) from None
            if (health.scheme != "https" or not health.hostname or health.username is not None or
                    health.password is not None or health.query or health.fragment or
                    any(c.isspace() or ord(c) < 32 for c in url)):
                raise ValueError("Deployment health URL requires HTTPS without credentials, query or fragment")
            try:
                port = health.port
            except ValueError:
                raise InvalidDeploymentHealth(
                    "Deployment health URL requires a valid HTTPS address and a port between 1 and 65535"
                ) from None
            # Port 0 parses successfully but is treated as 443 by the deployment owner key.
            if port is not None and not 1 <= port <= 65535:
                raise InvalidDeploymentHealth(
                    "Deployment health URL requires a valid HTTPS address and a port between 1 and 65535"
                )
        except InvalidDeploymentHealth:
            if not _ignore_invalid_health_urls:
                raise
            # Continue checking every URL and all validation after the URL loop.
            continue
    if delivery["deploy"]["automatic_rollback"] and not delivery["deploy"]["health_url"]:
        raise ValueError("Automatic deployment rollback requires an explicit health URL")
    if delivery["deploy"]["rollback_data_policy"] not in ("manual", "backward_compatible"):
        raise ValueError("Invalid deployment rollback data compatibility policy")
    if len(delivery["deploy"]["rollback_recovery_notes"]) > 2000:
        raise ValueError("Deployment rollback recovery notes exceed 2000 characters")
    if (not 1 <= delivery["deploy"]["health_attempts"] <= 10 or
            not 1 <= delivery["deploy"]["health_consecutive_successes"] <= delivery["deploy"]["health_attempts"] or
            not 1 <= delivery["deploy"]["health_interval_seconds"] <= 300 or
            not 0 <= delivery["deploy"]["health_warmup_seconds"] <= 900):
        raise ValueError("Invalid deployment health retry policy")
    if not 5 <= delivery["feedback_minutes"] <= 525600:
        raise ValueError("Feedback interval must be at least 5 minutes")
    if delivery["base_branch"] and (delivery["base_branch"].startswith("-") or
            not re.fullmatch(r"[A-Za-z0-9._/-]+", delivery["base_branch"]) or ".." in delivery["base_branch"]):
        raise ValueError("Invalid base branch")
    for path in config["environment"]["seed_paths"]:
        relative_path(path)
        if path in [".", ""]:
            raise ValueError("Seed a dependency directory, not the entire repository")
    if not 1 <= config["environment"]["max_seed_mb"] <= 100000:
        raise ValueError("Invalid dependency snapshot size limit")
    for check in config["checks"] + config["environment"]["setup"]:
        if not isinstance(check, dict) or set(check) - {"name", "cwd", "argv"}:
            raise ValueError("Check must contain name, cwd, argv")
        if not isinstance(check.get("name"), str) or not check["name"].strip() or not isinstance(check.get("argv"), list) or not check["argv"]:
            raise ValueError("Check requires a name and argv array")
        if not all(isinstance(x, str) and "\0" not in x and len(x) < 2000 for x in check["argv"]):
            raise ValueError("Invalid check arguments")
        relative_path(check.get("cwd", "."))
    evo = config["evolution"]
    # 保留旧配置的加载范围；付费试验准入在 evolution 中另行检查晋升可行性。
    for key in ["every_completed", "min_cases_per_split", "repeats",
                "max_holdout_uses", "monitor_tasks", "archive_limit"]:
        if not 1 <= evo[key] <= 1000:
            raise ValueError("Invalid evolution limit: " + key)
    # 0 关闭消融采样；其余与实验规模使用同一上限。
    if type(evo["ablation_cases"]) is not int or not 0 <= evo["ablation_cases"] <= 1000:
        raise ValueError("Invalid evolution ablation limit")
    if not 1 <= evo["max_cost_ratio"] <= 10:
        raise ValueError("Invalid evolution cost ratio")
    return config


def validate(config):
    """Validate configuration strictly, including every deployment health URL."""
    return _validate(config)


def validate_legacy_schedule(config):
    """Validate legacy configuration for schedule comparison and return only its schedule.

    This internal compatibility path ignores InvalidDeploymentHealth, including malformed origins.
    It still raises every other validation error. Its result is only a schedule snapshot and
    must never be used as an authorized or deployable configuration.
    """
    return _validate(config, _ignore_invalid_health_urls=True)["schedule"]


def relative_path(value):
    from pathlib import PurePosixPath
    if not isinstance(value, str) or "\\" in value or "\0" in value:
        raise ValueError("Invalid relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise ValueError("Path must remain inside the project")
    return value


def fingerprint(value):
    import hashlib
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def compatibility(config):
    evidence = {key: config[key] for key in ["models", "providers", "review", "sandbox", "checks", "environment"]}
    # 提案模型只生成候选，不参与生产执行。检查覆盖范围则直接影响证据。
    evidence["models"] = {role: model for role, model in config["models"].items() if role != "evolution"}
    evidence["detected_checks"] = check_detection_enabled(config)
    if config.get("validation", {}).get("controls"):
        evidence["validation"] = config["validation"]
    return fingerprint(evidence)


def check_detection_enabled(config):
    return config.get("detected_checks", True)


def check_compatibility(config):
    return fingerprint({"config": compatibility(config),
                        "detected_checks": check_detection_enabled(config)})
