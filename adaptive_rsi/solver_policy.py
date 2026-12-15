"""Discrete, single-coordinate solver experiments. Host authority is never a coordinate."""
from dataclasses import asdict, dataclass, replace
import json
import re
from types import MappingProxyType

from .config import fingerprint


IMMUTABLE_BOUNDARIES = frozenset({"permissions", "judges", "budgets", "guardrails", "acceptance_seal"})
POLICY_SPACE = MappingProxyType({
    "retrieval_weights": ("balanced", "bm25_heavy", "graph_heavy", "cochange_boost"),
    "graph_hops": (1, 2),
    "context_budget": (16, 24, 32),
    "localization_mode": ("traceback_only", "graph_2hop", "ochiai_hybrid"),
    "hypothesis_limit": (1, 2),
    "diagnostic_mode": ("l0_only", "l0_l1", "l0_l1_l2"),
    "retry_policy": ("fast_local", "structured_failure", "dual_hypothesis"),
    "review_mode": ("standard", "cross_model_counterexample"),
    "route_policy_id": ("default", "cost_first", "quality_first"),
})


def _check_field(field):
    if field in IMMUTABLE_BOUNDARIES:
        raise ValueError("Immutable solver boundary: " + field)
    if field not in POLICY_SPACE and field != "guidance_ids":
        raise ValueError("Unknown solver field: " + str(field))


@dataclass(frozen=True)
class SolverPolicy:
    retrieval_weights: str = "balanced"
    graph_hops: int = 1
    context_budget: int = 24
    localization_mode: str = "graph_2hop"
    hypothesis_limit: int = 1
    diagnostic_mode: str = "l0_l1"
    retry_policy: str = "structured_failure"
    review_mode: str = "standard"
    route_policy_id: str = "default"
    guidance_ids: tuple[str, ...] = ()

    def __post_init__(self):
        for field, choices in POLICY_SPACE.items():
            value = getattr(self, field)
            if type(value) is not type(choices[0]) or value not in choices:
                raise ValueError("Invalid solver field: " + field)
        ids = self.guidance_ids
        if (type(ids) is not tuple or len(ids) > 8
                or any(not isinstance(i, str) or not re.fullmatch(r"[\w.:-]{1,128}", i) for i in ids)
                or len(ids) != len(set(ids))):
            raise ValueError("Expected at most eight unique guidance IDs")

    def to_dict(self):
        return {**asdict(self), "guidance_ids": list(self.guidance_ids)}

    def to_json(self):
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("Expected solver policy object")
        for field in data:
            _check_field(field)
        if isinstance(data.get("guidance_ids"), list):
            data = {**data, "guidance_ids": tuple(data["guidance_ids"])}
        return cls(**data)

    @classmethod
    def from_json(cls, raw):
        def unique(pairs):
            if len(pairs) != len(dict(pairs)):
                raise ValueError("Duplicate solver field")
            return dict(pairs)
        return cls.from_dict(json.loads(raw, object_pairs_hook=unique))


def policy_fingerprint(policy):
    return fingerprint(policy.to_dict())


def adjacent_mutations(policy, field=None, *, verified_guidance_ids=()):
    """Enumerate deletions and only additions from a host-supplied verified set."""
    if field is not None:
        _check_field(field)
    result = []
    for key, choices in POLICY_SPACE.items():
        if field is None or key == field:
            index = choices.index(getattr(policy, key))
            for position in (index - 1, index + 1):
                if 0 <= position < len(choices):
                    result.append(replace(policy, **{key: choices[position]}))
    if field in (None, "guidance_ids"):
        ids = policy.guidance_ids
        result.extend(replace(policy, guidance_ids=ids[:i] + ids[i + 1:]) for i in range(len(ids)))
        if len(ids) < 8:
            result.extend(replace(policy, guidance_ids=ids + (key,))
                          for key in sorted(set(verified_guidance_ids) - set(ids)))
    return result


def mutate_policy(policy, field, value, *, verified_guidance_ids=()):
    _check_field(field)
    if field == "guidance_ids" and isinstance(value, list):
        value = tuple(value)
    candidate = replace(policy, **{field: value})
    if candidate not in adjacent_mutations(policy, field, verified_guidance_ids=verified_guidance_ids):
        raise ValueError("Expected one adjacent change or verified guidance addition/removal")
    return candidate
