"""为 CLI 执行器准备独立 HOME；Linux 只挂载本次工作区和必要凭据。"""
import contextlib
import json
import os
import platform
import shutil
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .engine_adapters import EngineError, WRITE_ROLES, engine_for
from .process import Sandbox, docker_mount, run_process


CODEX_AUTH_LOCK = threading.RLock()


def clean_environment():
    return {key: os.environ[key] for key in ["PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR"]
            if key in os.environ}


def container_endpoint(value):
    parsed = urlsplit(value)
    # 0.0.0.0 是 Ollama 等本地服务的常见监听地址写法，同样指向宿主回环。
    if parsed.hostname in ["127.0.0.1", "localhost", "::1", "0.0.0.0"]:
        return urlunsplit(parsed._replace(netloc="host.docker.internal" + (":" + str(parsed.port) if parsed.port else "")))
    return value


@contextlib.contextmanager
def cli_home(workspace):
    parent = Path(workspace) / ".rsi-agent"
    parent.mkdir(exist_ok=True)
    if parent.is_symlink():
        raise ValueError("CLI output directory must not be a symlink")
    with tempfile.TemporaryDirectory(prefix="home-", dir=parent) as directory:
        home = Path(directory)
        home.chmod(0o700)
        yield home


def codex_home(home):
    destination = home / ".codex"
    destination.mkdir()
    source = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "auth.json"
    if source.is_file():
        shutil.copyfile(source, destination / "auth.json")
        (destination / "auth.json").chmod(0o600)
        try:
            return json.loads(source.read_text())
        except (OSError, ValueError):
            return {}
    return {}


def sync_codex_oauth(home, original):
    """保留刷新后的登录，只更新既有字段并避免覆盖外部登录变更。"""
    source = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "auth.json"
    target = home / ".codex/auth.json"
    if not original.get("tokens") or not source.is_file() or not target.is_file():
        return
    try:
        current, updated = json.loads(source.read_text()), json.loads(target.read_text())
    except (OSError, ValueError):
        return
    tokens = updated.get("tokens")
    if current != original or not isinstance(tokens, dict) or tokens == original["tokens"]:
        return
    current["tokens"] = {key: tokens.get(key, value) for key, value in original["tokens"].items()}
    if "last_refresh" in original:
        current["last_refresh"] = updated.get("last_refresh", original["last_refresh"])
    with tempfile.NamedTemporaryFile("w", dir=source.parent, prefix=".auth-rsi-", delete=False) as stream:
        temporary = stream.name
        json.dump(current, stream)
    os.replace(temporary, source)
    source.chmod(0o600)


_WRITE_ADMISSION = object()


def print_binary(store, adapter, role, workspace, run, config, route, cancel, protected, required):
    """Check write capabilities using a credential-free read-only worker before reservation."""
    from .gitops import isolated_workspace
    from .graph_engine import ExecutionGraph
    from .model_center import _cli_path
    from .process import Cancelled
    adapter.require_role(role, config)
    if cancel and cancel():
        raise Cancelled("CLI cancelled")
    if route.get("effort", "default") != "default":
        raise EngineError("default_effort_required", adapter.protocol)
    binary = adapter.binary
    if platform.system() == "Darwin" and config["sandbox"]["backend"] != "docker":
        projects = {Path(row["path"]).resolve() for row in store.query("SELECT path FROM projects") if row["path"]}
        binary = _cli_path(binary, projects | {Path(workspace).resolve()})
        if not binary:
            raise EngineError("provider_runtime_missing", adapter.protocol)
    if role in WRITE_ROLES:
        ExecutionGraph(store, run).ensure_writable()
        if not isolated_workspace(store, run, workspace):
            raise EngineError("write_not_enabled", "Isolated engine snapshot required")
        with cli_home(workspace) as home:
            # Load no project extensions even for the credential-free capability probe.
            flags = [flag for flag in required if flag.startswith("--no-")] if adapter.protocol == "pi" else []
            probe = run_cli([binary, "--help", *flags], workspace, home, config, cancel=cancel, protected=protected,
                            read_only=True, state=store.root, timeout=10, protocol=adapter.protocol)
        import re
        flags = set(re.findall(r"--[a-zA-Z-]+", probe.get("stdout", "")))
        if probe.get("exit_code") != 0 or probe.get("error") or not set(required) <= flags:
            raise EngineError("write_not_enabled", "CLI tool restrictions unavailable")
    return binary


def run_print(store, run, role, argv, workspace, home, config, **kwargs):
    from .gitops import isolated_workspace
    from .graph_engine import ExecutionGraph
    write = role in WRITE_ROLES
    if write:
        try:
            ExecutionGraph(store, run).ensure_writable()
            if not isolated_workspace(store, run, workspace):
                raise EngineError("write_not_enabled", "Snapshot expired")
        except Exception as exc:
            exc.request_outcome = "not_sent"
            raise
    return run_cli(argv, workspace, home, config, read_only=not write,
                   admission=_WRITE_ADMISSION if write else None, state=store.root, **kwargs)


def run_cli(argv, workspace, home, config, cancel=None, protected=(), read_only=False, environment=None, state=None, timeout=0,
            *, protocol=None, input_data=None, admission=None):
    try:
        command, env, stdin, name = _prepare_cli(argv, workspace, home, config, protected, read_only,
                                                environment, state, protocol, input_data, admission)
    except Exception as exc:
        exc.request_outcome = "not_sent"
        raise
    try:
        return run_process(command, workspace, timeout=timeout, cancel=cancel,
                           output_mb=config["limits"]["max_output_mb"], env=env, **stdin)
    finally:
        if name:
            try:
                run_process(["docker", "rm", "--force", name], timeout=15)
            except OSError as exc:
                # A failed cleanup process says nothing about the completed launch.
                exc.request_outcome = "unknown"
                raise


def _prepare_cli(argv, workspace, home, config, protected, read_only, environment, state, protocol, input_data, admission):
    adapter = engine_for(protocol) if protocol else None
    if adapter and (not adapter.binary or adapter.restriction == "read_only" and not read_only):
        raise ValueError("Invalid CLI worker permissions")
    if adapter and adapter.restriction == "tool_allowlist" and not read_only and (
            admission is not _WRITE_ADMISSION or "implementation" not in adapter.roles(config)):
        raise ValueError("Invalid CLI worker permissions")
    stdin = {"input_data": input_data} if input_data is not None else {}
    home = Path(home).resolve()
    output = home if adapter and adapter.restriction in ("read_only", "tool_allowlist") else home.parent
    temporary = home / ".tmp"
    temporary.mkdir(mode=0o700, exist_ok=True)
    try:
        descriptor = os.open(temporary, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise ValueError("CLI temporary directory must be a private directory without links") from None
    try:
        os.fchmod(descriptor, 0o700)
    finally:
        os.close(descriptor)
    env = {**clean_environment(), **(environment or {}), "HOME": str(home),
           "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".local/share"),
           "XDG_CACHE_HOME": str(home / ".cache"), "XDG_STATE_HOME": str(home / ".local/state"),
           "CODEX_HOME": str(home / ".codex"), "TMPDIR": str(temporary), "NO_COLOR": "1"}
    if platform.system() == "Darwin" and config["sandbox"]["backend"] != "docker":
        options = {}
        if protocol == "pi" and Path(argv[0]).suffix in (".js", ".mjs", ".cjs"):
            from .model_center import _cli_path
            excluded = {Path(path).resolve() for path in (*protected, workspace, state or home.parent)}
            node = _cli_path("node", excluded)
            if not node:
                raise EngineError("provider_runtime_missing", "Node.js for pi")
            options["interpreter"] = node
        command = Sandbox(state or home.parent, config).worker(
            argv, workspace, protected=protected, read_only=read_only,
            output_dir=output, **options)
        # CLI 数据库和缓存位于独立 HOME，源文件仍遵守只读角色限制。
        return command, env, stdin, None
    image = config["sandbox"]["worker_image"]
    if run_process(["docker", "image", "inspect", image], timeout=10)["exit_code"]:
        raise RuntimeError("CLI worker image is not cached. Build deploy/Dockerfile.worker first: " + image)
    import uuid
    name = "adaptive-rsi-worker-" + uuid.uuid4().hex[:16]
    root = str(Path(workspace).resolve())
    limits = config["sandbox"]
    command = ["docker", "run", "--rm", "--name", name, "--read-only", "--cap-drop=ALL",
               "--security-opt=no-new-privileges", "--user", str(os.getuid()) + ":" + str(os.getgid()),
               "--pids-limit=" + str(limits["pids"]), "--memory=" + str(limits["memory_mb"]) + "m",
               "--cpus=" + str(limits["cpus"]),
               "--add-host", "host.docker.internal:host-gateway",
               "--tmpfs", "/tmp:rw,nosuid,size=256m", "--mount", docker_mount(root, root, read_only),
               "-w", root]
    if stdin:
        command.insert(2, "-i")
    # 只读角色仅允许将 CLI 输出写入内部目录，不可写项目代码。
    if read_only:
        internal = str(Path(output).resolve()) if adapter else str(Path(workspace).resolve() / ".rsi-agent")
        command += ["--mount", docker_mount(internal, internal)]
    metadata = Path(workspace) / ".git"
    if metadata.exists():
        command += ["--mount", docker_mount(metadata, metadata, read_only=True)]
    for key in env:
        if key != "PATH":
            command += ["--env", key]
    # 容器使用镜像内 CLI，不继承宿主二进制绝对路径。
    command += [image, Path(argv[0]).name, *argv[1:]]
    return command, env, stdin, name


def worker_available(config, binary=None):
    if platform.system() == "Darwin" and config["sandbox"]["backend"] != "docker":
        return bool(shutil.which("sandbox-exec") and (not binary or shutil.which(binary)))
    if not shutil.which("docker"):
        return False
    result = run_process(["docker", "image", "inspect", config["sandbox"]["worker_image"]], timeout=10)
    return result["exit_code"] == 0 and not result["error"]
