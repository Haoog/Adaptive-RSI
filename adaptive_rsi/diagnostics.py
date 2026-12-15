"""Advisory edit diagnostics and deterministic regression evidence. Never runs project code."""
import ast
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import re

from . import code_graph
from .adapters import test_path
from .gitops import git
from .process import ProcessError


def l0_check_file(path, text):
    path = str(path)
    result = {"level": "L0", "ok": True, "path": path, "errors": []}
    try:
        suffix = Path(path).suffix.lower()
        if suffix in (".py", ".pyi"):
            compile(ast.parse(text, filename=path), path, "exec", dont_inherit=True)
        elif suffix == ".json":
            json.loads(text)
        else:
            result["skipped"] = True
    except (SyntaxError, ValueError, RecursionError, OverflowError) as error:
        result.update(ok=False, errors=[{
            "kind": type(error).__name__, "line": getattr(error, "lineno", None) or 1,
            "offset": getattr(error, "offset", None) or getattr(error, "colno", None) or 1,
            "message": getattr(error, "msg", str(error))[:300]}])
    return result


def _binds(signature, arguments):
    count, names = arguments
    try:
        signature.bind(*([None] * count), **dict.fromkeys(names))
        return True
    except TypeError:
        return False


def l1_check_batch(workspace, changed_files, before_sources=None):
    changed = {str(p) for p in changed_files if str(p).endswith((".py", ".pyi"))}
    result = {"level": "L1", "ok": True, "issues": []}
    if not changed:
        return result
    root = Path(workspace).resolve()
    sources = code_graph.source_batch(root, changed, {".py", ".pyi"})
    current = code_graph.build_graph(root, sources=sources)
    before = {path: code_graph.analyze_file(path, text) for path, text in (before_sources or {}).items()
              if path in changed and isinstance(text, str)}

    def issue(kind, path, line, name, message, callers=()):
        result["ok"] = False
        result["issues"].append({"kind": kind, "path": path, "line": line, "symbol": name,
                                 "message": message, "callers": sorted(set(callers))})

    for path, item in current.unresolved:
        if path in changed:
            name = item.module + (" import " + item.name if item.name else "")
            issue("broken_import", path, item.line, name, "Local import cannot be resolved")
    # Resolve today's callers against previous exports. A batch that
    # migrates both the definition and its users has no stale reference.
    removed = {p: old for p, old in before.items() if p not in current.facts or
               old.definitions.keys() - current.facts[p].definitions.keys()}
    references = defaultdict(set)
    if removed:
        previous = code_graph.build_graph(root, sources={**dict.fromkeys(removed, ""), **sources},
                                          prior_exports=removed)
        for edge in previous.edges:
            target = previous.nodes[edge.target_id]
            caller = previous.nodes[edge.source_id].path
            if (target.path in removed and target.path != caller and edge.target_id not in current.nodes and
                    target.kind != "module" and edge.relation in ("IMPORTS", "CALLS", "READS", "WRITES")):
                references[target.symbol_id].add(caller)
    for key, callers in references.items():
        node = previous.nodes[key]
        issue("removed_referenced_symbol", node.path, node.start_line, node.qualified_name,
              "Removed symbol is still referenced", callers)

    mismatches = defaultdict(set)
    for src, dst, ref in current.calls:
        node = current.nodes[dst]
        path, name = node.path, node.qualified_name
        if path not in before:
            continue
        if node.kind == "class":
            name += ".__init__"
            dst += ".__init__"
        old = before[path].signatures.get(name)
        new = current.facts[path].signatures.get(name)
        if old is None or new is None or old == new:
            continue
        count, keywords = ref.arguments
        if "." in name and next(iter(old.parameters), "") in ("self", "cls"):
            count += 1
        if _binds(old, (count, keywords)) and not _binds(new, (count, keywords)):
            mismatches[dst].add(current.nodes[src].path + ":" + str(ref.line))
    for key, callers in mismatches.items():
        node = current.nodes[key]
        issue("signature_mismatch", node.path, node.start_line, node.qualified_name,
              "Existing call no longer binds to the edited signature", callers)
    return result


def diagnose_workspace_diff(workspace, base_sha=None, changed_files=None):
    root = Path(workspace).resolve()
    base = "HEAD" if base_sha is None else base_sha
    repository = (root / ".git").exists()
    if not re.fullmatch(r"HEAD|[0-9a-fA-F]{4,64}", base):
        raise ValueError("Expected a base commit ID")
    if changed_files is None and not repository:
        changed_files = code_graph.workspace_paths(root)
    if changed_files is None:
        try:
            names = git(root, "--no-replace-objects", "diff", "--no-renames", "--no-ext-diff",
                        "--no-textconv", "--name-only", "-z", base, "--", local_only=True)
            extra = git(root, "ls-files", "--others", "--exclude-standard", "-z", local_only=True)
            changed_files = (names + "\0" + extra).split("\0")
        except ProcessError:
            changed_files = code_graph.workspace_paths(root)
    paths = sorted({str(p) for p in changed_files if code_graph.safe_path(str(p))})
    before, l0 = {}, []
    for path in paths:
        file = root / path
        if file.exists():
            source = code_graph.read_source(root, path, allow_nul=True)
            if source is None or file.stat().st_size > code_graph.FILE_BYTES:
                l0.append({"level": "L0", "path": path, "ok": True, "skipped": True, "errors": []})
            else:
                l0.append(l0_check_file(path, source))
        if repository and path.endswith((".py", ".pyi")):
            try:
                previous = git(root, "--no-replace-objects", "show", "--no-textconv", "--no-ext-diff",
                               base + ":" + path, local_only=True)
                if len(previous) <= code_graph.FILE_BYTES:
                    before[path] = previous
            except ProcessError:
                continue  # New file or a workspace without Git metadata.
    l1 = l1_check_batch(root, paths, before)
    return {"ok": all(row["ok"] for row in l0) and l1["ok"], "l0": l0, "l1": l1,
            "changed_files": paths}


def _impact(graph, changed_files):
    scores = {p: 1. for p in changed_files}
    if graph is None:
        return scores
    reverse = defaultdict(dict)
    for edge in graph.edges:
        if edge.relation not in {"TESTS", "IMPORTS", "CALLS", "READS", "WRITES"}:
            continue
        src, dst = graph.nodes[edge.source_id].path, graph.nodes[edge.target_id].path
        if src != dst:
            weight = .95 if edge.relation == "TESTS" else .75
            reverse[dst][src] = max(reverse[dst].get(src, 0), weight * edge.confidence)
    for _ in range(2):
        for path, score in list(scores.items()):
            for upstream, weight in reverse[path].items():
                scores[upstream] = max(scores.get(upstream, 0), score * weight)
    return scores


def _check_paths(check, scores):
    argv = check.get("argv", ())
    command = " ".join([check.get("name", ""), *argv]).replace("\\", "/")
    explicit_tests = any(test_path(arg.split("::")[0]) and Path(arg.split("::")[0]).suffix
                         for arg in argv)
    cwd = check.get("cwd") or "."
    selected = {}
    for path, score in scores.items():
        relative = path.removeprefix(cwd + "/")
        dotted = relative.removesuffix(".py").replace("/", ".")
        if relative in command or dotted in command or Path(path).stem == check.get("name"):
            selected[path] = score
        elif not explicit_tests and test_path(path) and (cwd == "." or path.startswith(cwd + "/")):
            if any(arg in {"discover", "--test", "pytest", "test", str(Path(relative).parent)}
                   for arg in argv):
                selected[path] = score * .6
    return selected


def select_impacted_tests(workspace, changed_files, checks=(), *, graph=None):
    paths = tuple(map(str, changed_files))
    graph = graph or code_graph.build_graph(workspace, priority=paths)
    scores = _impact(graph, paths)
    tests = sorted((path for path in scores if test_path(path)), key=lambda p: (-scores[p], p))
    reasons = {p: {"score": scores[p], "reason": "changed" if p in paths else "reverse_dependency"}
               for p in tests}
    impacted = []
    for check in checks:
        matches = _check_paths(check, scores)
        if matches:
            impacted.append({"check": check, "score": max(matches.values()), "paths": sorted(matches)})
    return {"level": "L2", "tests": tests, "reasons": reasons,
            "checks": sorted(impacted, key=lambda row: -row["score"])}


def prioritize_checks(checks, *, changed_files=(), history_stats=None, graph=None, eps=.5):
    """Return all checks in execution order and aligned scoring evidence."""
    scores = _impact(graph, changed_files)
    ranked = []
    for check in checks:
        name = check.get("name", "")
        stats = (history_stats or {}).get(name, {})
        prior = (stats.get("fails", 0) + .5) / (stats.get("runs", 0) + 2.)
        impact = max(_check_paths(check, scores).values(), default=0.)
        probability = prior + (1 - prior) * .6 * impact
        duration = stats.get("avg_seconds", stats.get("mean_seconds", stats.get("avg_time")))
        if duration is None:
            duration = min(float(check.get("timeout") or 30.), 30.)
        detail = {"name": name, "priority": probability / max(1e-9, duration + eps),
                  "probability": probability, "seconds": duration, "impact": impact}
        ranked.append((check, detail))
    ranked.sort(key=lambda pair: -pair[1]["priority"])
    return [check for check, _ in ranked], [detail for _, detail in ranked]


@dataclass(frozen=True)
class Failure:
    check_id: str
    test_id: str
    exception_type: str
    frames: tuple[dict, ...]
    changed_frames: tuple[dict, ...]
    baseline_status: str
    candidate_status: str
    failure_kind: str
    fingerprint: str
    evidence_ref: str
    summary: str

    def to_dict(self):
        return asdict(self)


_BLOCK = re.compile(
    r"^(?:(?:FAIL|ERROR):\s*(.+)|FAILED\s+(\S+)|not ok\s+\d+\s*[-–]?\s*(.*)|"
    r"\s*thread ['\"]([^'\"]+)['\"] panicked|_{3,}\s+(.+?)\s+_{3,}\s*$|[✖×]\s+(.+))", re.M)
_EXCEPTION = re.compile(r"\b([A-Za-z_]\w*(?:Error|Exception|Failure)|Error|Exception|SystemExit)\b")
_VOLATILE = re.compile(r"0x[\da-fA-F]+|\d{4}-\d\d-\d\d[T ][\d:.+Z-]+|\b\d{10,13}\b|"
                       r"(?:/private)?/tmp/[^/\s]+/|\b\d+(?:\.\d+)?\s*(?:ms|seconds?)\b")


def _failure_kind(text, exception, timeout):
    if timeout:
        return "timeout"
    if exception in {"SyntaxError", "IndentationError", "TabError", "JSONDecodeError"}:
        return "syntax"
    if exception in {"ImportError", "ModuleNotFoundError"} or "Cannot find module" in text:
        return "import"
    if exception == "TypeError":
        return "type_error"
    if re.search(r"AssertionError|\bassert(?:ion)?\b|ERR_ASSERTION", text, re.I):
        return "assertion"
    if re.search(r"command not found|no such file|permission denied|sandbox_apply|executable file not found", text, re.I):
        return "environment"
    return "runtime" if exception or "panicked" in text else "unknown"


def _frame_path(raw, changed):
    path = raw.replace("\\", "/").removeprefix("file://").removeprefix("./")
    known = code_graph.normalize_frame_path(path, changed)
    if known:
        return known
    if path.startswith("/") or re.match(r"^\w:/", path):
        parts = path.split("/")
        for index, part in enumerate(parts):
            if part in {"src", "tests", "lib", "test", "app", "pkg"}:
                return "/".join(parts[index:])
        return parts[-1]
    return path


def extract_failures(check_row, *, changed_files=(), baseline_status="unknown", protected=(),
                     evidence_ref="") -> list[Failure]:
    from .experience import feedback_redactor
    if check_row.get("passed") or (check_row.get("passed") is None and check_row.get("exit_code") == 0
                                   and not check_row.get("error")):
        return []
    clean = feedback_redactor(protected)
    changed = {p for p in changed_files if isinstance(p, str)}
    check_id = clean(check_row.get("check_id") or check_row.get("name") or check_row.get("id"), 200)
    streams = "\n".join(str(check_row.get(field) or "")[-64000:] for field in ("stdout", "stderr", "error"))
    streams = re.sub(r"\x1b\[[\d;]*m", "", streams)
    timeout = (check_row.get("error_kind") == "timeout" or bool(check_row.get("timed_out"))
               or "timed out" in str(check_row.get("error", "")).lower())
    status = "timeout" if timeout else "error" if check_row.get("error") else "failed"
    blocks = list(_BLOCK.finditer(streams))
    if any(m[5] for m in blocks):
        # Pytest repeats the IDs in a final short summary without stack frames.
        blocks = [m for m in blocks if not m[2]]
    failures = []
    for index, block in enumerate(blocks[:32] or [None]):
        start = block.start() if block else 0
        end = blocks[index + 1].start() if index + 1 < len(blocks) else len(streams)
        text = streams[start:end]
        test_id = next((v for v in block.groups() if v), "") if block else check_row.get("test_id", "")
        if block and block[2] and index == 0:
            text = streams[:end]
        test_id = clean(test_id, 300)
        exceptions = _EXCEPTION.findall(text)
        exception = exceptions[-1].split(".")[-1] if exceptions else ("panic" if "panicked" in text else "")
        kind = _failure_kind(text, exception, timeout)
        exception = clean(exception, 120)
        frames = []
        for item in code_graph.extract_traceback_seeds(text, None)[-32:]:
            path = clean(item["path"], 1000)
            symbol = "<sealed>" if path == "<sealed>" else clean(item["symbol"], 180)
            frame = {"path": clean(_frame_path(path, changed), 500), "line": item["line"], "symbol": symbol}
            if frame not in frames:
                frames.append(frame)
        stable = [check_id, _frame_path(test_id, changed), exception, kind,
                  [(f["path"], f["symbol"]) for f in frames]]
        identity = _VOLATILE.sub("", json.dumps(stable, ensure_ascii=False, separators=(",", ":")))
        fingerprint = hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest()
        detail = next((line for line in reversed(text.splitlines()) if exception and exception in line),
                      text.strip().splitlines()[-1] if text.strip() else kind)
        failures.append(Failure(check_id, test_id, exception, tuple(frames),
                                tuple(f for f in frames if f["path"] in changed),
                                baseline_status, status, kind, fingerprint, clean(evidence_ref, 300),
                                clean(detail.strip(), 300)))
    return failures


def ochiai_rank(failing_tests, passing_tests, test_symbol_coverage):
    failing, passing = set(failing_tests), set(passing_tests)
    def counts(tests):
        return Counter(s for t in tests for s in set(test_symbol_coverage.get(t, ())))
    failed, passed = counts(failing), counts(passing)
    scores = {}
    for symbol in failed.keys() | passed.keys():
        denom = math.sqrt(len(failing) * (failed[symbol] + passed[symbol]))
        scores[symbol] = failed[symbol] / denom if denom else 0.
    return sorted(scores.items(), key=lambda row: (-row[1], row[0]))


def localize_suspicious_symbols(failures, *, graph=None, test_symbol_coverage=None,
                                 failing_tests=(), passing_tests=()):
    failures = [f.to_dict() if isinstance(f, Failure) else f for f in failures]
    failing = set(failing_tests) or {f.get("test_id") for f in failures}
    if test_symbol_coverage and any(test_symbol_coverage.get(t) for t in failing):
        ranked = ochiai_rank(failing, passing_tests, test_symbol_coverage)
        return {"method": "ochiai", "ranking": ranked}
    seeds = Counter()
    for failure in failures:
        for frame in failure.get("frames", ()):
            path, symbol = frame["path"], frame["symbol"]
            key = path + "::" + symbol if symbol else path
            if graph and key not in graph.nodes:
                line = frame.get("line", 0)
                key = next((k for k in reversed(graph.by_path.get(path, []))
                            if graph.nodes[k].start_line <= line <= graph.nodes[k].end_line), path)
            seeds[key] += 3 if frame in failure.get("changed_frames", ()) else 1
    if graph:
        seeds.update(code_graph.propagate_local(graph, seeds))
    return {"method": "traceback_graph_fallback", "ranking": seeds.most_common()}


def split_unified_diff_hunks(diff_text):
    """Keep each hunk's file headers so callers can replay it in an isolated copy."""
    hunks, header, body = [], [], []
    lines = diff_text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        file_start = (line.startswith("diff --git ") or
                      (line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ ")))
        if body and (file_start or line.startswith("@@ ")):
            hunks.append("".join(header + body))
            body = []
        if file_start and (line.startswith("diff --git ") or any(h.startswith("--- ") for h in header)):
            header = []
        if line.startswith("@@ ") or body:
            body.append(line)
        else:
            header.append(line)
    if body:
        hunks.append("".join(header + body))
    return hunks


def delta_debug_hunks(hunks, test_subset_fn, *, max_steps=16):
    """Budgeted ddmin. The caller owns isolation and the failure predicate."""
    current = list(hunks)
    steps = 0
    granularity = 2
    while len(current) >= 2 and steps < max_steps:
        reduced = False
        bounds = [i * len(current) // granularity for i in range(granularity + 1)]
        for complement in (False, True):
            if complement and granularity == 2:
                break  # The two complements were just tested.
            for lo, hi in zip(bounds, bounds[1:]):
                subset = current[:lo] + current[hi:] if complement else current[lo:hi]
                if steps >= max_steps:
                    return current
                steps += 1
                if test_subset_fn(subset):
                    current = subset
                    granularity = max(2, granularity - 1) if complement else 2
                    reduced = True
                    break
            if reduced:
                break
        if not reduced:
            if granularity >= len(current):
                break
            granularity = min(len(current), granularity * 2)
    return current
