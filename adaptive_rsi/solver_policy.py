"""Discrete, single-coordinate solver experiments. Host authority is never a coordinate."""
from dataclasses import asdict, dataclass, replace
import json
import re
from types import MappingProxyType

from .config import fingerprint
from .store import decode_object, encode


IMMUTABLE_BOUNDARIES = frozenset({"permissions", "judges", "budgets", "guardrails", "acceptance_seal"})
_SERIALIZED_CHOICES = MappingProxyType({
    "retrieval_weights": ("balanced", "bm25_heavy", "graph_heavy", "cochange_boost"),
    "graph_hops": (1, 2),
    "context_budget": (16, 24, 32),
    "localization_mode": ("traceback_only", "graph_2hop", "ochiai_hybrid"),
    "hypothesis_limit": (1, 2),
    "memory_drop_prob": (0., .15, .30),
    "diagnostic_mode": ("l0_only", "l0_l1", "l0_l1_l2"),
    "retry_policy": ("fast_local", "structured_failure", "dual_hypothesis"),
    "review_mode": ("standard", "cross_model_counterexample"),
    "route_policy_id": ("default", "cost_first", "quality_first"),
})


# Legacy fields remain readable, including in archived experiments. Only the
# coordinates consumed by the production pipeline can be searched or activated.
ACTIVE_MUTABLE_FIELDS = frozenset({"retrieval_weights", "graph_hops", "context_budget",
                                   "hypothesis_limit", "review_mode", "memory_drop_prob"})
POLICY_SPACE = MappingProxyType({k: v for k, v in _SERIALIZED_CHOICES.items() if k in ACTIVE_MUTABLE_FIELDS})


def _check_field(field, *, mutable=False):
    if field in IMMUTABLE_BOUNDARIES:
        raise ValueError("Immutable solver boundary: " + field)
    if field not in _SERIALIZED_CHOICES and field != "guidance_ids":
        raise ValueError("Unknown solver field: " + str(field))
    if mutable and field not in ACTIVE_MUTABLE_FIELDS:
        raise ValueError("No production consumer for solver field: " + field)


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
    memory_drop_prob: float = 0.

    def __post_init__(self):
        for field, choices in _SERIALIZED_CHOICES.items():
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
    """The legacy guidance argument confers no production authority."""
    if field is not None:
        _check_field(field, mutable=True)
    result = []
    for key, choices in POLICY_SPACE.items():
        if field is None or key == field:
            index = choices.index(getattr(policy, key))
            for position in (index - 1, index + 1):
                if 0 <= position < len(choices):
                    result.append(replace(policy, **{key: choices[position]}))
    return result


def mutate_policy(policy, field, value, *, verified_guidance_ids=()):
    _check_field(field, mutable=True)
    candidate = replace(policy, **{field: value})
    if candidate not in adjacent_mutations(policy, field):
        raise ValueError("Expected one adjacent solver change")
    return candidate


def validate_solver_candidate(parent, candidate, *, verified_guidance_ids=()):
    if not isinstance(candidate, SolverPolicy):
        candidate = SolverPolicy.from_dict(candidate)
    changes = [key for key in vars(parent) if getattr(parent, key) != getattr(candidate, key)]
    if len(changes) != 1:
        raise ValueError("A solver candidate must change exactly one field")
    key = changes[0]
    return mutate_policy(parent, key, getattr(candidate, key))


def validate_archived_solver(db, row):
    """Recheck even historical/generic archive rows at the production boundary."""
    parent = SolverPolicy()
    if row["parent_id"]:
        base = db.execute("SELECT diff_json FROM pareto_policies WHERE project=? AND kind='solver' AND id=? "
                          "AND compat_digest=?", (row["project"], row["parent_id"], row["compat_digest"])).fetchone()
        if not base:
            raise ValueError("Incompatible solver parent")
        parent = SolverPolicy.from_json(base["diff_json"])
    candidate = SolverPolicy.from_json(row["diff_json"])
    defaults = SolverPolicy()
    for key in vars(candidate).keys() - ACTIVE_MUTABLE_FIELDS:
        if getattr(candidate, key) != getattr(defaults, key):
            raise ValueError("No production consumer for solver field: " + key)
    return validate_solver_candidate(parent, candidate)


def authorized_solver(db, row):
    auth = decode_object(row["promotion_auth_json"])
    human = auth.get("human")
    if (auth.get("independent") is not True or not isinstance(human, str)
            or not human.startswith("human:") or not human[6:].strip()):
        return None
    try:
        policy = validate_archived_solver(db, row)
    except (TypeError, ValueError):
        return None
    if "policy_fingerprint" in auth and auth["policy_fingerprint"] != policy_fingerprint(policy):
        return None
    return policy


def active_solver_policy(store, project, compat_digest, *, run_id=None):
    """Resolve once per ordinary run, serializing the snapshot with promotion and rollback."""
    with store.connect() as db:
        if run_id:
            db.execute("BEGIN IMMEDIATE")
            key = "run-solver:" + run_id
            prior = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if prior:
                frozen = decode_object(prior["value"])
                if frozen.get("project") != project or frozen.get("compat_digest") != compat_digest:
                    raise ValueError("Solver snapshot does not match the run")
                policy = SolverPolicy.from_dict(frozen.get("policy"))
                if policy_fingerprint(policy) != frozen.get("fingerprint"):
                    raise ValueError("Solver snapshot fingerprint mismatch")
                return policy
        rows = db.execute("SELECT * FROM pareto_policies WHERE project=? AND kind='solver' AND compat_digest=? "
                          "AND frontier_status='stable' LIMIT 2", (project, compat_digest)).fetchall()
        # Older archives could have separate stable versions per evaluation family.
        # Ambiguous production authority fails closed until the next explicit approval.
        row = rows[0] if len(rows) == 1 else None
        policy = authorized_solver(db, row) if row else None
        if policy is None:
            row, policy = None, SolverPolicy()
        if run_id:
            snapshot = {"project": project, "compat_digest": compat_digest, "id": row["id"] if row else None,
                        "parent_id": row["parent_id"] if row else None,
                        "rollback_parent": row["rollback_parent"] if row else None,
                        "policy": policy.to_dict(), "fingerprint": policy_fingerprint(policy)}
            db.execute("INSERT INTO settings VALUES (?,?)", (key, encode(snapshot)))
        return policy
