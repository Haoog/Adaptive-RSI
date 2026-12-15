"""Project-scoped policy archive. Evaluation, promotion and rollback are separate operations."""
from collections import defaultdict
from dataclasses import dataclass
import json
import math
import random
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
        return self.project, self.kind, tuple(sorted(set(self.task_families))), self.compat_digest


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _percentile(values, p):
    return sorted(values)[math.ceil(len(values) * p) - 1] if values and all(map(_number, values)) else None


def _assignment(row):
    # Keep duplicates and repetitions. Neither model outputs nor row order identify a sample.
    return {"family": row["family"], "task_id": row.get("task_id", row.get("case", row.get("id"))),
            "version": row.get("version", row.get("task_version")),
            "requirement": row.get("requirement_hash", row.get("task_hash")),
            "base": row.get("base_sha", row.get("base")),
            "checks": row.get("checks_hash", row.get("regression_hash", row.get("checks_digest", row.get("checks")))),
            "judge": row.get("hidden_judge_hash"), "repetition": row.get("repetition", row.get("repeat")),
            "split": row.get("split"), "source": row.get("source"), "frozen_case": row.get("frozen_case")}


def _family_intervals(families, observations):
    """Resample entire families to preserve within-task dependence and the p95 estimand."""
    if len(families) < 5:
        return {}
    blocks = [observations[key] for key in sorted(families)]
    if any(not all(_number(v) for v in row) for block in blocks for row in block):
        return {}
    draws = defaultdict(list)
    rng = random.Random(0)
    for _ in range(1000):
        sample = rng.choices(blocks, k=len(blocks))
        cost, latency, interruptions = zip(*(row for block in sample for row in block))
        draws["cost"].append(sum(cost) / len(cost))
        draws["latency"].append(_percentile(latency, .95))
        draws["quietness"].append(1 / (1 + 100 * sum(interruptions) / len(interruptions)))
    n = len(blocks)
    p = sum(all(a is True for a, _ in pairs) for pairs in families.values()) / n
    z = 1.959963984540054
    center = (p + z*z/(2*n)) / (1 + z*z/n)
    half = z * math.sqrt(p*(1-p)/n + z*z/(4*n*n)) / (1 + z*z/n)
    intervals = {"quality": [max(0, min(p, center-half)), min(1, max(p, center+half))]}
    for name, values in draws.items():
        intervals[name] = [_percentile(values, .025), _percentile(values, .975)]
    return intervals


def policy_metrics(assignments):
    """One row per assigned task. calls includes every attempt, retry and child call."""
    rows = list(assignments)
    families = defaultdict(list)
    observations = defaultdict(list)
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
        observations[row["family"]].append((costs[-1], latency[-1], interruptions[-1]))
        veto.update(key for key in VETO if row.get(key))
    wins = losses = passed = unknown = 0
    for pairs in families.values():
        wins += all(a is True and b is False for a, b in pairs)
        losses += any(a is False and b is True for a, b in pairs)
        passed += all(a is True for a, _ in pairs)
        unknown += any(type(a) is not bool or type(b) is not bool for a, b in pairs)
    n, count = len(families), len(rows)
    rate = 100 * sum(interruptions) / count if count and all(map(_number, interruptions)) else None
    identities = [_assignment(row) for row in rows]
    keys = sorted(map(encode, identities))
    complete = bool(rows) and len(set(keys)) == count and all(
        item["task_id"] and (item["version"] is not None or item["requirement"]) and item["base"] and item["checks"]
        and type(item["repetition"]) is int and item["repetition"] >= 0 for item in identities)
    return {"assignment_digest": fingerprint(keys),
            "gates_passed": all(row.get("gates_passed", True) for row in rows),
            "assignment_complete": complete, "intervals": _family_intervals(families, observations) if complete else {},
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
    interval = intervals.get(name)
    if isinstance(interval, dict):
        interval = (interval.get("low"), interval.get("high"))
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
        if (not all(policy.cohort) or m.get("assignment_complete") is False or m.get("gates_passed") is False
                or type(m.get("samples")) is not int or m["samples"] < min_samples
                or not _number(m.get("price_coverage")) or m["price_coverage"] != 1
                or m.get("inconclusive_rate", 0) or not all(bounds.values())):
            continue
        groups[policy.cohort, m.get("assignment_digest")][policy.id] = bounds
    for cohort in groups.values():
        for key, current in cohort.items():
            for other, rival in cohort.items():
                if other == key:
                    continue
                if (all(rival[k][0] >= current[k][1] for k in DIRECTIONS) and
                        any(rival[k][0] > current[k][1] + eps[k] for k in DIRECTIONS)):
                    status[key] = "dominated"
                    break
            else:
                status[key] = "frontier"
    return status


def select_parents(policies, statuses, stable, limit=3, *, epsilon=.01):
    """Seed with the stable policy, then cover sparse regions and distinct approaches."""
    by_id = {p.id: p for p in policies}
    root = by_id[stable]
    if statuses.get(stable) == "rejected" or limit < 1:
        raise ValueError("Invalid stable parent")
    chosen = [root]
    pool = [p for p in by_id.values() if p.cohort == root.cohort and p.id != stable
            and statuses.get(p.id) == "frontier"
            and p.metrics.get("assignment_digest") == root.metrics.get("assignment_digest")]
    # Simplicity breaks near ties during selection only. It cannot manufacture dominance.
    tolerances = {k: epsilon.get(k, 0) if isinstance(epsilon, dict) else epsilon for k in DIRECTIONS}
    pool.sort(key=lambda p: (len(encode(p.diff)), p.id))
    representatives = []
    for p in pool:
        if not any(all(abs(p.metrics[k] - q.metrics[k]) <= tolerances[k] for k in DIRECTIONS)
                   for q in representatives):
            representatives.append(p)
    pool = representatives

    def score(p):
        distances = [sum(abs(p.metrics[k] - q.metrics[k]) / max(1, p.metrics[k], q.metrics[k])
                         for k in DIRECTIONS) for q in chosen]
        return (min(distances), p.id)

    while pool and len(chosen) < limit:
        chosen.append(max(pool, key=score))
        pool.remove(chosen[-1])
    return [p.id for p in chosen]


def _version(row):
    return PolicyVersion(row["id"], row["project"], row["kind"], json.loads(row["diff_json"]),
                         tuple(json.loads(row["task_families_json"])), row["compat_digest"],
                         json.loads(row["metrics_json"]), row["parent_id"])


def _classify(db, project, kind, families, digest, epsilon=.01):
    rows = db.execute("SELECT * FROM pareto_policies WHERE project=? AND kind=? AND task_families_json=? "
                      "AND compat_digest=? AND frontier_status NOT IN ('retired','rejected')",
                      (project, kind, families, digest)).fetchall()
    statuses = evaluate_frontier([_version(r) for r in rows], epsilon)
    for row in rows:
        status = statuses[row["id"]]
        # An evaluation never grants or revokes production authority.
        live = "stable" if row["frontier_status"] == "stable" else status
        if (row["evaluation_status"], row["frontier_status"]) != (status, live):
            db.execute("UPDATE pareto_policies SET evaluation_status=?,frontier_status=?,updated=? WHERE id=?",
                       (status, live, time.time(), row["id"]))
    return statuses


def _legacy_version(db, identifier):
    """Represent a real pre-archive production version with no invented evaluation."""
    row = db.execute("SELECT c.* FROM candidates c JOIN projects p ON p.id=c.project WHERE c.id=? "
                     "AND c.kind IN ('strategy','meta_strategy','adapter') "
                     "AND c.status IN ('stable','superseded','rolled_back') "
                     "AND NOT EXISTS (SELECT 1 FROM pareto_policies WHERE id=c.id)", (identifier,)).fetchone()
    if row:
        status = {"stable": "stable", "superseded": "retired", "rolled_back": "rejected"}[row["status"]]
        db.execute("INSERT INTO pareto_policies(id,project,kind,diff_json,task_families_json,compat_digest,"
                   "metrics_json,frontier_status,created,updated) VALUES (?,?,?,?,'[]',?,'{}',?,?,?)",
                   (identifier, row["project"], row["kind"], encode(decode_object(row["content"])),
                    decode_object(row["evidence"]).get("compatibility") or "", status,
                    row["created"] or 0, row["promoted"] or row["created"] or 0))


def sync_candidate(db, identifier, *, restored=None):
    """Mirror the actual candidate transition under the same write lock, without minting approval."""
    _legacy_version(db, identifier)
    row = db.execute("SELECT c.status,c.parent,p.id AS archived_parent FROM candidates c "
                     "JOIN pareto_policies v ON v.id=c.id AND v.project=c.project AND v.kind=c.kind "
                     "LEFT JOIN pareto_policies p ON p.id=c.parent AND p.project=c.project AND p.kind=c.kind "
                     "WHERE c.id=?", (identifier,)).fetchone()
    if not row:
        return
    if row["status"] == "rolled_back" and restored is None:
        # Old candidates have an event only if the rollback transaction committed.
        event = db.execute("SELECT e.data FROM events e JOIN candidates c ON c.project=e.project "
                           "WHERE c.id=? AND e.kind='rollback' AND json_valid(e.data) "
                           "AND json_extract(e.data,'$.candidate')=? ORDER BY e.seq DESC LIMIT 1",
                           (identifier, identifier)).fetchone()
        receipt = decode_object(event["data"]) if event else {}
        restored = receipt.get("outcome") == "restored" and receipt.get("parent") == row["parent"]
    status = {"stable": "stable", "superseded": "retired", "rolled_back": "rejected",
              "fail": "rejected", "failed": "rejected", "rejected": "rejected"}.get(row["status"])
    parent = row["archived_parent"]
    rollback = parent if row["status"] in ("stable", "superseded", "rolled_back") else None
    db.execute("UPDATE pareto_policies SET parent_id=?,rollback_parent=?,rollback_restored=?,"
               "frontier_status=coalesce(?,evaluation_status),updated=? WHERE id=?",
               (parent, rollback, restored, status, time.time(), identifier))


def reconcile_archive(db):
    """Upgrade old mixed-kind verdicts and candidate mirrors once, within the migration."""
    db.execute("UPDATE pareto_policies SET evaluation_status=frontier_status "
               "WHERE frontier_status NOT IN ('stable','retired')")
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidates'").fetchone():
        linked = db.execute("SELECT c.id FROM candidates c WHERE c.status IN ('stable','superseded','rolled_back') "
                            "OR EXISTS (SELECT 1 FROM pareto_policies p WHERE p.project=c.project AND p.id=c.id "
                            "AND p.kind=c.kind) ORDER BY c.status='stable'").fetchall()
        for row in linked:
            _legacy_version(db, row[0])
        for row in linked:
            sync_candidate(db, row[0])
    for cohort in db.execute("SELECT DISTINCT project,kind,task_families_json,compat_digest FROM pareto_policies").fetchall():
        _classify(db, *cohort)


def archive_policy(store, policy, *, epsilon=0.01):
    """Add an immutable evaluation and reclassify same-kind peers under the same lock."""
    project, kind, families, digest = policy.cohort
    if not policy.id or not kind or policy.parent_id == policy.id or not all(families):
        raise ValueError("Invalid policy lineage")
    now = time.time()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if policy.parent_id and not db.execute(
                "SELECT 1 FROM pareto_policies WHERE project=? AND kind=? AND id=?",
                (project, kind, policy.parent_id)).fetchone():
            raise ValueError("Expected a same-kind policy parent")
        db.execute("INSERT INTO pareto_policies(id,project,parent_id,kind,diff_json,task_families_json,"
                   "compat_digest,metrics_json,frontier_status,created,updated) "
                   "VALUES (?,?,?,?,?,?,?,?,'pending_evidence',?,?)",
                   (policy.id, project, policy.parent_id, kind, encode(policy.diff), encode(families),
                    digest, json.dumps(policy.metrics, allow_nan=False), now, now))
        statuses = _classify(db, project, kind, encode(families), digest, epsilon)
        sync_candidate(db, policy.id)
        return statuses[policy.id]


def _require_archive_authority(db, project, identifier):
    if db.execute("SELECT 1 FROM candidates WHERE project=? AND id=?", (project, identifier)).fetchone():
        raise ValueError("Candidate-backed policies require the candidate promotion and rollback gates")


def authorize_policy(store, project, identifier, *, human=None, independent=False):
    """Host-only approval of an evaluated version. Never consult legacy auto_promote."""
    if independent is not True or not isinstance(human, str) or not human.startswith("human:") or not human[6:].strip():
        raise PermissionError("Independent human authorization required")
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _require_archive_authority(db, project, identifier)
        row = db.execute("SELECT * FROM pareto_policies WHERE project=? AND id=? AND frontier_status='frontier'",
                         (project, identifier)).fetchone()
        if not row or evaluate_frontier([_version(row)])[identifier] != "frontier":
            raise ValueError("Only an evidenced frontier policy can be authorized")
        now = time.time()
        auth = {"human": human, "independent": True, "at": now}
        if row["kind"] == "solver":
            from .solver_policy import policy_fingerprint, validate_archived_solver
            auth["policy_fingerprint"] = policy_fingerprint(validate_archived_solver(db, row))
        # Solver scope is project + compatibility. Families describe its evaluation,
        # whereas routing authority remains restricted to its exact task family.
        previous = db.execute("SELECT id FROM pareto_policies WHERE project=? AND compat_digest=? "
                              "AND (kind='solver' OR task_families_json=?) AND kind=? AND frontier_status='stable'",
                              (project, row["compat_digest"], row["task_families_json"], row["kind"])).fetchall()
        parent = previous[0]["id"] if len(previous) == 1 else None
        for old in previous:
            db.execute("UPDATE pareto_policies SET frontier_status='retired',updated=? WHERE id=?", (now, old["id"]))
        db.execute("UPDATE pareto_policies SET frontier_status='stable',promotion_auth_json=?,rollback_parent=?,"
                   "updated=? WHERE id=?", (encode(auth), parent, now, identifier))


def rollback_policy(store, project, identifier, *, hard_regression):
    if not hard_regression:
        raise ValueError("A hard regression is required")
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        return _rollback(db, project, identifier, hard_regression)


def _rollback(db, project, identifier, hard_regression):
    _require_archive_authority(db, project, identifier)
    row = db.execute("SELECT * FROM pareto_policies WHERE id=? AND project=? AND frontier_status='stable'",
                     (identifier, project)).fetchone()
    if not row:
        raise ValueError("No active policy")
    now = time.time()
    metrics = {**decode_object(row["metrics_json"]), "hard_regressions": [hard_regression]}
    db.execute("UPDATE pareto_policies SET frontier_status='rejected',metrics_json=?,updated=? WHERE id=?",
               (encode(metrics), now, identifier))
    parent = db.execute("SELECT * FROM pareto_policies WHERE id=? AND project=? AND kind=? AND compat_digest=? "
                        "AND (kind='solver' OR task_families_json=?) AND frontier_status='retired' "
                        "AND promotion_auth_json IS NOT NULL", (row["rollback_parent"], project, row["kind"],
                        row["compat_digest"], row["task_families_json"])).fetchone()
    if parent and row["kind"] == "solver":
        from .solver_policy import authorized_solver
        if authorized_solver(db, parent) is None:
            parent = None
    restored = parent is not None
    if restored:
        db.execute("UPDATE pareto_policies SET frontier_status='stable',updated=? WHERE id=?", (now, parent["id"]))
    db.execute("UPDATE pareto_policies SET rollback_restored=? WHERE id=?", (bool(restored), identifier))
    _classify(db, project, row["kind"], row["task_families_json"], row["compat_digest"])
    return row["rollback_parent"] if restored else None


def ledgers(store, project):
    """Text votes, real paired families and production stops have different denominators."""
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
    from .knowledge import PRODUCTION_STOP
    guards = store.one("SELECT count(*) AS prevented FROM knowledge_events WHERE project=? AND " + PRODUCTION_STOP,
                       (project,))
    return {"shadow": shadow, "evolution": evolution, "guardrails": guards}
