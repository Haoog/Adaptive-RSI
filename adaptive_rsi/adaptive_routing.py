"""Deterministic pre-call assignment over the project's frozen primary and fallback."""
from collections import defaultdict
from dataclasses import dataclass
import math
import time

from .config import compatibility
from .credentials import Credentials
from .engine_adapters import WRITE_ROLES, engine_for
from .provider_health import ModelFailure
from .store import decode_object, encode, provider_identity, uid
from .usage_report import HISTORY_CALL_COLUMNS, _history_cost


@dataclass(frozen=True)
class RoutingDecision:
    id: str
    project: str
    run_id: str
    role: str
    risk: str
    task_family: str
    selected_provider: str
    selected_model: str
    assignment_probability: float
    quality_lower_bound: float
    expected_cost_usd: float
    unknown_rate: float
    excluded: tuple
    reason: str
    locked_by: str = None
    mode: str = "suggestion_only"
    suggestion: tuple = None

    def record(self, store, *, policy_id=None):
        detail = {"policy_id": policy_id, "routes": [dict(provider=p, model=m, reason=r) for p, m, r in self.excluded],
                  "unknown_rate": self.unknown_rate, "suggestion": None}
        if self.suggestion:
            p, m, q, cost = self.suggestion
            detail["suggestion"] = dict(provider=p, model=m, quality_lower_bound=q, expected_cost_usd=cost)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if policy_id and not db.execute("SELECT 1 FROM pareto_policies WHERE id=? AND project=? "
                                            "AND kind='routing' AND frontier_status='stable'",
                                            (policy_id, self.project)).fetchone():
                raise ModelFailure("Routing authorization changed before assignment", "execution")
            db.execute("INSERT INTO routing_decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (self.id, self.project, self.run_id, self.role, self.risk, self.task_family,
                        self.selected_provider, self.selected_model, self.assignment_probability,
                        self.quality_lower_bound, self.expected_cost_usd, encode(detail), self.reason,
                        self.locked_by, self.mode, time.time()))


def beta_lower_bound(wins, losses, *, prior_wins=0, prior_losses=0, quantile=.05):
    """Invert I_x(a,b) using its exact integer-shape binomial tail in log space."""
    if any(type(v) is not int or v < 0 for v in (wins, losses, prior_wins, prior_losses)) or not 0 < quantile < 1:
        raise ValueError("Invalid posterior evidence")
    # At most four pseudo-observations from disjoint peer families, plus Beta(1,1).
    weight = min(4, prior_wins + prior_losses)
    extra = round(weight * prior_wins / (prior_wins + prior_losses)) if weight else 0
    a, b = 1 + wins + extra, 1 + losses + weight - extra
    n = a + b - 1
    terms = [(i, math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1)) for i in range(a, n + 1)]
    lo, hi = 0., 1.
    for _ in range(48):
        x = (lo + hi) / 2
        left, right = math.log(x), math.log1p(-x)
        cdf = math.fsum(math.exp(log_c + i * left + (n - i) * right) for i, log_c in terms)
        if cdf < quantile:
            lo = x
        else:
            hi = x
    return lo


def _bucket(history, role, risk, family, provider, version):
    # A repeated task cannot manufacture independent votes. A known loss survives retries.
    groups = defaultdict(list)
    for row in history:
        if (row.get("role"), row.get("risk"), row.get("provider"), row.get("model_version")) != (
                role, risk, provider, version) or not row.get("family_id"):
            continue
        groups[row["family_id"]].append(row)
    wins = losses = prior_wins = prior_losses = unknown = 0
    for rows in groups.values():
        won = all(r.get("won") is True for r in rows)
        lost = any(r.get("won") is False for r in rows)
        if any(r.get("task_family") == family for r in rows):
            wins += won
            losses += lost
            unknown += not (won or lost)
        else:
            prior_wins += won
            prior_losses += lost
    n = wins + losses
    bound = beta_lower_bound(wins, losses, prior_wins=prior_wins, prior_losses=prior_losses) if n else None
    return n, bound, unknown / (n + unknown) if n + unknown else None


def _valid(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def decide_route(project, run_id, role, risk, task_family, routes, history=(), *, authorized=False,
                 locked_by=None, workspace_written=False, settlement_unknown=False, context_tokens=0,
                 hard_budget_usd=None, quality_floor=.8, max_p95=3600, max_invalid_per_100=5):
    """The first route is the preset. Suggestion never grants authority to change it."""
    if not routes or not all(map(_valid, (quality_floor, max_p95, max_invalid_per_100))) or quality_floor > 1:
        raise ValueError("Invalid routing thresholds")
    if hard_budget_usd is not None and not _valid(hard_budget_usd):
        raise ValueError("Invalid hard budget")
    history = tuple(history)
    mode = "authorized" if authorized is True else "suggestion_only"
    excluded, eligible, stats, allowed = [], [], {}, []
    freeze = ("settlement_unknown" if settlement_unknown else "workspace_written" if workspace_written else
              "manual_lock" if locked_by else None)
    for i, route in enumerate(routes):
        p, m = route["provider"], route["model"]
        bound = route.get("cost_upper_bound_usd")
        reason = None
        if i and freeze:
            reason = freeze
        elif not route.get("authorized", True):
            reason = "unauthorized"
        elif not route.get("credentials", True):
            reason = "missing_credentials"
        elif not route.get("healthy", True):
            reason = "unhealthy"
        elif route.get("context_tokens", 0) < context_tokens:
            reason = "context_limit"
        elif not route.get("tools", True) or (role in WRITE_ROLES and
                route.get("read_only", p in ("claude_code", "pi"))):
            reason = "capability"
        elif hard_budget_usd is not None and (not _valid(bound) or bound > hard_budget_usd):
            reason = "budget"
        if reason:
            excluded.append((p, m, reason))
        else:
            allowed.append(i)
    for i in allowed:
        route = routes[i]
        p, m = route["provider"], route["model"]
        n, q, unknown = _bucket(history, role, risk, task_family, p, route.get("model_version", m))
        cost = route.get("expected_cost_usd")
        cost = cost if _valid(cost) else None
        # A total observed across retries is already all-in. Only add a legal, uncounted fallback.
        if i == 0 and 1 in allowed and not route.get("all_in"):
            fallback = routes[1].get("expected_cost_usd")
            probability = route.get("fallback_probability")
            if not _valid(probability) or probability > 1 or not _valid(fallback) or cost is None:
                cost = None
            else:
                cost += probability * fallback
        stats[i] = (q, cost, unknown)
        if n < 5:
            reason = "cold_start"
        elif q < quality_floor:
            reason = "quality_floor"
        elif not _valid(route.get("p95")) or route["p95"] > max_p95:
            reason = "tail_latency"
        elif not _valid(route.get("invalid_per_100")) or route["invalid_per_100"] > max_invalid_per_100:
            reason = "interruptions"
        elif cost is None:
            reason = "unknown_price"
        else:
            eligible.append((cost, i))
            continue
        excluded.append((p, m, reason))
    selected, suggestion = 0, None
    reason = freeze or "cold_start"
    if 0 not in allowed and (mode == "suggestion_only" or not eligible):
        selected = None
        reason = "user_choice_required" if excluded[0][2] == "budget" else "no_eligible_route"
    elif not freeze and eligible:
        _, best = min(eligible)
        if best and mode == "suggestion_only":
            suggestion = (routes[best]["provider"], routes[best]["model"], *stats[best][:2])
            reason = "cheaper_suggestion"
        else:
            selected, reason = best, "lowest_cost"
    elif not freeze and 0 in allowed:
        reason = next(r for p, m, r in excluded if (p, m) == (routes[0]["provider"], routes[0]["model"]))
    route = routes[selected] if selected is not None else {}
    q, cost, unknown = stats.get(selected, (None, None, None))
    return RoutingDecision(uid(), project, run_id, role, risk, task_family,
                           route.get("provider"), route.get("model"), float(selected is not None),
                           q, cost, unknown, tuple(excluded), reason, locked_by, mode, suggestion)


def record_outcome(store, project, decision_id, *, won, invalid_interruptions, reviewer, hard_regression=None):
    """Attach an independent terminal review without rewriting the pre-call assignment."""
    if (not isinstance(reviewer, str) or not reviewer.startswith("human:") or not reviewer[6:].strip()
            or (won is not None and type(won) is not bool)
            or (invalid_interruptions is not None and (type(invalid_interruptions) is not int or invalid_interruptions < 0))):
        raise ValueError("Independent review required")
    from .pareto_archive import _rollback
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT d.excluded_json FROM routing_decisions d JOIN runs r "
                         "ON r.id=d.run_id AND r.project=d.project WHERE d.id=? AND d.project=? "
                         "AND r.ended IS NOT NULL AND d.selected_model IS NOT NULL",
                         (decision_id, project)).fetchone()
        if not row:
            raise ValueError("No completed assignment")
        policy_id = decode_object(row["excluded_json"]).get("policy_id")
        if hard_regression:
            won = False
            # A late review must never roll back an unrelated, newer stable policy.
            if policy_id and db.execute("SELECT 1 FROM pareto_policies WHERE id=? AND project=? "
                                        "AND frontier_status='stable'", (policy_id, project)).fetchone():
                _rollback(db, project, policy_id, hard_regression)
        db.execute("INSERT INTO settings VALUES (?,?)", ("routing-review:" + decision_id, encode(
            dict(won=won, invalid_interruptions=invalid_interruptions, reviewer=reviewer,
                 hard_regression=hard_regression))))


def _history(store, project, role, risk):
    rows = store.query(
        "SELECT d.task_family,d.selected_provider AS provider,d.selected_model AS model_version,"
        "t.fingerprint AS family_id,t.id AS task,r.ended-t.created AS latency,s.value AS review "
        "FROM routing_decisions d JOIN runs r ON r.id=d.run_id AND r.project=d.project "
        "JOIN tasks t ON t.id=r.task AND t.project=r.project LEFT JOIN settings s ON s.key='routing-review:'||d.id "
        "WHERE d.project=? AND d.role=? AND d.risk=? AND r.ended IS NOT NULL AND d.selected_model IS NOT NULL "
        "ORDER BY d.created DESC LIMIT 256", (project, role, risk))
    for row in rows:
        review = decode_object(row.pop("review"))
        row.update(role=role, risk=risk, won=review.get("won"), invalid=review.get("invalid_interruptions"))
    return rows


def _observations(store, project, family, history, provider, model):
    # All attempts for an assigned task, including failures, retries and child calls.
    tasks = {r["task"]: r for r in reversed(history) if r["provider"] == provider and
             r["model_version"] == model and r["task_family"] == family}
    if not tasks:
        return {}
    latency = [t["latency"] for t in tasks.values()]
    invalid = [t["invalid"] for t in tasks.values()]
    calls = store.stream("SELECT " + HISTORY_CALL_COLUMNS + " FROM runs r LEFT JOIN calls c "
                         "ON c.run=r.id AND c.project=r.project WHERE r.project=? AND r.task IN ("
                         + ",".join("?" for _ in tasks) + ")", (project, *tasks))
    costs = [_history_cost(c)[1] for c in calls]
    return {"p95": sorted(latency)[math.ceil(.95 * len(tasks)) - 1] if all(map(_valid, latency)) else None,
            "invalid_per_100": 100 * sum(invalid) / len(tasks) if all(map(_valid, invalid)) else None,
            "all_in": True, "expected_cost_usd": sum(costs) / len(tasks) if costs and None not in costs else None}


def before_invoke(store, health, project, run, role, prompt, config, providers, routes):
    """Only live project runs may consume a separately authorized routing policy."""
    from .agent import model_capabilities
    row = store.one("SELECT t.source,t.overrides,s.data FROM runs r JOIN tasks t ON t.project=r.project AND t.id=r.task "
                    "LEFT JOIN stages s ON s.run=r.id AND s.stage='planning' WHERE r.project=? AND r.id=? "
                    "AND r.ended IS NULL AND t.source NOT LIKE 'system_%'", (project, run))
    if not row or role in ("probe", "evolution", "delegation"):
        return routes
    family = row["source"]
    risk = decode_object(row["data"]).get("risk", "unknown")
    risk = risk if risk in ("low", "medium", "high") else "unknown"
    history = _history(store, project, role, risk)
    controls = store.setting("routing-limits:" + project + ":" + role, {})
    locked = controls.get("locked_by") or ("task" if role in decode_object(row["overrides"]).get("models", {}) else None)
    active = store.one("SELECT id,diff_json,promotion_auth_json FROM pareto_policies WHERE project=? AND kind='routing' "
                       "AND compat_digest=? AND task_families_json=? AND frontier_status='stable'",
                       (project, compatibility(config), encode([family])))
    policy = decode_object(active["diff_json"]) if active else {}
    auth = decode_object(active["promotion_auth_json"]) if active else {}
    authorized = (auth.get("independent") is True and str(auth.get("human", "")).startswith("human:")
                  and policy.get("role") == role and policy.get("risk") == risk)
    credentials, candidates = Credentials(store.root), []
    for route in routes:
        p, m = route.get("provider", "openai"), route["model"]
        provider = providers.get(p, {})
        protocol = provider.get("protocol", "codex")
        identity = provider_identity(provider, credentials.epoch(provider))
        catalog, _ = store.catalog_entry(project, p, identity, provider_identity(provider))
        entries = (catalog or {}).get("models")
        entries = entries if isinstance(entries, list) else []
        entry = next((e for e in entries if isinstance(e, dict) and e.get("id") == m), {})
        try:
            caps = model_capabilities(m, protocol, entry.get("capability_override"))
        except ValueError:
            caps = model_capabilities(m, protocol)
        observations = _observations(store, project, family, history, p, m)
        if not _valid(entry.get("unit_price")) and not entry.get("prices"):
            observations["expected_cost_usd"] = None
        candidates.append(dict(provider=p, model=m, authorized=bool(provider) and entry.get("enabled", True)
                               and not entry.get("missing"), credentials=credentials.status(provider) != "missing",
                               context_tokens=caps["context_tokens"] - caps["request_output_tokens"],
                               tools=caps["tools"] and entry.get("kind") not in ("image", "audio", "embedding", "rerank"),
                               read_only=role not in engine_for(protocol).roles(config),
                               healthy=health.admission(config, p, project, m)["ready"],
                               cost_upper_bound_usd=controls.get("upper_bounds", {}).get(p + "/" + m), **observations))
    written = store.one("SELECT 1 FROM stages WHERE run=? AND stage='implementation'", (run,))
    unsettled = store.one("SELECT 1 FROM calls WHERE project=? AND run=? AND state IN ('reserved','interrupted')",
                          (project, run)) or store.one(
        "SELECT 1 FROM events WHERE project=? AND run=? AND kind='model_transport' "
        "AND CASE WHEN json_valid(data) THEN json_extract(data,'$.request_outcome')='unknown' END LIMIT 1",
        (project, run))
    budget = controls.get("hard_budget_usd")
    decision = decide_route(project, run, role, risk, family, candidates, history, authorized=authorized,
                            locked_by=locked, context_tokens=(len(prompt.encode()) + 3) // 4,
                            workspace_written=bool(written),
                            settlement_unknown=bool(unsettled), hard_budget_usd=budget,
                            **{k: policy[k] for k in ("quality_floor", "max_p95", "max_invalid_per_100")
                               if authorized and k in policy})
    decision.record(store, policy_id=active["id"] if authorized else None)
    if decision.reason == "user_choice_required":
        raise ModelFailure("Choose a route with a verified cost ceiling for this budget", "budget_exhausted")
    if decision.mode == "authorized" and decision.selected_model and len(routes) > 1 and (
            decision.selected_provider, decision.selected_model) != (candidates[0]["provider"], candidates[0]["model"]):
        return routes[1:]
    # Keep legacy provider cooldown/half-open handling in ProviderHealth.require.
    # A disallowed route cannot re-enter through an ordinary outage fallback.
    blocked = {(p, m): reason for p, m, reason in decision.excluded
               if reason in ("unauthorized", "capability", "context_limit", "missing_credentials")}
    why = blocked.get((candidates[0]["provider"], candidates[0]["model"]))
    if why:
        raise ModelFailure("Configured primary unavailable: " + why,
                           "auth" if why == "missing_credentials" else "execution")
    if written or unsettled or locked or budget is not None or (
            len(routes) > 1 and (candidates[1]["provider"], candidates[1]["model"]) in blocked):
        return routes[:1]
    return routes
