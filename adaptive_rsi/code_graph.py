"""Host-side static analysis. Cached facts are path independent, links are per checkout."""
import ast
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
import hashlib
import inspect
import itertools
import math
import os
from pathlib import Path
import posixpath
import re
import threading

from .adapters import IGNORED, test_path
from .gitops import git
from .process import ProcessError


ANALYZER_VERSION = 1
SOURCE_SUFFIXES = {".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
                   ".svelte", ".vue", ".go", ".rs", ".java", ".kt", ".swift", ".cs",
                   ".rb", ".php", ".dart", ".cpp", ".cc", ".h", ".hpp"}
FILE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class SymbolNode:
    symbol_id: str
    path: str
    qualified_name: str
    kind: str
    start_line: int
    end_line: int
    signature: str


@dataclass(frozen=True)
class SymbolEdge:
    source_id: str
    target_id: str
    relation: str
    confidence: float
    evidence_line: int


@dataclass(frozen=True)
class _Import:
    owner: str
    module: str
    name: str
    binding: str
    line: int


@dataclass(frozen=True)
class _Reference:
    owner: str
    name: str
    relation: str
    line: int
    arguments: tuple = ()


@dataclass
class _Facts:
    definitions: dict
    references: list
    imports: list
    signatures: dict
    dynamic_exports: bool = False


@dataclass
class CodeGraph:
    nodes: dict
    edges: list
    by_path: dict
    neighbors: dict
    facts: dict
    unresolved: list
    calls: list


def safe_path(path):
    parts = Path(path).parts
    return bool(parts and not Path(path).is_absolute() and ".." not in parts and
                not any(p.lower() == ".git" or p.startswith(".rsi-") for p in parts))


def workspace_paths(workspace):
    root = Path(workspace).resolve()
    if (root / ".git").exists():
        paths = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z",
                    local_only=True).split("\0")
    else:
        paths = []
        for parent, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [p for p in dirs if p not in IGNORED and not p.startswith(".rsi-")]
            paths.extend((Path(parent) / p).relative_to(root).as_posix() for p in files)
    return sorted({path for path in paths if safe_path(path)})


def read_source(root, path, limit=FILE_BYTES, *, allow_nul=False):
    """Read only a regular in-tree file, on complete lines when indexing a prefix."""
    file = root / path
    try:
        if not safe_path(path) or file.resolve() != file or not file.is_file():
            return None
        with file.open("rb") as stream:
            data = stream.read(limit + 1)
        if not allow_nul and b"\0" in data:
            return None
        if len(data) > limit:
            data = data[:data.rfind(b"\n", 0, limit) + 1]
        return data.decode("utf-8", "replace").replace("\r\n", "\n")
    except (RuntimeError, OSError, ValueError):
        return None


def source_batch(root, priority, suffixes=SOURCE_SUFFIXES):
    """Bound auxiliary graph builds, including workspaces with installed dependencies."""
    first = set(priority)
    paths = [p for p in workspace_paths(root) if Path(p).suffix.lower() in suffixes]
    paths.sort(key=lambda p: p not in first)
    paths = paths[:8000]
    remaining = 24 * FILE_BYTES
    sources = {}
    for index, path in enumerate(paths):
        size = min(FILE_BYTES, remaining if path in first else remaining // (len(paths) - index))
        source = read_source(root, path, size)
        if source is not None:
            sources[path] = source
            remaining -= min(size, len(source.encode()))
    return sources


def _dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted(node.value)
        return prefix + "." + node.attr if prefix else ""
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    return ""


def _signature(args):
    """Use Signature.bind without loading or evaluating project defaults."""
    parameter = inspect.Parameter
    params = []
    positional = args.posonlyargs + args.args
    for index, arg in enumerate(positional):
        kind = parameter.POSITIONAL_ONLY if index < len(args.posonlyargs) else parameter.POSITIONAL_OR_KEYWORD
        default = parameter.empty if index < len(positional) - len(args.defaults) else None
        params.append(parameter(arg.arg, kind, default=default))
    if args.vararg:
        params.append(parameter(args.vararg.arg, parameter.VAR_POSITIONAL))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        params.append(parameter(arg.arg, parameter.KEYWORD_ONLY,
                                default=None if default is not None else parameter.empty))
    if args.kwarg:
        params.append(parameter(args.kwarg.arg, parameter.VAR_KEYWORD))
    return inspect.Signature(params)


class _PythonVisitor(ast.NodeVisitor):
    def __init__(self, source):
        self.facts = _Facts({}, [], [], {})
        self.lines = source.split("\n")
        self.scope = ""
        self.cls = ""
        self.instances = {}

    def define(self, name, kind, node):
        self.facts.definitions[name] = (kind, node.lineno, node.end_lineno or node.lineno,
                                        self.lines[node.lineno - 1][:160])

    def visit_FunctionDef(self, node):
        name = (self.scope + "." if self.scope else "") + node.name
        kind = "method" if self.cls and self.cls == self.scope else "function"
        self.define(name, "test" if node.name.startswith("test") else kind, node)
        self.facts.signatures[name] = _signature(node.args)
        if node.name == "__getattr__":
            self.facts.dynamic_exports = True
        old, instances = self.scope, self.instances
        self.scope, self.instances = name, dict(instances)
        self.generic_visit(node)
        self.scope, self.instances = old, instances

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        old, cls = self.scope, self.cls
        self.scope = self.cls = (old + "." if old else "") + node.name
        self.define(self.scope, "class", node)
        self.generic_visit(node)
        self.scope, self.cls = old, cls

    def visit_Import(self, node):
        for alias in node.names:
            self.facts.imports.append(_Import(self.scope, alias.name, "",
                                              alias.asname or alias.name, node.lineno))

    def visit_ImportFrom(self, node):
        for alias in node.names:
            if alias.name == "*":
                self.facts.dynamic_exports = True
            self.facts.imports.append(_Import(self.scope, "." * node.level + (node.module or ""),
                                              alias.name, alias.asname or alias.name, node.lineno))

    def visit_Assign(self, node):
        if isinstance(node.value, ast.Call):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.instances[target.id] = _dotted(node.value.func)
        self.generic_visit(node)

    def reference(self, node, relation, arguments=()):
        name = _dotted(node)
        if not name:
            return
        first, _, tail = name.partition(".")
        if tail and first in ("self", "cls") and self.cls:
            name = self.cls + "." + tail
        elif tail and first in self.instances:
            name = self.instances[first] + "." + tail
        if relation == "WRITES" and (self.scope == self.cls or first in ("self", "cls")):
            if first not in ("self", "cls") and self.cls:
                name = self.cls + "." + name
            if name not in self.facts.definitions and (not tail or first in ("self", "cls")):
                self.define(name, "variable", node)
        self.facts.references.append(_Reference(self.scope, name, relation, node.lineno, arguments))

    def visit_Call(self, node):
        arguments = ()
        if not any(isinstance(a, ast.Starred) for a in node.args) and all(k.arg for k in node.keywords):
            arguments = (len(node.args), tuple(k.arg for k in node.keywords))
        self.reference(node.func, "CALLS", arguments)
        self.generic_visit(node)

    def visit_Name(self, node):
        self.reference(node, "READS" if isinstance(node.ctx, ast.Load) else "WRITES")

    def visit_Attribute(self, node):
        self.visit_Name(node)
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        self.reference(node.target, "READS")
        self.generic_visit(node)


_DECLARATION = re.compile(
    r"^\s*(?:(?:export|default|async|pub(?:\(crate\))?|public|private|static)\s+)*"
    r"(?:def|class|function|interface|type|fn|struct|trait|enum|const|let|var|mod|func(?:\s*\([^)]*\))?)"
    r"\s+([^\W\d]\w*)")
_IMPORT = re.compile(r"""(?:\bfrom\s+|\bimport\s*(?:\(\s*)?|\brequire\s*\(\s*)['"]([^'"]+)['"]|"""
                     r"^\s*(?:pub\s+)?(?:use|mod)\s+([\w:]+)")


def _analyze(source, python):
    if python:
        try:
            visitor = _PythonVisitor(source)
            visitor.visit(ast.parse(source))
            return visitor.facts
        except (SyntaxError, RecursionError, ValueError, OverflowError):
            # Incomplete edits can still provide declaration anchors.
            pass
    facts = _Facts({}, [], [], {}, dynamic_exports=True)
    import_block = False
    for number, line in enumerate(source.splitlines(), 1):
        if import_block:
            if line.strip() == ")":
                import_block = False
            else:
                package = re.match(r'^\s*(?:[\w.]+\s+)?"([^"]+)"', line)
                if package:
                    facts.imports.append(_Import("", package[1], "", "", number))
        elif re.fullmatch(r"\s*import\s*\(\s*", line):
            import_block = True
        match = _DECLARATION.match(line)
        if match:
            facts.definitions[match[1]] = ("declaration", number, number, line[:160])
        for match in _IMPORT.finditer(line):
            facts.imports.append(_Import("", match[1] or match[2], "", "", number))
    return facts


# Bound both the number of blobs and the volume of cached local references.
_cache = OrderedDict()
_cache_size = 0
_cache_lock = threading.Lock()


def analyze_file(path, source):
    global _cache_size
    python = Path(path).suffix.lower() in (".py", ".pyi")
    key = (hashlib.sha256(source.encode()).digest(), ANALYZER_VERSION, python)
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key][0]
    facts = _analyze(source, python)
    size = len(facts.definitions) + len(facts.references) + len(facts.imports)
    with _cache_lock:
        if key not in _cache:
            _cache[key] = facts, size
            _cache_size += size
            while len(_cache) > 4096 or _cache_size > 500000:
                _cache_size -= _cache.popitem(last=False)[1][1]
    return facts


def _module(path):
    return posixpath.splitext(path)[0].removesuffix("/__init__").replace("/", ".")


def _absolute(path, module):
    level = len(module) - len(module.lstrip("."))
    if not level:
        return module
    parent = path.split("/")[:-level]
    return ".".join(parent + ([module[level:]] if module[level:] else []))


def _symbol(path, name):
    return path + "::" + name if name else path


def _other_import(path, name, modules):
    if path.endswith(".go"):
        parts = name.split("/")
        for index in range(len(parts)):
            target = modules.get("go:" + "/".join(parts[index:]))
            if target:
                return target
    if name.startswith("."):
        name = posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
    parts = name.removeprefix("crate::").replace("::", "/").split("/")
    module = ".".join(parts)
    for key in (module, posixpath.splitext(module)[0], module + ".index", "src." + module,
                _module(path).rpartition(".")[0] + "." + module, module.rpartition(".")[0]):
        if key in modules:
            return modules[key]
    return None


def build_graph(workspace, *, sources=None, priority=(), frames=(), prior_exports=None):
    """Module IDs are paths. Symbol IDs are path::qualified.name."""
    if sources is None:
        sources = source_batch(Path(workspace).resolve(), priority)
    facts, nodes, modules = {}, {}, {}
    by_path = defaultdict(list)
    stems = defaultdict(list)
    implementations = defaultdict(list)
    edges = {}
    calls, unresolved = [], []

    def link(src, dst, relation, line, confidence=1.0):
        if src != dst and dst in nodes:
            edge = SymbolEdge(src, dst, relation, confidence, line)
            edges.setdefault((src, dst, relation), edge)
            if relation in ("IMPORTS", "CALLS", "READS") and nodes[src].path != nodes[dst].path:
                if nodes[src].kind == "test" or test_path(nodes[src].path):
                    link(src, dst, "TESTS", line, confidence)

    for path, source in sources.items():
        if source is None:
            continue
        name = _module(path)
        modules.setdefault(name, path)
        if path.endswith(".go") and not test_path(path):
            modules.setdefault("go:" + posixpath.dirname(path), path)
        if name.startswith("src."):
            modules.setdefault(name[4:], path)
        stems[Path(path).stem].append(path)
        nodes[path] = SymbolNode(path, path, name, "module", 1, source.count("\n") + 1, "")
        by_path[path] = []
        if Path(path).suffix.lower() not in SOURCE_SUFFIXES:
            continue
        facts[path] = analyze_file(path, source)
        definitions = facts[path].definitions
        if prior_exports and path in prior_exports:
            definitions = {**prior_exports[path].definitions, **definitions}
        for qual, (kind, line, end, signature) in definitions.items():
            key = _symbol(path, qual)
            nodes[key] = SymbolNode(key, path, qual, kind, line, end, signature)
            by_path[path].append(key)
            if kind in ("class", "function", "method", "declaration"):
                implementations[qual.split(".")[-1]].append(key)
            parent = _symbol(path, qual.rpartition(".")[0])
            link(parent if parent in nodes else path, key, "DEFINES", line,
                 .65 if kind == "declaration" else 1.)

    packages = {mod.split(".")[0] for mod in modules}
    for path, local in facts.items():
        aliases = {}
        for item in local.imports:
            src = _symbol(path, item.owner)
            if not item.binding:
                target = _other_import(path, item.module, modules)
                if target:
                    link(src, target, "IMPORTS", item.line, .65)
                continue
            mod = _absolute(path, item.module)
            module = modules.get(mod)
            target = modules.get((mod + "." if mod else "") + item.name) if item.name else module
            if module:
                link(src, module, "IMPORTS", item.line)
                if item.name and item.name != "*":
                    exported = _symbol(module, item.name)
                    if exported in nodes:
                        target = exported
                    elif module in facts and (facts[module].dynamic_exports or
                            any(i.binding == item.name for i in facts[module].imports)):
                        target = target or module
                else:
                    target = module
            if target:
                aliases[item.binding] = target
                link(src, target, "IMPORTS", item.line)
            elif item.module.startswith(".") or mod.split(".")[0] in packages:
                if not (not item.name and any(m.startswith(mod + ".") for m in modules)):
                    unresolved.append((path, item))
        for ref in local.references:
            src = _symbol(path, ref.owner)
            name = ref.name
            target = _symbol(path, name)
            if target not in nodes:
                prefix = name
                while prefix:
                    if prefix in aliases:
                        head = aliases[prefix]
                        tail = name[len(prefix):].lstrip(".")
                        target = head + "." + tail if tail and head not in by_path else _symbol(head, tail)
                        break
                    prefix = prefix.rpartition(".")[0]
            if target in nodes:
                link(src, target, ref.relation, ref.line, .95)
                if ref.relation == "CALLS" and ref.arguments:
                    calls.append((src, target, ref))
        if test_path(path):
            stem = re.sub(r"^(?:test_|test-)|(?:_test|\.spec|\.test)$", "", Path(path).stem)
            for target in stems[stem]:
                if not test_path(target):
                    link(path, target, "TESTS", 1, .65)
            for key in by_path[path]:
                node = nodes[key]
                if node.kind == "test":
                    name = node.qualified_name.split(".")[-1].removeprefix("test_")
                    for target in stems[name]:
                        if not test_path(target):
                            link(key, target, "TESTS", node.start_line, .6)
                    if len(implementations[name]) == 1:
                        link(key, implementations[name][0], "TESTS", node.start_line, .65)

    for frame in frames:
        path, line = frame["path"], frame["line"]
        for key in by_path.get(path, ()):
            node = nodes[key]
            if node.start_line <= line <= node.end_line or node.qualified_name == frame["symbol"]:
                link(path, key, "FAILURE_FRAME", line)

    neighbors = defaultdict(dict)
    for edge in edges.values():
        forward, reverse = {"CALLS": (1, 3), "TESTS": (2, 4), "IMPORTS": (1.4, 2),
                            "DEFINES": (.6, .8), "FAILURE_FRAME": (4, 4)}.get(edge.relation, (.6, 1))
        for src, dst, weight in ((edge.source_id, edge.target_id, forward),
                                 (edge.target_id, edge.source_id, reverse)):
            neighbors[src][dst] = max(neighbors[src].get(dst, 0), weight * edge.confidence)
    return CodeGraph(nodes, list(edges.values()), dict(by_path), dict(neighbors), facts, unresolved, calls)


def propagate_local(graph, seed_scores, *, alpha=.55, hops=2, max_nodes=400):
    if max_nodes <= 0:
        return {}
    seeds = sorted(((node, score) for node, score in seed_scores.items()
                    if node in graph.nodes and score > 0), key=lambda pair: (-pair[1], pair[0]))[:max_nodes]
    total = sum(score for _, score in seeds)
    seed = {node: value / total for node, value in seeds}
    scores = seed
    seen = set(seed)
    for _ in range(hops):
        nxt = defaultdict(float, {key: (1 - alpha) * value for key, value in seed.items()})
        for node, value in scores.items():
            neighbors = graph.neighbors.get(node, {})
            if len(seen) < max_nodes:
                for key in sorted(neighbors, key=neighbors.get, reverse=True):
                    seen.add(key)
                    if len(seen) == max_nodes:
                        break
            links = [(k, w) for k, w in neighbors.items() if k in seen]
            norm = sum(w for _, w in links)
            if not norm:
                nxt[node] += alpha * value
            for key, weight in links:
                nxt[key] += alpha * value * weight / norm
        scores = nxt
    return dict(scores)


def build_co_change_edges(workspace, base_sha=None, *, tau_days=90., max_commits=300,
                          max_files_per_commit=25):
    """One undirected edge per pair. Confidence stores the accumulated weight."""
    revision = "HEAD" if base_sha is None else base_sha
    if not (Path(workspace) / ".git").exists():
        return []
    if not re.fullmatch(r"HEAD|[0-9a-fA-F]{4,64}", revision) or max_commits < 1 or tau_days <= 0:
        return []
    try:
        log = git(workspace, "--no-replace-objects", "log", "--no-renames", "--no-ext-diff",
                  "--no-textconv", "-z", "--name-only", "--format=%x00%ct",
                  "--max-count=" + str(max_commits), revision, "--", local_only=True)
    except ProcessError:
        # Missing history (including an unborn repository) never falls back to HEAD.
        return []
    weights = defaultdict(float)
    base_ts = None
    for chunk in re.split(r"\x00{2,}", log.lstrip("\0")):
        stamp, _, paths = chunk.partition("\0")
        if not stamp.isdigit():
            continue
        if base_ts is None:
            base_ts = int(stamp)
        paths = list(filter(None, paths.removeprefix("\n").split("\0")))
        if len(paths) > max_files_per_commit:
            continue
        paths = sorted(p for p in paths if safe_path(p) and not p.lower().endswith((
            ".lock", "package-lock.json", "pnpm-lock.yaml", "go.sum", ".min.js", ".min.css",
            ".map", ".pyc", ".bundle.js")) and not set(p.split("/")) & {"dist", "build", "target", "node_modules"})
        weight = math.exp(-max(0, base_ts - int(stamp)) / (86400 * tau_days)) / max(1, len(paths) - 1)
        for pair in itertools.combinations(paths, 2):
            weights[pair] += weight
    return [SymbolEdge(a, b, "CO_CHANGE", weight, 0) for (a, b), weight in weights.items()]


_PY_FRAME = re.compile(r"""File ["']([^"']+)["'], line (\d+)(?:, in ([^\s]+))?""")
_STACK_FRAME = re.compile(
    r"(?:(?:at\s+)(?:(.*?)\s+\()?)?(?:file://)?"
    r"([^\s()'\"]+?\.(?:[cm]?[jt]sx?|svelte|rs|pyi?|go)):(\d+)(?::\d+)?\b")
_PANIC = re.compile(r"thread ['\"]([^'\"]+)['\"] panicked")


def normalize_frame_path(value, known_paths):
    value = value.replace("\\", "/").removeprefix("./")
    parts = value.split("/")
    for index in range(len(parts)):
        suffix = "/".join(parts[index:])
        if suffix in known_paths:
            return suffix
    return ""


def extract_traceback_seeds(texts, known_paths):
    """None for known_paths retains unmatched frames for failure reporting."""
    known = set(known_paths) if known_paths is not None else None
    result = []
    for text in [texts] if isinstance(texts, str) else texts:
        panic = ""
        for line in text.splitlines():
            line = line.strip()[:4096]
            thread = _PANIC.search(line)
            if thread:
                panic = thread[1]
            match = _PY_FRAME.search(line)
            if match:
                path, number, symbol = match.groups()
            else:
                if ":" not in line or "." not in line:
                    continue
                match = _STACK_FRAME.search(line)
                if not match:
                    continue
                symbol, path, number = match.groups()
                symbol = symbol or panic
            if known is not None:
                path = normalize_frame_path(path, known)
            if path and len(number) < 10:
                result.append({"path": path, "line": int(number), "symbol": symbol or "",
                               "relation": "FAILURE_FRAME"})
    return result
