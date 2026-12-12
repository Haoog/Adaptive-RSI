"""Bounded, project-local context selected from tracked paths and evidence."""
import copy
import hashlib
import json
import math
import os
import re
import time
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

from . import code_graph
from .adapters import test_path
from .gitops import git
from .process import ProcessError


_INDEX_BYTES = 12 * 1024 * 1024
_FILE_BYTES = 1024 * 1024


@lru_cache(maxsize=512)
def terms(text):
    """Return searchable ASCII words and overlapping CJK fragments.

    Chinese does not use spaces, so treating an entire phrase as one term made
    goals such as ``修复登录失败`` miss code containing only ``登录``. Bigrams
    and trigrams provide a bounded, dependency-free index without guessing word
    boundaries.
    """
    value = text.lower()
    result = set(re.findall(r"[a-z_][a-z0-9_]{1,}", value))
    cjk_terms = set()
    for run in re.findall(r"[\u3400-\u9fff]+", value):
        if len(run) <= 8:
            cjk_terms.add(run)
        for size in (2, 3):
            cjk_terms.update(run[index:index + size] for index in range(max(0, len(run) - size + 1)))
            if len(cjk_terms) >= 256:
                break
        if len(cjk_terms) >= 256:
            break
    result.update(sorted(cjk_terms)[:256])
    return {term for term in sorted(result)[:512] if len(term) >= 2}


def _workspace_fingerprint(workspace):
    """Hash the checked-out base plus any local content that can affect retrieval."""
    root = Path(workspace).resolve()
    try:
        head = git(root, "rev-parse", "HEAD")
        changed = [name for name in git(
            root, "diff", "--name-only", "-z", "--no-ext-diff", "--no-textconv", "HEAD", "--").split("\0") if name]
        untracked = [name for name in git(
            root, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if name]
        names = sorted(set(changed) | set(untracked))
    except ProcessError:
        head = ""
        names = []
        for parent, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [name for name in dirs if name != ".git" and not name.startswith(".rsi-")]
            names.extend((Path(parent) / name).relative_to(root).as_posix() for name in files
                         if not name.startswith(".rsi-"))

    digest = hashlib.sha256(head.encode("utf-8"))
    remaining = _INDEX_BYTES
    for name in names:
        if not code_graph.safe_path(name):
            continue
        path = root / name
        digest.update(name.encode("utf-8", "surrogateescape"))
        if path.is_symlink():
            digest.update(b"symlink\0" + os.readlink(path).encode("utf-8", "surrogateescape"))
            continue
        if path.resolve() != path or not path.is_file():
            digest.update(b"missing\0")
            continue
        size = path.stat().st_size
        if size > remaining:
            # Never let an unusually large dirty tree make an unsafe cache hit.
            return head + ":" + str(time.time_ns())
        remaining -= size
        with path.open("rb") as stream:
            unread = size
            while unread:
                chunk = stream.read(min(_FILE_BYTES, unread))
                if not chunk:
                    return head + ":" + str(time.time_ns())
                unread -= len(chunk)
                digest.update(chunk)
            if os.fstat(stream.fileno()).st_size != size:
                return head + ":" + str(time.time_ns())
    return digest.hexdigest()


_TEXT = code_graph.SOURCE_SUFFIXES | {
    ".c", ".cc", ".cpp", ".css", ".dart", ".ex", ".exs", ".fs", ".go", ".h", ".hpp",
    ".html", ".json", ".kts", ".lua", ".m", ".md", ".php", ".pl", ".rb", ".scss", ".sh",
    ".sql", ".toml", ".xml", ".yaml", ".yml",
}
_WEIGHTS = {"bm25": 1., "seed": 1.3, "graph": 1.1, "co_change": .4}
_TOKENS = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*|[\u3400-\u9fff]+")
_PARTS = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|[A-Z]+|\d+")


def _tokens(text):
    for match in _TOKENS.finditer(text):
        token = match[0]
        if token[0] >= "\u3400":
            if len(token) <= 8:
                yield token
            for n in (2, 3):
                if len(token) > n:
                    for i in range(len(token) - n + 1):
                        yield token[i:i + n]
        else:
            lower = token.lower()
            yield lower
            if "_" in token or token != lower:
                for part in _PARTS.findall(token):
                    if part.lower() != lower:
                        yield part.lower()


def _bm25(fields, query):
    """Standard BM25 per field. Retain term frequencies only for the query."""
    counts, lengths, df = {}, {}, Counter()
    for path, text in fields.items():
        tf = Counter()
        length = 0
        for token in _tokens(text):
            length += 1
            if token in query:
                tf[token] += 1
        lengths[path] = length
        if tf:
            counts[path] = tf
            df.update(tf.keys())
    n = len(fields)
    average = sum(lengths.values()) / max(1, n) or 1
    idf = {word: math.log1p((n - freq + .5) / (freq + .5)) for word, freq in df.items()}
    scores = {}
    for path, tf in counts.items():
        k = 1.2 * (.25 + .75 * lengths[path] / average)
        scores[path] = sum(idf[t] * freq * 2.2 / (freq + k) for t, freq in tf.items())
    return scores


def _path_match(path, text, words):
    lower = path.lower()
    stem = Path(path).stem.lower()
    return (100 if lower in text else 0) + (40 if stem in words else 0) + sum(
        len(word) for word in words if word in lower)


@lru_cache(maxsize=3)
def _code_index(root, fingerprint, cited_paths=(), text="", tracebacks=()):
    workspace = Path(root)
    paths = code_graph.workspace_paths(workspace)
    frames = code_graph.extract_traceback_seeds(tracebacks, paths)
    priority = set(cited_paths) | {frame["path"] for frame in frames}
    words = sorted({t for t in _tokens(text) if len(t) >= 2}, key=lambda t: (-len(t), t))[:256]
    lower = text.lower()
    matches = {p: _path_match(p, lower, words) for p in paths}
    ordered = sorted(paths, key=lambda p: (p not in priority, -matches[p], p))[:8000]
    sources = dict.fromkeys(ordered, "")
    readable = [p for p in ordered if Path(p).suffix.lower() in _TEXT]
    # Reserve a share for every path before distributing spare bytes. Large
    # early files can consume spare capacity, never another file's share.
    remaining = _INDEX_BYTES
    for index, path in enumerate(readable):
        share = remaining // (len(readable) - index)
        if path in priority:
            share = remaining
        elif matches[path]:
            share = max(share, remaining - min(remaining // 2, 4096 * (len(readable) - index - 1)))
        size = min(share, _FILE_BYTES)
        source = code_graph.read_source(workspace, path, size) or ""
        remaining -= min(size, len(source.encode()))
        sources[path] = source
    graph = code_graph.build_graph(root, sources=sources, frames=frames)
    return sources, len(paths), graph, frames


def _rrf(rankings, weights):
    fused = Counter()
    for channel, scores in rankings.items():
        if weights[channel] <= 0:
            continue
        for rank, path in enumerate(sorted(scores, key=lambda p: (-scores[p], p)), 1):
            fused[path] += weights[channel] / (60 + rank)
    return fused


def _anchors(source, nodes, matches, quotes, frames, query):
    anchors = {}
    lines = source.splitlines()
    for quote in quotes:
        offset = source.find(quote) if quote else -1
        if offset >= 0:
            line = source.count("\n", 0, offset) + 1
            if line <= len(lines):
                anchors[line] = lines[line - 1][:160]
    for line in frames:
        if 0 < line <= len(lines):
            anchors.setdefault(line, lines[line - 1][:160])
    symbols = []
    for node in sorted(nodes, key=lambda n: n.symbol_id not in matches):
        if len(anchors) >= 8:
            break
        anchors.setdefault(node.start_line, node.signature)
        symbols.append(node.qualified_name)
    if query:
        for number, line in enumerate(lines, 1):
            if len(anchors) >= 12:
                break
            if number not in anchors and any(t in query for t in _tokens(line)):
                anchors[number] = line[:160]
    return [{"line": line, "declaration": value} for line, value in anchors.items()], symbols


def _cost(row):
    # Approximate a token by four UTF-8 bytes of the complete compact record.
    return max(1, (len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()) + 3) // 4)


def _select(candidates, features, pinned, limit, budget):
    """Reserve a first round for distinct roles, then fill by marginal gain."""
    selected, used = [], set()
    similarity = Counter()
    pool = {}
    for path, row in candidates.items():
        cost = _cost(row)
        while cost > min(180, budget) and (len(row["anchors"]) > 1 or len(row["symbols"]) > 1):
            if len(row["anchors"]) > 1:
                row["anchors"].pop()
            if len(row["symbols"]) > len(row["anchors"]):
                row["symbols"].pop()
            cost = _cost(row)
        pool[path] = cost
    while pool and len(selected) < limit:
        available = [p for p, cost in pool.items() if cost <= budget]
        if not available:
            break
        reserved = [p for p in available if candidates[p]["slot"] not in used]
        choices = reserved or available
        def priority(path):
            row = candidates[path]
            gain = (row["score"] - .01 * similarity[path]) / pool[path]
            return (-pinned.get(path, 0), -gain, -row["score"], path)
        winner = min(choices, key=priority)
        row = candidates[winner]
        selected.append(row)
        used.add(row["slot"])
        budget -= pool.pop(winner)
        for path in pool:
            left, right = features[path], features[winner]
            similarity[path] = max(similarity[path], len(left & right) / max(1, len(left | right)))
    return selected


@lru_cache(maxsize=64)
def _code_map_cached(root, fingerprint, text, limit, evidence=(), base_sha=None, tracebacks=(),
                     retrieval_weights=(), graph_hops=2, token_budget=None, history_workspace=None):
    quotes = defaultdict(list)
    for path, quote in evidence:
        quotes[path].append(quote)
    sources, total, graph, frames = _code_index(root, fingerprint, tuple(sorted(quotes)), text, tracebacks)
    words = set(t for t in _tokens(text) if len(t) >= 2)
    exact = {t.lower() for t in _TOKENS.findall(text) if len(t) >= 2}
    query = set(sorted(words, key=lambda t: (-len(t), t))[:256])
    symbols = {p: [graph.nodes[k] for k in graph.by_path[p]] for p in sources}
    symbol_text = {p: " ".join(n.qualified_name for n in nodes) for p, nodes in symbols.items()}
    bm25 = Counter()
    for fields, weight in (({p: p for p in sources}, 3), (symbol_text, 5), (sources, 1)):
        for path, value in _bm25(fields, query).items():
            bm25[path] += weight * value

    seeds, frame_lines, matches = Counter(), defaultdict(list), set()
    pinned, reasons = {}, defaultdict(list)
    for frame in frames:
        path, line = frame["path"], frame["line"]
        if path not in sources:
            continue
        frame_lines[path].append(line)
        seeds[path] = 10
        pinned[path] = 4
        reasons[path].append("FAILURE_FRAME")
        for node in symbols[path]:
            if node.start_line <= line <= node.end_line or node.qualified_name == frame["symbol"]:
                seeds[node.symbol_id] = 10
                matches.add(node.symbol_id)
    lower = text.lower()
    for path, nodes in symbols.items():
        if path in quotes:
            seeds[path] += 12
            pinned[path] = 5
            reasons[path].append("evidence")
        if path.lower() in lower or Path(path).stem.lower() in exact:
            seeds[path] += 6
            pinned.setdefault(path, 3 if path.lower() in lower else 1)
            reasons[path].append("exact_path")
        for node in nodes:
            name = node.qualified_name.lower().split(".")[-1]
            if name in exact:
                seeds[node.symbol_id] += 8
                matches.add(node.symbol_id)
                # A full identifier is stronger evidence than a token obtained
                # by splitting another identifier (e.g. checks in run_checks).
                pinned[path] = max(pinned.get(path, 0), 2 + min(len(name), 100) / 100)
                reasons[path].append("exact_symbol")
    seed_paths = Counter()
    for key, score in seeds.items():
        path = graph.nodes[key].path
        seed_paths[path] = max(seed_paths[path], score)
    if not seeds:
        seeds.update(dict(bm25.most_common(5)))
    propagated = Counter()
    for key, value in code_graph.propagate_local(graph, seeds, hops=graph_hops).items():
        propagated[graph.nodes[key].path] += value
    callers = set()
    for edge in graph.edges:
        src, dst = graph.nodes[edge.source_id].path, graph.nodes[edge.target_id].path
        if src != dst and dst in seed_paths and edge.relation in ("CALLS", "TESTS", "IMPORTS"):
            reasons[src].append(edge.relation)
            if edge.relation == "CALLS":
                callers.add(src)
    co_change = Counter()
    weights = {**_WEIGHTS, **dict(retrieval_weights)}
    if weights["seed"] <= 0:
        pinned = {p: value for p, value in pinned.items() if p in quotes or p in frame_lines}
    if seeds and weights["co_change"] > 0:
        edges = code_graph.build_co_change_edges(history_workspace or root, base_sha)
        for edge in edges:
            a, b = edge.source_id, edge.target_id
            for path, partner in ((a, b), (b, a)):
                if path in sources and partner in (seed_paths or seeds):
                    co_change[path] += edge.confidence * (seed_paths or seeds)[partner]
    rankings = {"bm25": bm25, "seed": seed_paths, "graph": propagated, "co_change": co_change}
    scores = _rrf(rankings, weights)
    roles = defaultdict(list)
    for path in sorted(sources, key=lambda p: (-pinned.get(p, 0), -scores[p], p)):
        if path in frame_lines:
            slot = "failure_frames"
        elif test_path(path):
            slot = "tests"
        elif path in callers:
            slot = "callers"
        elif re.search(r"(?:^|[/_.-])(?:schemas?|contracts?|docs?|api|openapi)(?:[/_.-]|$)|\.(?:sql|md)$", path, re.I):
            slot = "contracts"
        else:
            slot = "implementations"
        roles[slot].append(path)
    candidates, features = {}, {}
    for slot, paths in roles.items():
        for path in paths[:max(32, limit * 3)]:
            anchors, names = _anchors(sources[path], symbols[path], matches, quotes.get(path, []),
                                      frame_lines.get(path, []), query if path in bm25 else ())
            why = reasons[path] + [key for key in rankings if path in rankings[key]]
            candidates[path] = {"path": path, "anchors": anchors, "slot": slot, "score": round(scores[path], 9),
                                "reasons": list(dict.fromkeys(why)), "symbols": names}
            features[path] = set(_tokens(path)) | set(names) | set(_tokens(symbol_text[path]))
    budget = max(0, limit * 180 if token_budget is None else token_budget)
    rows = _select(candidates, features, pinned, limit, budget)
    counts = Counter(row["slot"] for row in rows)
    mass = sum(row["score"] for row in rows)
    probabilities = [row["score"] / mass for row in rows if row["score"]]
    entropy = -sum(p * math.log(p) for p in probabilities) / math.log(len(rows)) if len(rows) > 1 else 0.
    return {"files": rows, "total_files": total, "truncated": total > len(rows),
            "retrieval_meta": {"method": "hybrid_symbol_graph", "graph_nodes": len(graph.nodes),
                               "graph_edges": len(graph.edges), "slot_counts": dict(counts),
                               "co_change_used": bool(co_change), "retrieval_entropy": min(1., entropy),
                               "token_budget": budget, "tokens": sum(map(_cost, rows))}}


def code_map(workspace, text, limit=24, *, evidence=(), base_sha=None, tracebacks=(),
             retrieval_weights=None, graph_hops=2, token_budget=None, history_workspace=None):
    root = str(Path(workspace).resolve())
    fingerprint = _workspace_fingerprint(root)
    weights = tuple(sorted((retrieval_weights or {}).items()))
    traces = (tracebacks,) if isinstance(tracebacks, str) else tuple(tracebacks)
    return copy.deepcopy(_code_map_cached(root, fingerprint, text, limit, tuple(evidence)[:8], base_sha,
                                          traces, weights, graph_hops, token_budget, history_workspace))


def related(rows, text, limit=3, characters=5000):
    words = terms(text)
    def matches(row):
        return words & terms(row.get("content", "") + " " + " ".join(row.get("triggers", [])))
    ranked = sorted(rows, key=lambda r: (-len(matches(r)), -r.get("created", 0)))
    result, used = [], 0
    for row in ranked:
        content = row.get("content", "")
        if not matches(row) or used + len(content) > characters:
            continue
        result.append(row)
        used += len(content)
        if len(result) == limit:
            break
    return result
