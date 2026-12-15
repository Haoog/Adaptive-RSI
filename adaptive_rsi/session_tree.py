"""Conversation branches are immutable paths. Switching one never touches files."""
from dataclasses import dataclass
import json
import re
import time
from types import MappingProxyType
import uuid

from .config import fingerprint


@dataclass(frozen=True, init=False)
class ExtensionManifest:
    name: str
    version: str
    _schema: str
    permissions: tuple
    timeout_seconds: int
    digest: str

    def __init__(self, name, version, input_schema, permissions, timeout_seconds, digest):
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][\w.-]{0,63}", name)
                or not isinstance(version, str) or not re.fullmatch(r"[\w.+-]{1,64}", version)
                or not isinstance(input_schema, dict) or input_schema.get("type") != "object"
                or not isinstance(input_schema.get("properties", {}), dict)
                or not isinstance(permissions, (list, tuple)) or not all(isinstance(p, str) for p in permissions)
                or type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 60):
            raise ValueError("Invalid extension manifest")
        properties = input_schema.get("properties", {})
        required = input_schema.get("required", [])
        if (not isinstance(required, list) or not all(isinstance(k, str) and k in properties for k in required)
                or not all(isinstance(k, str) and isinstance(v, dict) for k, v in properties.items())
                or any(not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", p) for p in permissions)
                or len(set(permissions)) != len(permissions)):
            raise ValueError("Invalid extension schema or permissions")
        values = dict(name=name, version=version, input_schema=input_schema,
                      permissions=tuple(permissions), timeout_seconds=timeout_seconds)
        if digest != fingerprint(values):
            raise ValueError("Manifest digest mismatch")
        schema = json.dumps(values.pop("input_schema"), sort_keys=True, allow_nan=False)
        if len(schema) > 65536:
            raise ValueError("Extension schema too large")
        for key, value in dict(values, _schema=schema, digest=digest).items():
            object.__setattr__(self, key, value)

    @property
    def input_schema(self):
        return json.loads(self._schema)


class ExtensionRegistry:
    def __init__(self, allowed=()):
        self.allowed = frozenset(allowed)
        self._current = {}

    def install(self, manifest):
        if not isinstance(manifest, ExtensionManifest):
            raise ValueError("Expected a validated manifest")
        prior = self._current.get(manifest.name)
        if not set(manifest.permissions) <= (set(prior.permissions) if prior else self.allowed):
            raise PermissionError("Extension cannot raise permissions")
        if prior and prior.version == manifest.version and prior.digest != manifest.digest:
            raise ValueError("Version already pinned")
        self._current[manifest.name] = manifest

    def snapshot(self):
        return MappingProxyType(self._current.copy())


@dataclass(frozen=True)
class Entry:
    id: str
    parent_id: object
    branch_id: str
    role: str
    kind: str
    payload_ref: str
    token_estimate: int
    digest: str

    @property
    def payload(self):
        return json.loads(self.payload_ref)


def _summary(entries):
    files, rejected, refs, sources = [], [], [], []
    for entry in entries:
        sources.append(entry.id)
        data = entry.payload
        if not isinstance(data, dict):
            if entry.kind == "rejected":
                rejected.append(data)
            continue
        files.extend(data.get("changed_files", []))
        rejected.extend(data.get("rejected", []))
        refs.extend(data.get("evidence_refs", []))
        if data.get("artifact"):
            refs.append(data["artifact"])
        if data.get("written"):
            files.append(data["written"])
        if entry.kind == "rejected":
            rejected.append(data.get("reason", data))
        if entry.kind == "tool_call" and data.get("name") in ("write_file", "replace_text"):
            path = data.get("arguments", {}).get("path")
            if path:
                files.append(path)
    return {"sources": sources, "changed_files": list(dict.fromkeys(files)),
            "rejected": rejected, "evidence_refs": list(dict.fromkeys(refs))}


class SessionTree:
    def __init__(self, store=None, run=None, *, branch="main", extensions=None):
        self.store, self.run = store, run or uuid.uuid4().hex
        self.extensions = extensions.snapshot() if extensions else MappingProxyType({})
        self.entries, self.leaves = {}, {"main": None}
        self.active = branch
        if store:
            for row in store.query("SELECT * FROM session_entries WHERE run=? ORDER BY rowid", (self.run,)):
                entry = Entry(**{key: row[key] for key in Entry.__dataclass_fields__})
                if fingerprint(entry.payload) != entry.digest or entry.parent_id and entry.parent_id not in self.entries:
                    raise ValueError("Damaged session path")
                self.entries[entry.id] = entry
                self.leaves[entry.branch_id] = entry.id
        self.leaves.setdefault(branch, None)

    def append(self, kind, payload, *, role="user"):
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        entry = Entry(uuid.uuid4().hex, self.leaves[self.active], self.active, role, kind, raw,
                      (len(raw.encode()) + 3) // 4, fingerprint(payload))
        if self.store:
            self.store.execute("INSERT INTO session_entries VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (entry.id, self.run, role, entry.parent_id, self.active, kind, raw,
                                entry.token_estimate, entry.digest, time.time()))
        self.entries[entry.id] = entry
        self.leaves[self.active] = entry.id
        return entry

    def build_context(self, branch=None):
        node = self.leaves[branch or self.active]
        path = []
        while node:
            entry = self.entries[node]
            if entry.kind != "fork":
                path.append(entry)
            node = entry.parent_id
        return list(reversed(path))

    def fork_branch(self, name=None, *, from_id=None):
        name = name or uuid.uuid4().hex
        if name in self.leaves or from_id and from_id not in self.entries:
            raise ValueError("Invalid branch")
        parent = from_id or self.leaves[self.active]
        if parent:
            # A fork after only the first result of a parallel turn would leave
            # the other calls unmatched in the destination protocol history.
            pending = set()
            cursor = parent
            batch = []
            while cursor and self.entries[cursor].kind in ("tool_call", "tool_result"):
                item = self.entries[cursor]
                batch.append(item)
                cursor = item.parent_id
            for item in reversed(batch):
                key = item.payload.get("call_id")
                if item.kind == "tool_call":
                    pending.add(key)
                else:
                    pending.discard(key)
            if pending:
                raise ValueError("Cannot split an unfinished tool exchange")
        self.leaves[name] = parent
        self.active = name
        self.append("fork", {}, role="system")
        return name

    def switch_branch(self, name):
        before, after = self.build_context(), self.build_context(name)
        common = 0
        for a, b in zip(before, after):
            if a.id != b.id:
                break
            common += 1
        delta = _summary(before[common:])
        self.active = name
        return delta

    def compact_branch(self, token_budget, keep_recent=2):
        """Project a shorter path. Collapse complete exchanges only, never splicing a batch."""
        path = self.build_context()
        if sum(e.token_estimate for e in path) < token_budget * 0.7:
            return path
        pairs, pending, group = [], set(), []
        for entry in path:
            if entry.kind not in ("tool_call", "tool_result"):
                pending.clear()
                group = []
                continue
            data = entry.payload
            key = data.get("call_id") if isinstance(data, dict) else None
            if not isinstance(key, str) or not key or (entry.kind == "tool_call") == (key in pending):
                return path
            group.append(entry)
            if entry.kind == "tool_call":
                pending.add(key)
            else:
                pending.remove(key)
                if not pending:
                    pairs.append(group)
                    group = []
        removed = []
        for pair in pairs[:max(0, len(pairs) - max(1, keep_recent))]:
            if any(e.payload.get(k) for e in pair for k in ("error", "unresolved", "approval", "pinned")):
                continue
            removed.extend(pair)
        if not removed:
            return path
        data = _summary(removed)
        raw = json.dumps(data, ensure_ascii=False)
        summary = Entry("summary-" + fingerprint(data), removed[0].parent_id, self.active, "system",
                        "summary", raw, (len(raw.encode()) + 3) // 4, fingerprint(data))
        if summary.token_estimate >= sum(e.token_estimate for e in removed):
            return path
        omit = set(data["sources"])
        return [summary if e == removed[0] else e for e in path if e == removed[0] or e.id not in omit]
