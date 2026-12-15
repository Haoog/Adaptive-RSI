"""Project facts owned by the host. No model, strategy or compatibility key is part of their identity."""
import ast
import hashlib
import json
import math
import random
from pathlib import Path
import re
import time
from typing import Protocol

from .config import fingerprint, relative_path
from .gitops import git
from .maintenance_evidence import full_sha
from .process import Cancelled
from .store import decode_object, encode, uid


class LanguageAnalyzer(Protocol):
    def symbols(self, source): ...
    def references(self, source): ...
    def changed_symbols(self, before, after): ...
    def fingerprint(self, symbol): ...


class TextAnalyzer:
    """An opaque file symbol supports change detection, never an AST claim."""
    def symbols(self, source):
        return {"<file>": source}

    def references(self, source):
        return set(re.findall(r"[A-Za-z_]\w*", source))

    def fingerprint(self, symbol):
        return fingerprint(symbol)

    def changed_symbols(self, before, after):
        left, right = self.symbols(before), self.symbols(after)
        return {name for name in left.keys() | right.keys()
                if name not in left or name not in right or
                self.fingerprint(left[name]) != self.fingerprint(right[name])}


class PythonAnalyzer(TextAnalyzer):
    def symbols(self, source):
        result = {}

        def visit(body, prefix=""):
            for node in body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    result[prefix + node.name] = node
                    if isinstance(node, ast.ClassDef):
                        visit(node.body, prefix + node.name + ".")
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                        if isinstance(target, ast.Name):
                            result[prefix + target.id] = node
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        result[prefix + (alias.asname or alias.name.split(".")[0])] = node
        visit(ast.parse(source).body)
        return result

    def static_binding(self, source, name):
        # Never infer absence from a conditional/repeated binding or a star import.
        tree = ast.parse(source)
        target = name.split(".")[-1]
        bindings = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == target:
                bindings += 1
            if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                raise ValueError("Unknown imported names")
            if isinstance(node, (ast.AugAssign, ast.Delete)):
                if any(isinstance(n, ast.Name) and n.id == target for n in ast.walk(node)):
                    raise ValueError("Dynamic binding")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(
                    node.func.value, ast.Name) and node.func.value.id == target and node.func.attr in (
                    "append", "extend", "insert", "clear", "add", "update", "remove", "discard", "pop"):
                raise ValueError("Dynamic collection")
        symbols = self.symbols(source)
        if bindings > 1 or name not in symbols and any(
                isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == target or
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == target
                for node in ast.walk(tree)):
            raise ValueError("Binding cannot be resolved statically")
        return symbols.get(name)

    def references(self, source):
        return {node.id for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}

    def fingerprint(self, symbol):
        return fingerprint(ast.dump(symbol, include_attributes=False))

    def fields(self, node):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            raise ValueError("Expected a literal field list")
        value = ast.literal_eval(node.value)
        if isinstance(value, str):
            return {field.strip() for field in value.split(",")}
        if isinstance(value, (list, tuple, set, dict)) and all(isinstance(k, str) for k in value):
            return set(value)
        raise ValueError("Unknown field collection")


ANALYZERS = {".py": PythonAnalyzer(), ".pyi": PythonAnalyzer()}


def analyzer_for(path):
    return ANALYZERS.get(Path(path).suffix.lower(), TextAnalyzer())


def _path(path):
    if (not relative_path(path) or len(path) > 512 or path in (".", "..") or
            Path(path).as_posix() != path or any(p.lower() == ".git" or p.startswith(".rsi-")
                                                for p in Path(path).parts)):
        raise ValueError("Expected a repository-relative source path")
    return path


def changed_paths(repository, before, after):
    if not full_sha(before) or not full_sha(after):
        raise ValueError("Expected full commit IDs")
    paths = git(repository, "--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv",
                "--no-renames", "--name-only", "-z", before, after, "--", local_only=True)
    return sorted({_path(path) for path in paths.split("\0") if path})


def _target(root, path):
    target = Path(root).resolve(strict=True)
    for part in Path(_path(path)).parts:
        target = target / part
        if target.is_symlink():
            raise ValueError("Symlink is outside the evidence boundary")
    return target


def _source(root, path):
    target = _target(root, path)
    if not target.is_file() or target.stat().st_size > 1024 * 1024:
        raise ValueError("Not a bounded source file")
    return target.read_text(encoding="utf-8")


def _check(root, predicate):
    path, op = predicate["path"], predicate["op"]
    if op == "path_exists":
        return _target(root, path).exists()
    source = _source(root, path)
    if op in ("text_contains", "text_absent"):
        text = predicate["text"]
        if isinstance(text, str) and text:
            return (text in source) == (op == "text_contains")
        return None
    analyzer = analyzer_for(path)
    if type(analyzer) is TextAnalyzer:
        return None
    symbol = predicate["symbol"]
    if not isinstance(symbol, str) or not symbol:
        return None
    node = (analyzer.static_binding(source, symbol) if hasattr(analyzer, "static_binding")
            else analyzer.symbols(source).get(symbol))
    if op in ("symbol_exists", "symbol_absent"):
        return (node is not None) == (op == "symbol_exists")
    if op in ("field_is_present", "field_is_absent") and node is not None and hasattr(analyzer, "fields"):
        field = predicate["field"]
        if isinstance(field, str) and field:
            return (field in analyzer.fields(node)) == (op == "field_is_present")
    return None


UNREADABLE = (OSError, SyntaxError, ValueError, TypeError, KeyError, RecursionError, RuntimeError)


def verify_predicate(root, predicate):
    """Tri-state. A missing file, dynamic expression or unsupported language cannot prove absence."""
    try:
        result = _check(root, predicate)
    except UNREADABLE:
        result = None
    return "unverified" if result is None else "verified" if result else "invalid"


def _fingerprints(root, scope, predicates):
    """Pin whole files unless a more precise predicate or symbol owns the premise."""
    anchors = {}
    narrow = {item["path"] for item in predicates}
    for item in scope["symbols"]:
        path, symbol = item["path"], item["symbol"]
        analyzer = analyzer_for(path)
        if type(analyzer) is TextAnalyzer:
            raise ValueError("Unverified symbol")
        anchors.setdefault(path, {})[symbol] = analyzer.fingerprint(analyzer.symbols(_source(root, path))[symbol])
        narrow.add(path)
    for path in set(scope["paths"]) - narrow:
        anchors[path] = hashlib.sha256(_source(root, path).encode()).hexdigest()
    return anchors


def commit_validity(repository, sha, paths):
    """Pin the reviewed tree, even when the project checkout is on a development branch."""
    if not full_sha(sha):
        raise ValueError("A full reviewed commit is required")
    blobs = dict.fromkeys(paths)
    entries = git(repository, "--no-replace-objects", "--literal-pathspecs", "ls-tree", "-z", sha, "--",
                  *[_path(p) for p in paths], local_only=True)
    for entry in filter(None, entries.split("\0")):
        header, name = entry.split("\t", 1)
        mode, kind, oid = header.split()
        blobs[name] = oid if kind == "blob" and mode in ("100644", "100755") else "unverified"
    return {"predicates": [], "blobs": blobs}


def _validate(root, scope, validity):
    try:
        predicates = validity["predicates"]
        for predicate in predicates:
            status = verify_predicate(root, predicate)
            if status != "verified":
                return status
        for path, oid in validity.get("blobs", {}).items():
            target = _target(root, path)
            if oid is None:
                if target.exists():
                    return "invalid"
                continue
            if oid == "unverified" or not target.is_file() or target.stat().st_size > 1024 * 1024:
                return "unverified"
            data = target.read_bytes()
            blob = b"blob %d\0" % len(data) + data
            algorithm = hashlib.sha1 if len(oid) == 40 else hashlib.sha256
            if algorithm(blob).hexdigest() != oid:
                return "invalid"
        if validity.get("anchors") is not None and _fingerprints(root, scope, predicates) != validity["anchors"]:
            return "invalid"
        return "verified"
    except UNREADABLE:
        return "unverified"


def _scope(paths, triggers, symbols):
    if any(not isinstance(t, str) or not t.strip() for t in triggers):
        raise ValueError("Non-empty triggers required")
    symbols = [{"path": _path(s["path"]), "symbol": s["symbol"]} for s in symbols]
    paths = sorted({_path(path) for path in paths} | {s["path"] for s in symbols})
    if not (paths or triggers) or max(len(paths), len(triggers), len(symbols)) > 32:
        raise ValueError("Choose a bounded path or trigger scope")
    return {"paths": paths, "triggers": sorted({t.lower() for t in triggers}),
            "symbols": sorted(symbols, key=encode)}


# Legacy reviews may confirm a demonstration without a production run. Preserve
# those reviews separately from actual execution stops in every aggregate.
PRODUCTION_STOP = ("kind='prevented_regression' AND CASE WHEN json_valid(evidence_json) THEN "
                   "json_extract(evidence_json,'$.source')='production' END")


def event(db, project, identifier, kind, evidence, *, task_id=None, run_id=None, commit_sha=None):
    if run_id:
        run = db.execute("SELECT task FROM runs WHERE id=? AND project=?", (run_id, project)).fetchone()
        if not run or task_id and task_id != run["task"]:
            raise ValueError("Run does not belong to this project and task")
        task_id = run["task"]
    if task_id and not db.execute("SELECT 1 FROM tasks WHERE id=? AND project=?", (task_id, project)).fetchone():
        raise ValueError("Task does not belong to this project")
    return db.execute("INSERT INTO knowledge_events(project,knowledge_id,kind,task_id,run_id,commit_sha,evidence_json,created) "
               "VALUES (?,?,?,?,?,?,?,?)", (project, identifier, kind, task_id, run_id, commit_sha,
                                             encode(evidence), time.time())).lastrowid


def _retire(db, row, status, kind, evidence, commit_sha=None):
    db.execute("UPDATE project_knowledge SET status=?,updated=? WHERE id=?", (status, time.time(), row["id"]))
    db.execute("UPDATE guardrail_assets SET status='retired',updated=? WHERE knowledge_id=? AND status='active'",
               (time.time(), row["id"]))
    event(db, row["project"], row["id"], kind, evidence, commit_sha=commit_sha)


def _record(db, project, kind, title, content, *, branch, scope, provenance, validity,
            risk_level="medium", supersedes=None, legacy_rule_id=None):
    if not all(isinstance(s, str) and s.strip() for s in (branch, title, content)):
        raise ValueError("Branch, title and content required")
    if len(content) > 4000 or len(title) > 800:
        raise ValueError("Knowledge exceeds the prompt budget")
    sha = provenance.get("commit_sha")
    if sha is not None and not full_sha(sha):
        raise ValueError("Expected a full evidence SHA")
    now, identifier = time.time(), uid()
    if supersedes:
        old = db.execute("SELECT * FROM project_knowledge WHERE project=? AND id=? AND branch=? "
                         "AND kind=? AND scope_json=? AND status IN ('confirmed','needs_reverify','compressed')",
                         (project, supersedes, branch, kind, encode(scope))).fetchone()
        if not old:
            raise ValueError("A replacement must cite live knowledge in the same scope")
        _retire(db, old, "superseded", "superseded", {"replacement": identifier}, sha)
    db.execute("INSERT INTO project_knowledge(id,project,branch,kind,title,content,scope_json,provenance_json,"
               "validity_json,risk_level,status,supersedes,legacy_rule_id,last_verified_at,created,updated) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,'confirmed',?,?,?,?,?)",
               (identifier, project, branch, kind, title, content, encode(scope), encode(provenance), encode(validity),
                risk_level, supersedes, legacy_rule_id, now if validity.get("anchors") is not None else None, now, now))
    for action in ("recorded", "confirmed"):
        event(db, project, identifier, action, provenance, task_id=provenance.get("task_id"),
              run_id=provenance.get("run_id"), commit_sha=sha)
    # A direct contradiction must never reach a prompt before the next sweep.
    peers = db.execute("SELECT id,project FROM project_knowledge WHERE project=? AND branch=? AND kind=? AND scope_json=? "
                       "AND title=? AND id<>? AND status='confirmed' AND content<>?",
                       (project, branch, kind, encode(scope), title, identifier, content)).fetchall()
    if peers:
        for peer in peers:
            _retire(db, peer, "needs_reverify", "invalidated", {"conflict": identifier})
        _retire(db, {"id": identifier, "project": project}, "needs_reverify", "invalidated",
                {"conflicts": [p["id"] for p in peers]})
    return identifier


class Knowledge:
    def __init__(self, store):
        self.store = store

    def branch(self, project, repository, base, sealed=None):
        if not self.store.one("SELECT 1 FROM project_knowledge WHERE project=? AND status='confirmed' LIMIT 1",
                              (project,)):
            return None
        if sealed:
            return sealed
        try:
            branch = git(repository, "symbolic-ref", "--quiet", "--short", "HEAD", local_only=True)
            if git(repository, "rev-parse", "--verify", "refs/heads/" + branch, local_only=True) == base:
                return branch
        except Cancelled:
            raise
        except RuntimeError:
            pass
        return None

    @staticmethod
    def _check_main(snapshot, branch):
        # A live development checkout cannot supply a mainline confirmation.
        if branch == "main" and (Path(snapshot) / ".git").exists():
            current = git(snapshot, "branch", "--show-current", local_only=True)
            if current != "main":
                raise ValueError("Confirm mainline facts on the main branch")

    def record(self, project, kind, title, content, *, branch, snapshot, paths=(), triggers=(), symbols=(),
               predicates=(), provenance=None, risk_level="medium", supersedes=None):
        """Explicit host confirmation. Unconfirmed feedback belongs in learning_candidates."""
        self._check_main(snapshot, branch)
        scope = _scope(paths, triggers, symbols)
        validity = {"predicates": list(predicates)}
        if len(predicates) > 32 or _validate(snapshot, scope, validity) != "verified":
            raise ValueError("Unverified premise")
        try:
            validity["anchors"] = _fingerprints(snapshot, scope, predicates)
        except UNREADABLE as exc:
            raise ValueError("Unverified file or symbol") from exc
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return _record(db, project, kind, title, content, branch=branch, scope=scope, validity=validity,
                           provenance=provenance or {}, risk_level=risk_level, supersedes=supersedes)

    def revoke(self, project, identifier, reason, *, reviewer=None):
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A revocation reason is required")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM project_knowledge WHERE project=? AND id=? AND "
                             "status IN ('confirmed','needs_reverify','compressed')", (project, identifier)).fetchone()
            if not row:
                raise ValueError("No current knowledge to revoke")
            evidence = {"reason": reason}
            if reviewer:
                evidence["reviewer"] = reviewer
            _retire(db, row, "revoked", "revoked", evidence)

    def reverify(self, project, identifier, snapshot, *, branch, reason):
        row = self.store.one("SELECT * FROM project_knowledge WHERE project=? AND id=? AND branch=? "
                             "AND status IN ('needs_reverify','compressed')", (project, identifier, branch))
        if not row or not reason.strip():
            raise ValueError("Reverification requires a matching record and reason")
        self._check_main(snapshot, branch)
        scope, validity = json.loads(row["scope_json"]), json.loads(row["validity_json"])
        predicates = validity["predicates"]
        if _validate(snapshot, scope, {"predicates": predicates}) != "verified":
            raise ValueError("Premise is still unverified")
        validity = {"predicates": predicates, "anchors": _fingerprints(snapshot, scope, predicates)}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM project_knowledge WHERE project=? AND branch=? AND kind=? AND scope_json=? "
                          "AND title=? AND id<>? AND status='confirmed' AND content<>?",
                          (project, branch, row["kind"], row["scope_json"], row["title"], identifier,
                           row["content"])).fetchone():
                raise ValueError("Resolve the conflicting rule first")
            now = time.time()
            if not db.execute("UPDATE project_knowledge SET status='confirmed',validity_json=?,last_verified_at=?,"
                              "updated=? WHERE id=? AND updated=? AND status=?",
                              (encode(validity), now, now, identifier, row["updated"], row["status"])).rowcount:
                raise ValueError("Knowledge changed during verification")
            event(db, project, identifier, "reverified", {"reason": reason, "validity": validity})

    def _verify(self, row, snapshot, commit_sha, persist):
        try:
            status = _validate(snapshot, json.loads(row["scope_json"]), json.loads(row["validity_json"]))
        except UNREADABLE:
            status = "unverified"
        if persist and status != "verified":
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM project_knowledge WHERE id=? AND status='confirmed' AND updated=?",
                              (row["id"], row["updated"])).fetchone():
                    _retire(db, row, "needs_reverify", "invalidated", {"premise": status}, commit_sha)
        return status

    def refresh(self, project, branch, snapshot, repository, base):
        """Check the new baseline once per branch, independently of the current task's scope."""
        if not branch or not full_sha(base):
            return
        key = "knowledge-baseline:" + fingerprint([project, branch])
        previous = self.store.setting(key)
        if previous == base:
            return
        try:
            self.detect_changes(project, branch, snapshot, repository, previous, base)
        except Cancelled:
            raise
        except (ValueError, RuntimeError):
            # A shallow replacement or a rewritten history may no longer contain the prior tree.
            self.detect_changes(project, branch, snapshot, repository, None, base)
        self.store.put_setting(key, base)

    def detect_changes(self, project, branch, snapshot, repository, before, after):
        changed = set(changed_paths(repository, before, after)) if before else None
        results = {}
        for row in self.store.query("SELECT * FROM project_knowledge WHERE project=? AND branch=? AND status='confirmed'",
                                    (project, branch)):
            relevant = set(json.loads(row["scope_json"])["paths"])
            relevant.update(p["path"] for p in json.loads(row["validity_json"])["predicates"])
            if changed is None or relevant & changed:
                results[row["id"]] = self._verify(row, snapshot, after, True)
        return results

    def retrieve(self, project, branch, snapshot, paths, text, *, repository=None, base=None, persist=True, frozen_rows=None):
        """One selector for real and experimental arms. Candidate trees cannot invalidate the baseline."""
        from .evolution import Evolution

        paths = {path for path in paths if isinstance(path, str) and path}
        ranked = []
        rows = frozen_rows if frozen_rows is not None else self.store.query(
                "SELECT * FROM project_knowledge WHERE project=? AND branch=? AND status='confirmed' "
                "ORDER BY created DESC,id", (project, branch))
        for row in rows:
            if row["project"] != project or row["branch"] != branch:
                continue
            scope = json.loads(row["scope_json"])
            matches = sorted({p for p in scope["paths"] if any(
                p == path or p.startswith(path.rstrip("/") + "/") for path in paths)})
            if scope["paths"] and not matches:
                continue
            if scope["triggers"] and not Evolution.skill_relevant(scope["triggers"], text):
                continue
            ranked.append({**row, "relevance": len(matches)})
        # Never project today's outcomes into a sealed historical experiment.
        optional = [row["id"] for row in ranked if not _mandatory(row)]
        if frozen_rows is None and len(optional) > 1:
            effects = memory_utilities(self.store, project, optional)
            for row in ranked:
                row.update(effects.get(row["id"], {}))
        result, remaining = [], 5000
        ancestry = {}
        for row in rank_memories_by_utility(ranked):
            sha = json.loads(row["provenance_json"]).get("commit_sha")
            if sha and sha != base:
                if not repository or not full_sha(base):
                    continue
                if sha not in ancestry:
                    try:
                        git(repository, "--no-replace-objects", "merge-base", "--is-ancestor", sha, base, local_only=True)
                        ancestry[sha] = True
                    except Cancelled:
                        raise
                    except RuntimeError:
                        ancestry[sha] = False
                if not ancestry[sha]:
                    continue
            if self._verify(row, snapshot, base, persist) != "verified":
                continue
            item = {key: row[key] for key in ("id", "kind", "title", "content", "risk_level")}
            size = len(encode(item))
            if size <= remaining:
                result.append(item)
                remaining -= size
                if len(result) == 3:
                    break
        return result

    def injected(self, project, items, stage, run, base):
        """Record actual prompt use only. Retrieval, cache hits and trials are not successful interventions."""
        if not items:
            return
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for item in items:
                evidence = {"stage": stage, "prompt_item_sha256": fingerprint(item)}
                for kind in ("hit", "injected"):
                    event(db, project, item["id"], kind, evidence, run_id=run["id"],
                          task_id=run["task"], commit_sha=base)
                db.execute("UPDATE project_knowledge SET hit_count=hit_count+1,last_verified_at=? WHERE id=?",
                           (time.time(), item["id"]))

    def refresh_main(self, project, head, checkpoint, interrupted):
        """Recheck against local Git objects, even if HEAD is dirty or on a topic branch."""
        import os
        import tempfile
        from .process import run_process

        for row in self.store.query("SELECT * FROM project_knowledge WHERE project=? AND branch='main' "
                                    "AND status='confirmed'", (project["id"],)):
            checkpoint()
            repo = project["path"]
            sha = decode_object(row["provenance_json"]).get("commit_sha")
            scope, validity = json.loads(row["scope_json"]), json.loads(row["validity_json"])
            paths = set(scope["paths"]) | {p["path"] for p in validity["predicates"]}
            paths.update(validity.get("blobs", {}))
            try:
                if sha and sha != head:
                    if not full_sha(sha):
                        raise ValueError("Invalid knowledge ancestor")
                    git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", sha, head, local_only=True)
                # Materialize only bounded regular blobs. Never check out hooks, filters or symlinks.
                with tempfile.TemporaryDirectory(dir=self.store.root) as root:
                    blobs = commit_validity(repo, head, sorted(paths))["blobs"] if paths else {}
                    for path, oid in blobs.items():
                        checkpoint()
                        if oid is None:
                            continue
                        if oid == "unverified":
                            raise ValueError("Not a regular blob")
                        result = run_process(["git", "--no-replace-objects", "-C", repo, "cat-file", "blob", oid],
                                             env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
                                             timeout=5, output_mb=1, cancel=interrupted)
                        if result["exit_code"] or result["error"]:
                            raise ValueError("Unavailable blob")
                        target = _target(root, path)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(result["stdout"], encoding="utf-8")
                    status = _validate(root, scope, validity)
            except Cancelled:
                raise
            except UNREADABLE:
                status = "unverified"
            checkpoint()
            if status != "verified":
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("SELECT 1 FROM project_knowledge WHERE id=? AND status='confirmed' AND updated=?",
                                  (row["id"], row["updated"])).fetchone():
                        _retire(db, row, "needs_reverify", "invalidated", {"main": status}, head)

    def consolidate(self, project, max_items=32, *, checkpoint=None):
        """Rotate through the oldest unprocessed rows. Keep the full history of compressed entries."""
        if type(max_items) is not int or not 1 <= max_items <= 256:
            raise ValueError("Choose a batch size between 1 and 256")
        now = time.time()
        counters = {"examined": 0, "merged": 0, "conflicts": 0, "compressed": 0}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT * FROM project_knowledge WHERE project=? AND status='confirmed' "
                              "ORDER BY consolidated,id LIMIT ?", (project, max_items)).fetchall()
            for row in rows:
                if checkpoint:
                    checkpoint()
                if not db.execute("UPDATE project_knowledge SET consolidated=? WHERE id=? AND status='confirmed'",
                                  (now, row["id"])).rowcount:
                    continue
                counters["examined"] += 1
                other = db.execute("SELECT * FROM project_knowledge WHERE project=? AND branch=? AND kind=? "
                                   "AND scope_json=? AND title=? AND status='confirmed' AND id<>? LIMIT 1",
                                   (project, row["branch"], row["kind"], row["scope_json"], row["title"],
                                    row["id"])).fetchone()
                if other:
                    if (other["content"], other["validity_json"]) != (row["content"], row["validity_json"]):
                        for item, peer in ((row, other), (other, row)):
                            _retire(db, item, "needs_reverify", "invalidated", {"conflict": peer["id"]})
                        counters["conflicts"] += 1
                    else:
                        levels = ("low", "medium", "high", "critical")
                        keep, duplicate = sorted((row, other), key=lambda r: (-levels.index(r["risk_level"]), r["created"]))
                        _retire(db, duplicate, "superseded", "superseded", {"duplicate_of": keep["id"]})
                        db.execute("UPDATE project_knowledge SET hit_count=hit_count+?,proven_count=proven_count+? "
                                   "WHERE id=?", (duplicate["hit_count"], duplicate["proven_count"], keep["id"]))
                        counters["merged"] += 1
                elif (row["risk_level"] == "low" and not row["hit_count"] and not row["proven_count"] and
                      row["updated"] < now - 180 * 86400 and not db.execute(
                          "SELECT 1 FROM guardrail_assets WHERE knowledge_id=? AND status='active'", (row["id"],)).fetchone()):
                    _retire(db, row, "compressed", "compressed", {"reason": "unused_low_risk_180_days"})
                    counters["compressed"] += 1
        return counters


def asset_snapshot(store, project):
    """Capture identities and content before an actual switch, excluding mutable usage counters."""
    with store.snapshot():
        if not store.one("SELECT 1 FROM projects WHERE id=?", (project,)):
            raise ValueError("Unknown project")
        facts = store.query("SELECT id,branch,kind,title,content,scope_json,validity_json FROM project_knowledge "
                            "WHERE project=? AND status='confirmed' ORDER BY id", (project,))
        checks = store.query("SELECT g.id,g.knowledge_id,g.spec_json,g.tier FROM guardrail_assets g "
                             "JOIN project_knowledge k ON g.project=k.project AND g.knowledge_id=k.id "
                             "WHERE g.project=? AND g.status='active' AND k.status='confirmed' ORDER BY g.id", (project,))
        return {"project": project, "knowledge": {r["id"]: fingerprint(r) for r in facts},
                "guardrails": {r["id"]: fingerprint(r) for r in checks}}


def verify_cross_model_retention(store, project, old_config, new_config, *, before=None):
    """Compare a saved inventory or project both configurations on one consistent database snapshot."""
    from .config import DEFAULTS, compatibility, merge

    old, new = (compatibility(merge(DEFAULTS, layer)) for layer in (old_config, new_config))
    with store.snapshot():
        current = asset_snapshot(store, project)
        baseline = before if before is not None else current
        if baseline["project"] != project:
            raise ValueError("Wrong project inventory")
        result = {"basis": "observed_switch" if before is not None else "configuration_projection",
                  "old_compatibility": old, "new_compatibility": new, "affected_strategies": []}
        for kind in ("knowledge", "guardrails"):
            previous = baseline[kind]
            missing = sorted(k for k, digest in previous.items() if current[kind].get(k) != digest)
            kept = len(previous) - len(missing)
            result[kind] = {"before": len(previous), "after": len(current[kind]), "retained": kept,
                            "retention_rate": kept / len(previous) if previous else None,
                            "reason": None if previous else "no_prior_assets", "missing_or_changed": missing}
        for row in store.query("SELECT id,kind,status,evidence FROM candidates WHERE project=? "
                               "AND status IN ('stable','ready') ORDER BY id", (project,)):
            evidence = decode_object(row.pop("evidence"))
            expected = evidence.get("compatibility")
            if expected and (expected == old) != (expected == new):
                result["affected_strategies"].append({**row, "compatible_before": expected == old,
                                                      "compatible_after": expected == new})
        return result


_MANDATORY_KINDS = frozenset({"guardrail", "safety", "contract_rule", "maintenance_rule"})


def _mandatory(item):
    return bool(item.get("mandatory") or item.get("risk_level") in ("high", "critical")
                or item.get("kind") in _MANDATORY_KINDS
                or item.get("item_kind") in _MANDATORY_KINDS)


def select_memories_with_attribution(candidates, *, rng=None, drop_prob=0.0):
    """Return retained items and the full assignment log. p always means P(keep)."""
    if not 0 <= drop_prob <= 1:
        raise ValueError("Invalid memory dropout probability")
    rng = rng or random.SystemRandom()
    kept, assignments = [], []
    for item in candidates:
        mandatory = _mandatory(item)
        if not mandatory and (item.get("verified") is False or item.get("predicate_verified") is False):
            continue
        prob = 1.0 if mandatory else 1.0 - drop_prob
        selected = prob == 1 or rng.random() < prob
        if selected:
            kept.append(item)
        assignments.append({"item_id": item.get("id", item.get("item_id")),
                            "item_kind": item.get("kind", item.get("item_kind", "knowledge")),
                            "exposed": selected, "selected": selected, "assignment_prob": prob,
                            "token_cost": item.get("token_cost", 0), "mandatory": mandatory})
    return kept, assignments


def memory_policy_id(store, project, run_id, policy, config):
    """Only the authorized, frozen policy for this ordinary run may assign dropout."""
    from .config import compatibility
    from .solver_policy import policy_fingerprint
    if not policy.memory_drop_prob:
        return None
    frozen = store.setting("run-solver:" + run_id)
    if (isinstance(frozen, dict) and frozen.get("project") == project and frozen.get("id")
            and frozen.get("policy") == policy.to_dict() and frozen.get("fingerprint") == policy_fingerprint(policy)
            and frozen.get("compat_digest") == compatibility(config)):
        return frozen["id"]
    return None


def record_memory_exposure(store, project, run_id, task_id, item_id, *, item_kind="knowledge",
                           exposed, selected, assignment_prob, token_cost=0, mandatory=False):
    fact = store.one("SELECT kind,risk_level FROM project_knowledge WHERE project=? AND id=?", (project, item_id))
    mandatory = mandatory or item_kind in _MANDATORY_KINDS or _mandatory(fact or {})
    if (not 0 <= assignment_prob <= 1 or type(token_cost) is not int or token_cost < 0
            or any(type(v) is not bool for v in (selected, exposed, mandatory))
            or mandatory and not (exposed and selected and assignment_prob == 1)
            or selected and assignment_prob == 0 or not selected and assignment_prob == 1):
        raise ValueError("Inconsistent memory assignment")
    # The caller cannot label an offline or deterministic assignment as authorized.
    policy_id = None
    if fact and not mandatory and 0 < assignment_prob < 1:
        frozen = store.setting("run-solver:" + run_id)
        if isinstance(frozen, dict) and frozen.get("project") == project and frozen.get("id"):
            from .solver_policy import SolverPolicy, policy_fingerprint
            policy = SolverPolicy.from_dict(frozen.get("policy"))
            if policy_fingerprint(policy) != frozen.get("fingerprint") or assignment_prob != 1 - policy.memory_drop_prob:
                raise ValueError("Inconsistent memory assignment")
            policy_id = frozen["id"]
    identifier = uid()
    store.execute("INSERT INTO memory_exposures(id,project,run,task,item_id,item_kind,exposed,selected,"
                  "assignment_prob,token_cost,mandatory,created,policy_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (identifier, project, run_id, task_id, item_id, item_kind, exposed, selected,
                   assignment_prob, token_cost, mandatory, time.time(), policy_id))
    return identifier


def record_memory_outcome(store, run_id, utility_outcome):
    """The legacy numeric outcome describes the pipeline only, never a human decision."""
    if not math.isfinite(utility_outcome):
        raise ValueError("Expected finite memory outcome")
    with store.connect() as db:
        return db.execute("UPDATE memory_exposures SET utility_outcome=?,pipeline_passed=? "
                          "WHERE run=? AND utility_outcome IS NULL",
                          (utility_outcome, utility_outcome if utility_outcome in (0, 1) else None, run_id)).rowcount


def record_memory_feedback(db, project, run_id, outcome):
    """Stamp each observation once, in the transaction recording its source decision."""
    column = {"adopted": "adopted_at", "rejected": "rejected_at", "rework": "rework_at",
              "regressed": "regressed_at", "reverted": "reverted_at"}[outcome]
    return db.execute(f"UPDATE memory_exposures SET {column}=? WHERE project=? AND run=? AND {column} IS NULL",
                      (time.time(), project, run_id)).rowcount


MEMORY_MIN_EFFECTIVE = 20
MEMORY_MIN_PER_ARM = 5
MEMORY_SHRINKAGE = 5.


def _memory_effect(item_id, rows, *, diagnostic=False):
    """Self-normalized IPW and Kish effective sizes for the two assignment arms."""
    weight, total, squares, counts = [0., 0.], [0., 0.], [0., 0.], [0, 0]
    pending = 0
    for row in rows:
        arm, p, y = row["selected"], row["assignment_prob"], row["outcome"]
        if y is None:
            pending += 1
            continue
        w = 1 / (p if arm else 1 - p)
        weight[arm] += w
        total[arm] += w * y
        squares[arm] += w * w
        counts[arm] += 1
    identified = all(weight)
    effect = total[1] / weight[1] - total[0] / weight[0] if identified else None
    n = sum(weight) ** 2 / sum(squares) if identified else 0.
    arms = [w * w / s if s else 0. for w, s in zip(weight, squares)]
    eligible = not diagnostic and n >= MEMORY_MIN_EFFECTIVE and min(arms) >= MEMORY_MIN_PER_ARM
    status = "diagnostic" if diagnostic else "eligible" if eligible else "insufficient_samples"
    return {"item_id": item_id, "utility": effect if eligible or diagnostic else None,
            "n": n, "kept_n": arms[1], "dropped_n": arms[0], "sample_count": sum(counts),
            "kept": counts[1], "dropped": counts[0], "pending": pending, "identified": identified,
            "eligible": eligible, "status": status}


def memory_utilities(store, project, item_ids=None):
    """Use one assignment per task. A passing candidate stays pending until reviewed."""
    from itertools import groupby
    if item_ids is not None and not item_ids:
        return {}
    args = [project]
    scope = ""
    if item_ids is not None:
        scope = " AND e.item_id IN (SELECT value FROM json_each(?))"
        args.append(encode(item_ids))
    rows = store.stream(
        "WITH assigned AS (SELECT e.item_id,e.task,e.selected,e.assignment_prob,e.pipeline_passed,r.ended,"
        "e.reverted_at,e.regressed_at,e.rejected_at,e.rework_at,e.adopted_at,"
        "row_number() OVER (PARTITION BY e.item_id,e.task ORDER BY e.created,e.id) AS attempt "
        "FROM memory_exposures e JOIN runs r ON r.id=e.run AND r.task=e.task AND r.project=e.project "
        "JOIN tasks t ON t.id=e.task AND t.project=e.project "
        "JOIN project_knowledge k ON k.id=e.item_id AND k.project=e.project "
        "WHERE e.project=? AND e.policy_id IS NOT NULL AND e.mandatory=0 AND e.exposed=e.selected "
        "AND e.assignment_prob>0 AND e.assignment_prob<1 AND t.source IN ('goal','issue','inspection','rollback') "
        "AND k.status='confirmed' AND k.kind<>'maintenance_rule' AND k.risk_level NOT IN ('high','critical')"
        + scope + ") SELECT item_id,selected,assignment_prob,CASE "
        "WHEN ended IS NULL OR pipeline_passed IS NULL THEN NULL "
        "WHEN pipeline_passed=0 OR reverted_at IS NOT NULL OR regressed_at IS NOT NULL "
        "OR rejected_at IS NOT NULL OR rework_at IS NOT NULL THEN 0 "
        "WHEN adopted_at IS NOT NULL THEN 1 END AS outcome "
        "FROM assigned WHERE attempt=1 ORDER BY item_id,task", args)
    return {key: _memory_effect(key, values) for key, values in groupby(rows, lambda r: r["item_id"])}


def estimate_memory_utility(store, project, item_id, *, diagnostic=False):
    if diagnostic:
        # Explicit offline inspection of the original pipeline metric, including legacy rows.
        rows = store.stream("SELECT selected,assignment_prob,utility_outcome AS outcome FROM memory_exposures "
                            "WHERE project=? AND item_id=? AND mandatory=0 AND utility_outcome IS NOT NULL "
                            "AND assignment_prob>0 AND assignment_prob<1", (project, item_id))
        return _memory_effect(item_id, rows, diagnostic=True)
    return memory_utilities(store, project, [item_id]).get(item_id) or _memory_effect(item_id, ())


def rank_memories_by_utility(items, *, lambda_u=0.5, kappa=MEMORY_SHRINKAGE, mu=0.001):
    """Preserve mandatory priority and all unqualified slots, including relevance ties."""
    if kappa < 0:
        raise ValueError("Invalid shrinkage")
    ranked = sorted(items, key=lambda item: (not _mandatory(item), -item.get("relevance", 0)))
    slots = []
    for index, item in enumerate(ranked):
        score = item.get("relevance", 0)
        n = item.get("n", 0)
        if (not _mandatory(item) and item.get("eligible") and item.get("utility") is not None
                and n >= MEMORY_MIN_EFFECTIVE
                and min(item.get("kept_n", 0), item.get("dropped_n", 0)) >= MEMORY_MIN_PER_ARM):
            score += lambda_u * n / (n + kappa) * item["utility"] - mu * item.get("token_cost", 0)
            slots.append(index)
        ranked[index] = {**item, "score": score}
    ordered = sorted((ranked[i] for i in slots), key=lambda row: -row["score"])
    for i, row in zip(slots, ordered):
        ranked[i] = row
    return ranked
