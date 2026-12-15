"""Host-owned hooks. Policy can veto a call, never substitute arguments or tools."""
import hashlib
import json
import math
import threading


class PreToolUse:
    ORDER = ("scope", "permissions", "budget", "approval")

    def __init__(self, *, timeout_seconds=1, **checks):
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 60:
            raise ValueError("Invalid policy timeout")
        self.timeout = timeout_seconds
        self.checks = checks

    def __call__(self):
        done = threading.Event()
        allowed = []
        def evaluate():
            try:
                for key in self.ORDER:
                    if self.checks[key]() is not True:
                        return
                    allowed.append(key)
            except Exception:
                return
            finally:
                done.set()

        # Only pure, trusted predicates run here. The tool always runs on the caller.
        threading.Thread(target=evaluate, daemon=True, name="rsi-tool-policy").start()
        if not done.wait(self.timeout) or len(allowed) != len(self.ORDER):
            raise PermissionError("Tool policy unavailable or denied")


class PostToolUse:
    def __init__(self, emit):
        self.emit = emit
        self.gap = False
        self.seen = set()
        self.lock = threading.Lock()

    def __call__(self, call_id, tool, status, seconds, output=None, *, identity=None, partial_results=None):
        from .tool_artifacts import artifact_reference
        digest = hashlib.sha256(json.dumps(call_id).encode()).hexdigest()
        with self.lock:
            if digest in self.seen:
                return False
            self.seen.add(digest)
        try:
            raw = json.dumps(output, sort_keys=True).encode()
            pulse = {"tool_call_hash": digest, "tool": tool, "state": status, "seconds": seconds,
                     "output_bytes": len(raw), "output_ref": artifact_reference(output) or
                     "sha256:" + hashlib.sha256(raw).hexdigest(),
                     "truncated": isinstance(output, dict) and output.get("truncated") is True}
            if identity:
                pulse.update({k: identity[k] for k in ("invocation", "arguments_hash", "tool_call_hash")})
            if partial_results is not None:
                pulse["partial_results"] = partial_results
            self.emit(pulse)
        except Exception:
            self.gap = True
        return True


class Stop:
    def __call__(self, result, schema, *, required=(), evidence=(), pending=()):
        from .agent import validate_output
        validate_output(result, schema)
        if pending or not set(required).issubset(evidence):
            raise RuntimeError("Missing evidence or unsettled tool effects")
        return result
