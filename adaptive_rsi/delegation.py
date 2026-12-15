"""Single-level, snapshot-only delegation. Budget units are reserved model calls."""
from dataclasses import dataclass
import json
import math
import threading
import time

from .process import Cancelled


SECTIONS = {"explorer": {"requirements", "files", "symbols"},
            "diagnostician": {"requirements", "logs", "tests"},
            "reviewer": {"requirements", "patch", "acceptance"}}
CAPABILITIES = {"explorer": {"read", "list", "search"}, "diagnostician": {"read", "search"},
                "reviewer": {"read"}}
_worker = threading.local()


@dataclass(frozen=True)
class Delegation:
    parent_run: str
    role: str
    snapshot: dict
    capabilities: tuple
    budget: int
    deadline: float

    def __post_init__(self):
        if self.role not in SECTIONS or not isinstance(self.snapshot, dict):
            raise ValueError("Invalid delegation role or snapshot")
        object.__setattr__(self, "capabilities", tuple(self.capabilities))
        object.__setattr__(self, "_frozen", _snapshot(self))


def _review_evidence(value):
    if isinstance(value, list):
        return [_review_evidence(item) for item in value]
    if isinstance(value, dict):
        return {key: _review_evidence(item) for key, item in value.items()
                if key in {"decision", "checks", "results", "evidence_refs", "hash", "baseline",
                           "candidate", "candidate_full", "name", "passed", "exit_code", "stdout",
                           "stderr", "error", "title", "body", "acceptance", "scope"}}
    return value


def _snapshot(task):
    """Use a positive list at the boundary. Reviewer sees only frozen evidence."""
    data = {k: task.snapshot[k] for k in SECTIONS[task.role] if k in task.snapshot}
    if task.role == "reviewer":
        if set(data) != SECTIONS["reviewer"] or not isinstance(data["patch"], str):
            raise ValueError("Reviewer needs frozen requirements, patch and acceptance")
        for key in ("requirements", "acceptance"):
            data[key] = _review_evidence(data[key])
    raw = json.dumps(data, allow_nan=False)
    if len(raw) > 2**20:
        raise ValueError("Snapshot too large")
    return raw


class DelegationRunner:
    max_depth = 1

    def __init__(self, parent_run, budget, transport, cancel=None):
        if type(budget) is not int or budget < 1:
            raise ValueError("Invalid delegation budget")
        self.parent_run, self.remaining, self.transport = parent_run, budget, transport
        self.signal = threading.Event()
        self._cancel = cancel or self.signal.is_set
        self._slots = threading.BoundedSemaphore(2)
        self._lock = threading.Lock()

    def cancel(self):
        self.signal.set()

    def run(self, task, *, depth=1):
        if type(depth) is not int or depth != self.max_depth or getattr(_worker, "child", False):
            raise PermissionError("Nested delegation denied")
        if (task.parent_run != self.parent_run or task.role not in SECTIONS
                or not set(task.capabilities) <= CAPABILITIES[task.role]):
            raise PermissionError("Invalid delegation or capabilities")
        if type(task.budget) is not int or task.budget <= 0 or not math.isfinite(task.deadline):
            raise ValueError("Invalid delegation limits")
        snapshot = json.loads(task._frozen)

        def cancelled():
            return self.signal.is_set() or self._cancel() or time.monotonic() >= task.deadline

        while not cancelled():
            if self._slots.acquire(timeout=0.025):
                break
        else:
            raise Cancelled("Delegation cancelled or expired")
        try:
            with self._lock:
                if task.budget > self.remaining:
                    raise ValueError("Shared delegation budget exhausted")
                self.remaining -= task.budget
            if cancelled():
                raise Cancelled("Delegation cancelled or expired")
            _worker.child = True
            result = self.transport(task.role, snapshot, tuple(task.capabilities), task.budget, cancelled)
            if cancelled():
                raise Cancelled("Delegation cancelled or expired")
            usage = result.get("usage")
            if type(usage) is not int or not 0 <= usage <= task.budget:
                raise ValueError("Invalid delegation usage")
            answer = {k: result.get(k) for k in ("conclusion", "evidence_refs", "uncertainties", "usage")}
            if (not isinstance(answer["conclusion"], str) or len(answer["conclusion"]) > 4096 or
                    any(not isinstance(answer[k], list) or len(answer[k]) > 32 or
                        not all(isinstance(s, str) and len(s) <= 512 for s in answer[k])
                        for k in ("evidence_refs", "uncertainties"))):
                raise ValueError("Invalid delegation response")
            with self._lock:
                self.remaining += task.budget - usage
            return answer
        finally:
            _worker.child = False
            self._slots.release()
