"""Project-scoped policy archive. Evaluation, promotion and rollback are separate operations."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import math
import time

from .config import fingerprint
from .store import decode_object, encode


DIRECTIONS = {"quality": 1, "cost": -1, "latency": -1, "quietness": 1}
VETO = ("safety_regression", "permission_regression", "contract_regression", "missed_alerts",
        "suppressed_approval", "suppressed_alert", "missed_approvals", "hard_regressions",
        "missed_required_alert", "suppressed_required_approval", "suppressed_required_alert", "false_negatives")


@dataclass(frozen=True)
class PolicyVersion:
    id: str
    project: str
    kind: str
    diff: dict
    task_families: tuple
    compat_digest: str
    metrics: dict
    parent_id: str = None

    @property
    def cohort(self):
        return self.project, tuple(sorted(set(self.task_families))), self.compat_digest


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _percentile(values, p):
    return sorted(values)[math.ceil(len(values) * p) - 1] if values and all(map(_number, values)) else None


def policy_metrics(assignments):
    """One row per assigned task. calls includes every attempt, retry and child call."""
    rows = list(assignments)
    families = defaultdict(list)
    costs, tokens, latency, interruptions = [], [], [], []
    veto = set()
    for row in rows:
        if not row.get("family"):
            raise ValueError("Frozen assignment family required")
        passed = False if row.get("timeout") else row.get("passed")
        families[row["family"]].append((passed, row.get("baseline_passed")))
        calls = row.get("calls") or []
        for key, values in (("cost_usd", costs), ("tokens", tokens)):
            items = [c.get(key) for c in calls]
            values.append(sum(items) if items and all(map(_number, items)) else None)
        latency.append(row.get("latency"))
        interruptions.append(row.get("invalid_interruptions"))
        veto.update(key for key in VETO if row.get(key))
    wins = losses = passed = unknown = 0
    for pairs in families.values():
        wins += all(a is True and b is False for a, b in pairs)
        losses += any(a is False and b is True for a, b in pairs)
        passed += all(a is True for a, _ in pairs)
        unknown += any(type(a) is not bool or type(b) is not bool for a, b in pairs)
    n, count = len(families), len(rows)
    rate = 100 * sum(interruptions) / count if count and all(map(_number, interruptions)) else None
    return {"assignment_digest": fingerprint(Counter(r["family"] for r in rows)),
            "samples": n, "assigned": count, "quality": passed / n if n else None,
            "consistent_wins": wins, "losses": losses, "inconclusive_rate": unknown / n if n else None,
            "delayed_regressions": sum(r.get("delayed_regression") is True for r in rows),
            "cost": sum(costs) / count if count and None not in costs else None,
            "tokens": sum(tokens) if count and None not in tokens else None,
            "price_coverage": sum(v is not None for v in costs) / count if count else None,
            "latency_p50": _percentile(latency, .5), "latency": _percentile(latency, .95),
            "invalid_per_100": rate, "quietness": 1 / (1 + rate) if rate is not None else None,
            "hard_regressions": sorted(veto)}


def _bounds(metrics, name):
    point = metrics.get(name)
    intervals = metrics.get("intervals", {})
    if not isinstance(intervals, dict):
        return None
    interval = intervals.get(name, (point, point))
    if not isinstance(interval, (list, tuple)) or len(interval) != 2 or not _number(point):
        return None
    low, high = interval
    if not _number(low) or not _number(high) or not low <= point <= high:
        return None
    if name in ("quality", "quietness") and high > 1:
        return None
    return (low, high) if DIRECTIONS[name] == 1 else (-high, -low)


def evaluate_frontier(policies, epsilon=0.01, *, min_samples=5):
    """Absolute tolerances in native units. Compare worst vs best endpoints, per stratum."""
    eps = {k: epsilon.get(k, 0) if isinstance(epsilon, dict) else epsilon for k in DIRECTIONS}
    if not all(map(_number, eps.values())) or type(min_samples) is not int or min_samples < 1:
        raise ValueError("Invalid frontier threshold")
    status, groups = {}, defaultdict(dict)
    for policy in policies:
        if policy.id in status:
            raise ValueError("Duplicate version")
        m = policy.metrics
        if any(m.get(k) for k in VETO):
            status[policy.id] = "rejected"
            continue
        bounds = {k: _bounds(m, k) for k in DIRECTIONS}
        status[policy.id] = "pending_evidence"
        if (not all(policy.cohort) or type(m.get("samples")) is not int or m["samples"] < min_samples
                or not _number(m.get("price_coverage")) or m["price_coverage"] != 1
                or m.get("inconclusive_rate", 0) or not all(bounds.values())):
            continue
        groups[policy.cohort, m.get("assignment_digest")][policy.id] = bounds
    for cohort in groups.values():
        for key, current in cohort.items():
            uncertain = False
            for other, rival in cohort.items():
                if other == key:
                    continue
                worst = {k: rival[k][0] - current[k][1] for k in DIRECTIONS}
                best = {k: rival[k][1] - current[k][0] for k in DIRECTIONS}
                if all(worst[k] >= -eps[k] for k in DIRECTIONS) and any(worst[k] > eps[k] for k in DIRECTIONS):
                    status[key] = "dominated"
                    break
                if all(best[k] >= -eps[k] for k in DIRECTIONS) and any(best[k] > eps[k] for k in DIRECTIONS):
                    uncertain = True
            else:
                status[key] = "pending_evidence" if uncertain else "frontier"
    return status


def select_parents(policies, statuses, stable, limit=3):
    """Seed with the stable policy, then cover sparse regions and distinct approaches."""
    by_id = {p.id: p for p in policies}
    root = by_id[stable]
    if statuses.get(stable) == "rejected" or limit < 1:
        raise ValueError("Invalid stable parent")
    chosen = [root]
    pool = [p for p in by_id.values() if p.cohort == root.cohort and p.id != stable
            and statuses.get(p.id) == "frontier"]

    def score(p):
        distances = [sum(abs(p.metrics[k] - q.metrics[k]) / max(1, p.metrics[k], q.metrics[k])
                         for k in DIRECTIONS) for q in chosen]
        novel = all(p.kind != q.kind for q in chosen)
        return (len(chosen) > 1 and novel, min(distances), p.id)

    while pool and len(chosen) < limit:
        chosen.append(max(pool, key=score))
        pool.remove(chosen[-1])
    return [p.id for p in chosen]


def _version(row):
    return PolicyVersion(row["id"], row["project"], row["kind"], json.loads(row["diff_json"]),
                         tuple(json.loads(row["task_families_json"])), row["compat_digest"],
                         json.loads(row["metrics_json"]), row["parent_id"])


def archive_policy(store, policy, *, epsilon=0.01):
    """Add an immutable evaluation and reclassify unpromoted peers under the same lock."""
    project, families, digest = policy.cohort
    if not policy.id or policy.parent_id == policy.id or not all(families):
        raise ValueError("Invalid policy lineage")
    now = time.time()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO pareto_policies VALUES (?,?,?,?,?,?,?,?,'pending_evidence',NULL,NULL,?,?)",
                   (policy.id, project, policy.parent_id, policy.kind, encode(policy.diff), encode(families),
                    digest, json.dumps(policy.metrics, allow_nan=False), now, now))
        rows = db.execute("SELECT * FROM pareto_policies WHERE project=? AND task_families_json=? AND compat_digest=? "
                          "AND frontier_status NOT IN ('retired','rejected')", (project, encode(families), digest))
        statuses = evaluate_frontier([_version(r) for r in rows], epsilon)
        for key, status in statuses.items():
            db.execute("UPDATE pareto_policies SET frontier_status=?,updated=? WHERE id=? "
                       "AND frontier_status NOT IN ('stable',?)", (status, now, key, status))
        return statuses[policy.id]


def authorize_policy(store, project, identifier, *, human=None, independent=False):
    """Host-only approval of an evaluated version. Never consult legacy auto_promote."""
    if independent is not True or not isinstance(human, str) or not human.startswith("human:") or not human[6:].strip():
        raise PermissionError("Independent human authorization required")
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM pareto_policies WHERE project=? AND id=? AND frontier_status='frontier'",
                         (project, identifier)).fetchone()
        if not row or evaluate_frontier([_version(row)])[identifier] != "frontier":
            raise ValueError("Only an evidenced frontier policy can be authorized")
        old = db.execute("SELECT id FROM pareto_policies WHERE project=? AND compat_digest=? AND task_families_json=? "
                         "AND kind=? AND frontier_status='stable'",
                         (project, row["compat_digest"], row["task_families_json"], row["kind"])).fetchone()
        now = time.time()
        if old:
            db.execute("UPDATE pareto_policies SET frontier_status='retired',updated=? WHERE id=?", (now, old["id"]))
        db.execute("UPDATE pareto_policies SET frontier_status='stable',promotion_auth_json=?,rollback_parent=?,"
                   "updated=? WHERE id=?", (encode({"human": human, "independent": True, "at": now}),
                                            old["id"] if old else None, now, identifier))


def rollback_policy(store, project, identifier, *, hard_regression):
    if not hard_regression:
        raise ValueError("A hard regression is required")
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        return _rollback(db, project, identifier, hard_regression)


def _rollback(db, project, identifier, hard_regression):
    row = db.execute("SELECT * FROM pareto_policies WHERE id=? AND project=? AND frontier_status='stable'",
                     (identifier, project)).fetchone()
    if not row:
        raise ValueError("No active policy")
    now = time.time()
    metrics = {**decode_object(row["metrics_json"]), "hard_regressions": [hard_regression]}
    db.execute("UPDATE pareto_policies SET frontier_status='rejected',metrics_json=?,updated=? WHERE id=?",
               (encode(metrics), now, identifier))
    restored = db.execute("UPDATE pareto_policies SET frontier_status='stable',updated=? WHERE id=? AND project=? "
                          "AND kind=? AND compat_digest=? AND task_families_json=? AND frontier_status='retired' "
                          "AND promotion_auth_json IS NOT NULL", (now, row["rollback_parent"], project,
                          row["kind"], row["compat_digest"], row["task_families_json"])).rowcount
    return row["rollback_parent"] if restored else None


def ledgers(store, project):
    """Text votes, real paired families and adjudicated enforcement have different denominators."""
    shadow = {"win": 0, "loss": 0, "tie": 0, "pending": 0}
    for row in store.stream("SELECT verdict_json FROM shadow_observations WHERE project=?", (project,)):
        outcome = decode_object(row["verdict_json"]).get("outcome")
        shadow[outcome if outcome in ("win", "loss", "tie") else "pending"] += 1
    evolution = {"win": 0, "loss": 0, "tie": 0, "inconclusive": 0}
    for row in store.stream("SELECT json_extract(evidence,'$.win_rate.cohorts') AS cohorts FROM candidates "
                            "WHERE project=? AND json_valid(evidence) AND status NOT IN ('reserved','evaluating')",
                            (project,)):
        for cohort in decode_object(row["cohorts"]).values():
            if isinstance(cohort, dict) and cohort.get("source") == "real":
                outcome = cohort.get("outcome")
                evolution[outcome if outcome in ("win", "loss", "tie") else "inconclusive"] += 1
    guards = store.one("SELECT count(*) AS prevented FROM knowledge_events WHERE project=? "
                       "AND kind='prevented_regression'", (project,))
    return {"shadow": shadow, "evolution": evolution, "guardrails": guards}
