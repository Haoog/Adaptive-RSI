"""Deterministic pre-call assignment over the project's frozen primary and fallback."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
import json
import logging
import math
import random
import re
import time

from .config import compatibility
from .credentials import Credentials
from .engine_adapters import ENGINES, WRITE_ROLES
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
    selected_index: int = None
    fallback_allowed: bool = False
    reasoning_effort: str = "default"
    model_version: str = None

    def record(self, store, *, policy_id=None, route=None, fallback_reason=None, parent_id=None):
        detail = {"policy_id": policy_id, "routes": [dict(provider=p, model=m, reason=r) for p, m, r in self.excluded],
                  "unknown_rate": self.unknown_rate, "suggestion": None}
        route = route or {}
        detail.update(assigned_route={"provider": self.selected_provider, "model": self.selected_model},
                      model_version=route.get("model_version") or self.model_version or self.selected_model,
                      reasoning_effort=route.get("reasoning_effort") or route.get("effort") or self.reasoning_effort,
                      fallback_reason=fallback_reason, parent_decision=parent_id,
                      fallback_allowed=self.fallback_allowed, using_fallback=self.reason == "configured_fallback")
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


_current_assignment = ContextVar("routing_assignment", default=None)


@contextmanager
def assigned_calls(decision):
    token = _current_assignment.set(decision)
    try:
        yield
    finally:
        _current_assignment.reset(token)


def bind_call(db, project, run, role, route, call):
    """Attach each reservation atomically, even if the transport never settles."""
    d = _current_assignment.get()
    if not d or (d.project, d.run_id, d.role) != (project, run, role):
        return
    key = "routing-execution:" + d.id
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    receipt = decode_object(row[0]) if row else {
        "actual_route": {"provider": route.get("provider", "openai"), "model": route["model"]},
        "call_ids": []}
    receipt["call_ids"].append(call)
    db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, encode(receipt)))


def fallback_assignment(store, primary, route, reason):
    """A retry has a new deterministic assignment and its own marginal cost."""
    if not primary:
        return None
    fallback = replace(primary, id=uid(), selected_provider=route.get("provider", "openai"),
                       selected_model=route["model"], quality_lower_bound=None, expected_cost_usd=None,
                       unknown_rate=None, reason="configured_fallback", suggestion=None, mode="suggestion_only",
                       selected_index=1, fallback_allowed=False, reasoning_effort=_effort(route),
                       model_version=route.get("model_version") or route["model"])
    fallback.record(store, route=route, fallback_reason=reason, parent_id=primary.id)
    return fallback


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


def _model_family(version):
    # Pool dated revisions only within the same provider and model line.
    return re.sub(r"[-_]\d{4}[-_]?\d{2}[-_]?\d{2}$", "", version)


def _effort(route):
    return route.get("reasoning_effort") or route.get("effort") or "default"


def _route_key(provider, version, effort):
    return provider, version, effort or "default"


def _sample_key(row):
    return _route_key(row.get("provider"), row.get("model_version"), _effort(row))


def _bucket(history, role, risk, family, provider, version, effort="default"):
    # A repeated task cannot manufacture independent votes. A known loss survives retries.
    groups = defaultdict(list)
    key = _route_key(provider, version, effort)
    for row in history:
        if (row.get("role"), row.get("risk")) != (role, risk) or not row.get("family_id"):
            continue
        p, revision, level = _sample_key(row)
        if (p, level) != (provider, effort or "default") or _model_family(revision or "") != _model_family(version):
            continue
        groups[row["family_id"]].append(row)
    wins = losses = prior_wins = prior_losses = unknown = 0
    for rows in groups.values():
        exact = [r for r in rows if r.get("task_family") == family and _sample_key(r) == key]
        rows = exact or rows
        won = all(r.get("won") is True for r in rows)
        lost = any(r.get("won") is False for r in rows)
        if exact:
            wins += won
            losses += lost
            unknown += not (won or lost)
        else:
            prior_wins += won
            prior_losses += lost
    n = wins + losses
    peers = min(4, prior_wins + prior_losses)
    bound = beta_lower_bound(wins, losses, prior_wins=prior_wins, prior_losses=prior_losses) if n + peers else None
    return n + peers, bound, unknown / (n + unknown) if n + unknown else None


def _valid(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def admit_routes(role, routes, *, locked_by=None, workspace_written=False, settlement_unknown=False,
                 context_tokens=0, hard_budget_usd=None):
    """Separate configured failover from a policy choosing a cheaper model."""
    excluded, allowed = [], []
    freeze = ("settlement_unknown" if settlement_unknown else "workspace_written" if workspace_written and role in WRITE_ROLES else
              "manual_lock" if locked_by else None)
    for i, route in enumerate(routes):
        p, m = route["provider"], route["model"]
        bound = route.get("cost_upper_bound_usd")
        reason = None
        if route.get("forbidden_role"):
            reason = "capability"
        elif i and freeze:
            reason = freeze
        elif not route.get("authorized", True):
            reason = "unauthorized"
        elif not route.get("available", True):
            reason = "provider_runtime_missing"
        elif not route.get("healthy", True):
            reason = "unhealthy"
        elif route.get("context_tokens", 0) < context_tokens:
            reason = "context_limit"
        elif not route.get("tools", True) or (role in WRITE_ROLES and
                route.get("read_only", p in ("claude_code", "pi"))):
            reason = "capability"
        elif hard_budget_usd is not None and (not _valid(bound) or bound > hard_budget_usd):
            reason = "budget"
        elif not route.get("credentials", True):
            reason = "missing_credentials"
        if reason:
            excluded.append((p, m, reason))
        else:
            allowed.append(i)
    if any(route.get("forbidden_role") for route in routes):
        # Invalid write grants are fatal even if configured only on the backup.
        return [], excluded, freeze
    primary_reason = excluded[0][2] if 0 not in allowed else None
    if primary_reason not in (None, "missing_credentials", "unhealthy", "provider_runtime_missing"):
        allowed = []
    if hard_budget_usd is not None and 0 in allowed:
        # A verified ceiling for one call does not cover a retry.
        allowed = [0]
    return allowed, excluded, freeze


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
    eligible, stats = [], {}
    allowed, excluded, freeze = admit_routes(role, routes, locked_by=locked_by, workspace_written=workspace_written,
                                             settlement_unknown=settlement_unknown, context_tokens=context_tokens,
                                             hard_budget_usd=hard_budget_usd)
    for i in allowed:
        route = routes[i]
        p, m = route["provider"], route["model"]
        n, q, unknown = _bucket(history, role, risk, task_family, p, route.get("model_version") or m, _effort(route))
        cost = route.get("expected_cost_usd")
        cost = cost if _valid(cost) else None
        # A forecast may include an explicit retry probability. Live receipts stay marginal.
        if i == 0 and 1 in allowed and not route.get("marginal_cost") and not route.get("all_in"):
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
    if not allowed:
        selected = None
        reason = "user_choice_required" if excluded[0][2] == "budget" else "no_eligible_route"
    elif 0 not in allowed:
        selected, reason = allowed[0], "configured_fallback"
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
                           q, cost, unknown, tuple(excluded), reason, locked_by, mode, suggestion, selected, 1 in allowed,
                           _effort(route), route.get("model_version") or route.get("model"))


# These events are host observations. Only a separate, independent human review
# can revoke policy authorization or supply adjudicated interruption counts.
OUTCOMES = {"adopted": True, "merged": True, "verified": True, "rework": False, "takeover": False,
            "rejected": False, "reverted": False, "verification_failed": False, "attempt_failed": False}


def record_outcome(store, project, decision_id, *, won, invalid_interruptions, reviewer=None, hard_regression=None,
                   terminal_outcome=None, source="human_review", db=None):
    """Keep the assignment immutable, retain late corrections and make repeated polling idempotent."""
    human = source == "human_review"
    if (won is not None and type(won) is not bool or
            invalid_interruptions is not None and (type(invalid_interruptions) is not int or invalid_interruptions < 0)):
        raise ValueError("Invalid outcome")
    if human:
        if not isinstance(reviewer, str) or not reviewer.startswith("human:") or not reviewer[6:].strip():
            raise ValueError("Independent review required")
    elif (source not in ("automatic", "human_action") or terminal_outcome not in OUTCOMES
          or won is not OUTCOMES[terminal_outcome] or reviewer is not None or hard_regression):
        raise ValueError("Invalid terminal observation")
    if db is None:
        with store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return record_outcome(store, project, decision_id, won=won, invalid_interruptions=invalid_interruptions,
                                  reviewer=reviewer, hard_regression=hard_regression, terminal_outcome=terminal_outcome,
                                  source=source, db=connection)
    key = "routing-review:" + decision_id
    row = db.execute("SELECT d.excluded_json,s.value FROM routing_decisions d JOIN runs r "
                     "ON r.id=d.run_id AND r.project=d.project LEFT JOIN settings s ON s.key=? "
                     "WHERE d.id=? AND d.project=? AND r.ended IS NOT NULL AND d.selected_model IS NOT NULL",
                     (key, decision_id, project)).fetchone()
    if not row:
        raise ValueError("No completed assignment")
    old = decode_object(row[1]) if row[1] else {}
    if hard_regression:
        from .pareto_archive import _rollback
        won = False
        policy_id = decode_object(row[0]).get("policy_id")
        if policy_id and db.execute("SELECT 1 FROM pareto_policies WHERE id=? AND project=? "
                                    "AND frontier_status='stable'", (policy_id, project)).fetchone():
            _rollback(db, project, policy_id, hard_regression)
    observations = old.get("observations", [])
    if not human:
        if any(o["terminal_outcome"] == terminal_outcome and o["source"] == source for o in observations):
            return
        observations.append(dict(terminal_outcome=terminal_outcome, source=source, at=time.time()))
    if not human and (old.get("reviewer") or old.get("won") is False and won):
        # A later reversal remains visible even after independent adjudication.
        record = {**old, "terminal_outcome": terminal_outcome} if not won else old
    else:
        record = dict(won=won, invalid_interruptions=invalid_interruptions, reviewer=reviewer,
                      hard_regression=hard_regression, terminal_outcome=terminal_outcome or old.get("terminal_outcome"),
                      source=source)
    db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, encode(dict(record, observations=observations))))


def observe_terminal(store, project, run, outcome, *, source="automatic", db=None):
    if db is None:
        with store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return observe_terminal(store, project, run, outcome, source=source, db=connection)
    # These terminal observations also belong to runs with no adaptive model route.
    if outcome == "reverted" or source == "human_action" and outcome in ("adopted", "rejected", "rework"):
        from .knowledge import record_memory_feedback
        record_memory_feedback(db, project, run, outcome)
    rows = db.execute("SELECT d.id,d.excluded_json FROM routing_decisions d JOIN runs r "
                      "ON r.id=d.run_id AND r.project=d.project WHERE d.project=? AND d.run_id=? "
                      "AND d.selected_model IS NOT NULL AND r.ended IS NOT NULL", (project, run)).fetchall()
    retried = {decode_object(r[1]).get("parent_decision") for r in rows}
    interrupted = rows and db.execute("SELECT 1 FROM graph_interrupts WHERE run=? AND node<>'delivery_auth' LIMIT 1",
                                      (run,)).fetchone()
    if rows:
        settle_difficulty(db, project, run, outcome, source=source, retried=retried)
    for row in rows:
        label = "attempt_failed" if row[0] in retried else outcome
        record_outcome(store, project, row[0], won=OUTCOMES[label], terminal_outcome=label,
                       invalid_interruptions=None if interrupted else 0,
                       source="automatic" if label == "attempt_failed" else source, db=db)


def _history(store, project, role, risk):
    rows = store.query(
        "SELECT d.id,d.run_id,d.task_family,d.selected_provider AS provider,d.selected_model,d.excluded_json,"
        "t.fingerprint AS family_id,t.id AS task,r.ended-r.started AS run_seconds,"
        "r.ended-d.created AS remaining_run_seconds,s.value AS review,x.value AS execution "
        "FROM routing_decisions d JOIN runs r ON r.id=d.run_id AND r.project=d.project "
        "JOIN tasks t ON t.id=r.task AND t.project=r.project LEFT JOIN settings s ON s.key='routing-review:'||d.id "
        "LEFT JOIN settings x ON x.key='routing-execution:'||d.id "
        "WHERE d.project=? AND d.role=? AND d.risk=? AND r.ended IS NOT NULL AND d.selected_model IS NOT NULL "
        "ORDER BY d.created DESC LIMIT 256", (project, role, risk))
    for row in rows:
        review = decode_object(row.pop("review"))
        detail = decode_object(row.pop("excluded_json"))
        execution = decode_object(row.pop("execution"))
        row.update(role=role, risk=risk, won=review.get("won"), invalid=review.get("invalid_interruptions"),
                   model_version=detail.get("model_version") or row["selected_model"],
                   reasoning_effort=_effort(detail), call_ids=execution.get("call_ids", []),
                   terminal_outcome=review.get("terminal_outcome"))
    _attach_call_metrics(store.query, project, rows)
    return rows


def _attach_call_metrics(query, project, rows):
    """Sum the calls of one assignment. A fallback owns a separate receipt."""
    for row in rows:
        keys = row.get("call_ids")
        if not isinstance(keys, list) or not all(isinstance(key, str) and key for key in keys):
            row["call_ids"] = []
    owners = Counter(key for row in rows for key in row["call_ids"])
    calls = {}
    if owners:
        sql = ("SELECT c.run,c.seconds," + HISTORY_CALL_COLUMNS + " FROM calls c WHERE c.project=? "
               "AND c.id IN (SELECT value FROM json_each(?)) AND c.state IN ('completed','failed')")
        calls = {c["call"]: dict(c) for c in query(sql, (project, encode(list(owners))))}
    for row in rows:
        row.update(latency=None, cost_usd=None, calls_matched=False)
        assigned = [calls[key] for key in row["call_ids"] if key in calls and owners[key] == 1]
        if not assigned or len(assigned) != len(row["call_ids"]):
            continue
        if any((c["run"], c["role"], c["provider"], c["model"], _effort(c)) !=
               (row["run_id"], row["role"], row["provider"], row["selected_model"], row["reasoning_effort"])
               for c in assigned):
            continue
        row["calls_matched"] = True
        seconds = [c["seconds"] for c in assigned]
        costs = [_history_cost(c)[1] for c in assigned]
        if all(map(_valid, seconds)):
            row["latency"] = sum(seconds)
        if all(map(_valid, costs)):
            row["cost_usd"] = sum(costs)


def _observations(store, project, family, history, provider, model, effort="default"):
    key = _route_key(provider, model, effort)
    decisions = [r for r in history if r["task_family"] == family and _sample_key(r) == key]
    if not decisions:
        return {}
    costs = [d["cost_usd"] for d in decisions]
    latency = [d["latency"] for d in decisions]
    invalid = [d["invalid"] for d in decisions]
    n = len(decisions)
    return {"p95": sorted(latency)[math.ceil(.95*n)-1] if all(map(_valid, latency)) else None,
            "invalid_per_100": 100 * sum(invalid) / n if all(map(_valid, invalid)) else None,
            "marginal_cost": True, "expected_cost_usd": sum(costs) / n if all(map(_valid, costs)) else None}


def task_bucket(row):
    """Use frozen task features available before planning, without retaining requirement text."""
    text = (row.get("title") or "") + (row.get("body") or "")
    if len(text) > 2000 or len(row.get("acceptance") or "") > 512:
        return row["source"] + ":large"
    if len(text) > 300 or len(row.get("evidence") or "") > 128:
        return row["source"] + ":medium"
    return row["source"]


def route_constraints(store, project, run, role, overrides=None):
    controls = store.setting("routing-limits:" + project + ":" + role, {})
    locked = controls.get("locked_by") or ("task" if role in (overrides or {}).get("models", {}) else None)
    written = run and role in WRITE_ROLES and store.one(
        "SELECT 1 FROM stages WHERE run=? AND stage='implementation'", (run,))
    unsettled = run and (store.one(
        "SELECT 1 FROM calls WHERE project=? AND run=? AND state IN ('reserved','interrupted')", (project, run))
        or store.one("SELECT 1 FROM events WHERE project=? AND run=? AND kind='model_transport' "
                     "AND CASE WHEN json_valid(data) THEN json_extract(data,'$.request_outcome')='unknown' END LIMIT 1",
                     (project, run)))
    return dict(locked_by=locked, workspace_written=bool(written), settlement_unknown=bool(unsettled),
                hard_budget_usd=controls.get("hard_budget_usd")), controls.get("upper_bounds", {})


def route_candidate(store, health, project, config, providers, role, route, bounds, *, agent=None, runtime_cache=None):
    from .readiness import route_runtime
    from .agent import model_capabilities
    from .credentials import CredentialError
    p, m = route.get("provider", "openai"), route["model"]
    provider = providers.get(p, {})
    protocol = provider.get("protocol", "codex")
    adapter = ENGINES.get(protocol)
    availability = health.admission(config, p, project, m)
    # Preserve the owning provider's cooldown and recovery identity. Probing the
    # executable while paused can obscure the reason the request cannot run.
    runtime_error, opencode = None, None
    if availability["ready"] and adapter:
        runtime_error, opencode = route_runtime(config, provider, agent, runtime_cache if runtime_cache is not None else {})
    credentials = Credentials(store.root)
    identity = provider_identity(provider, credentials.epoch(provider))
    catalog, _ = store.catalog_entry(project, p, identity, provider_identity(provider))
    entries = (catalog or {}).get("models")
    entries = entries if isinstance(entries, list) else []
    entry = next((e for e in entries if isinstance(e, dict) and e.get("id") == m), {})
    try:
        caps = model_capabilities(m, protocol, entry.get("capability_override"))
    except ValueError:
        caps = model_capabilities(m, protocol)
    try:
        ready = credentials.status(provider) != "missing"
        if provider.get("credential") == "keychain":
            ready = bool(credentials.get(provider))
    except CredentialError:
        ready = False
    return dict(provider=p, model=m, reasoning_effort=_effort(route), authorized=bool(provider) and entry.get("enabled", True)
                and not entry.get("missing"), credentials=ready,
                context_tokens=caps["context_tokens"] - caps["request_output_tokens"],
                tools=caps["tools"] and entry.get("kind") not in ("image", "audio", "embedding", "rerank"),
                forbidden_role=not adapter or role not in adapter.roles(config),
                available=runtime_error is None, runtime_error=runtime_error, opencode=opencode,
                healthy=availability["ready"], health=availability,
                priced=_valid(entry.get("unit_price")) or bool(entry.get("prices")),
                model_version=entry.get("model_version") or m, cost_upper_bound_usd=bounds.get(p + "/" + m))


def before_invoke(store, health, project, run, role, prompt, config, providers, routes, *, with_decision=False):
    """Only live project runs may consume a separately authorized routing policy."""
    row = store.one("SELECT t.source,t.title,t.body,t.acceptance,t.evidence,t.overrides,s.data "
                    "FROM runs r JOIN tasks t ON t.project=r.project AND t.id=r.task "
                    "LEFT JOIN stages s ON s.run=r.id AND s.stage='planning' WHERE r.project=? AND r.id=? "
                    "AND r.ended IS NULL", (project, run))
    if not row or role in ("probe", "evolution", "delegation"):
        return (routes, None) if with_decision else routes
    family = task_bucket(row)
    risk = decode_object(row["data"]).get("risk", "unknown")
    risk = risk if risk in ("low", "medium", "high") else "unknown"
    live = not row["source"].startswith("system_")
    history = _history(store, project, role, risk) if live else []
    restrictions, bounds = route_constraints(store, project, run, role, decode_object(row["overrides"]))
    active = live and store.one("SELECT id,diff_json,promotion_auth_json FROM pareto_policies WHERE project=? AND kind='routing' "
                       "AND compat_digest=? AND task_families_json=? AND frontier_status='stable'",
                       (project, compatibility(config), encode([family])))
    policy = decode_object(active["diff_json"]) if active else {}
    auth = decode_object(active["promotion_auth_json"]) if active else {}
    authorized = (auth.get("independent") is True and str(auth.get("human", "")).startswith("human:")
                  and policy.get("role") == role and policy.get("risk") == risk)
    runtime_cache = {}
    candidates = [route_candidate(store, health, project, config, providers, role, r, bounds,
                                  runtime_cache=runtime_cache) for r in routes]
    for candidate in candidates:
        candidate.update(_observations(store, project, family, history, candidate["provider"],
                                       candidate["model_version"], candidate["reasoning_effort"]))
        if not candidate["priced"]:
            candidate["expected_cost_usd"] = None
    restrictions["context_tokens"] = (len(prompt.encode()) + 3) // 4
    decision = decide_route(project, run, role, risk, family, candidates, history, authorized=authorized,
                            **restrictions, **{k: policy[k] for k in ("quality_floor", "max_p95", "max_invalid_per_100")
                                               if authorized and k in policy})
    allowed, excluded, _ = admit_routes(role, candidates, **restrictions)
    selected = decision.selected_index
    why = excluded[0][2] if excluded and 0 not in allowed else None
    assigned = {**routes[selected], "model_version": candidates[selected]["model_version"]} if selected is not None else {}
    if live:
        decision.record(store, policy_id=active["id"] if authorized else None, route=assigned,
                        fallback_reason=why if decision.reason == "configured_fallback" else None)
    if selected is None:
        if decision.reason == "user_choice_required":
            raise ModelFailure("Choose a route with a verified cost ceiling for this budget", "budget_exhausted")
        if why == "unhealthy":
            # Preserve the provider-specific cooldown diagnostic, without dispatching a call.
            lease = health.require(config, candidates[0]["provider"], project, candidates[0]["model"])
            health.release(lease)
        raise ModelFailure("Configured primary unavailable: " + str(why),
                           "auth" if why == "missing_credentials" else "execution")
    chosen = [routes[i] if i == selected else {**routes[i], "model_version": candidates[i]["model_version"]}
              for i in allowed if i >= selected]
    return (chosen, decision if live else None) if with_decision else chosen


PRECALL_FEATURES = ("log_files", "n_modules", "fanout", "dependency_depth", "retrieval_entropy",
                    "history_failure_rate", "risk_score", "has_concurrency", "has_migration", "test_availability")


def extract_precall_features(context):
    """Positive list only. Never derive a feature from the candidate diff or outcome."""
    def number(name, default=0):
        value = float(context.get(name, default))
        if not math.isfinite(value):
            raise ValueError("Non-finite pre-call feature")
        return max(0., value)

    meta = context.get("retrieval_meta") or (context.get("code_map") or {}).get("retrieval_meta") or {}
    risk = {"low": 0., "medium": .5, "high": 1.}.get(context.get("risk"))
    return {"log_files": math.log1p(number("n_files")), "n_modules": number("n_modules"),
            "fanout": number("fanout"), "dependency_depth": number("dependency_depth"),
            "retrieval_entropy": number("retrieval_entropy", meta.get("retrieval_entropy", 0)),
            "history_failure_rate": min(1., number("history_failure_rate")),
            "risk_score": risk if risk is not None else min(1., number("risk_score")),
            "has_concurrency": float(bool(context.get("has_concurrency"))),
            "has_migration": float(bool(context.get("has_migration"))),
            "test_availability": min(1., number("test_availability"))}


def _vector(features):
    values = [features[key] for key in PRECALL_FEATURES] if isinstance(features, dict) else list(features)
    if len(values) != len(PRECALL_FEATURES) or not all(map(_valid, values)):
        raise ValueError("Expected ten finite pre-call features")
    return [1.] + values


def _sigmoid(logit):
    value = math.exp(-abs(logit))
    return 1 / (1 + value) if logit >= 0 else value / (1 + value)


def _dot(left, right):
    return math.fsum(a * b for a, b in zip(left, right))


class LogisticDifficultyModel:
    """One model per route, with regularized intercept and diagonal precision."""
    def __init__(self, lambda_l2=1., *, min_samples=20, z=1.645):
        if not _valid(lambda_l2) or not lambda_l2 or type(min_samples) is not int or min_samples < 1 or not _valid(z):
            raise ValueError("Invalid logistic model settings")
        self.lambda_l2, self.min_samples, self.z = lambda_l2, min_samples, z
        self.weights = [0.] * (len(PRECALL_FEATURES) + 1)
        self.precision = [lambda_l2] * len(self.weights)
        self.wins = self.n = 0

    def fit(self, features, labels=None, *, max_iter=150):
        pairs = list(features)
        if labels is not None:
            labels = list(labels)
            if len(labels) != len(pairs):
                raise ValueError("Mismatched labels")
            pairs = list(zip(pairs, labels))
        data = [(_vector(x), y) for x, y in pairs]
        if any(y not in (0, 1) for _, y in data):
            raise ValueError("Expected binary success outcomes")
        self.n, self.wins = len(data), int(sum(y for _, y in data))
        penalty = self.lambda_l2

        def loss(weights):
            total = penalty * _dot(weights, weights) / 2
            for x, y in data:
                t = _dot(weights, x)
                total += max(0., t) - y * t + math.log1p(math.exp(-abs(t)))
            return total

        # Damped gradient descent with diagonal Hessian preconditioning and
        # backtracking. Recompute precision at the final point, including the prior.
        w = [0.] * len(self.weights)
        for iteration in range(max_iter + 1):
            gradient = [penalty * v for v in w]
            diagonal = [penalty] * len(w)
            for x, y in data:
                p = _sigmoid(_dot(w, x))
                for i, value in enumerate(x):
                    gradient[i] += (p - y) * value
                    diagonal[i] += p * (1 - p) * value ** 2
            if iteration == max_iter or max(map(abs, gradient)) < 1e-7:
                break
            step = [g / h for g, h in zip(gradient, diagonal)]
            old, scale = loss(w), 1.
            while scale > 1e-9:
                candidate = [v - scale * d for v, d in zip(w, step)]
                if loss(candidate) <= old - 1e-4 * scale * _dot(gradient, step):
                    w = candidate
                    break
                scale *= .5
            else:
                break
        self.weights, self.precision = w, diagonal
        return self

    def predict_proba(self, features):
        if self.n < self.min_samples:
            return (self.wins + 1) / (self.n + 2)
        return _sigmoid(_dot(self.weights, _vector(features)))

    def lcb(self, features):
        if self.n < self.min_samples:
            return beta_lower_bound(self.wins, self.n - self.wins)
        x = _vector(features)
        variance = math.fsum(v * v / h for v, h in zip(x, self.precision))
        return _sigmoid(_dot(self.weights, x) - self.z * math.sqrt(variance))


_precall_context = ContextVar("difficulty_precall_context", default=None)


@contextmanager
def difficulty_context(context):
    token = _precall_context.set(context)
    try:
        yield
    finally:
        _precall_context.reset(token)


def baseline_features(code_map, task, checks, previous):
    """Only the original retrieval and prior attempts can supply features for later roles."""
    files = code_map.get("files", ())
    meta = code_map.get("retrieval_meta", {})
    text = (task.get("title") or "") + " " + (task.get("body") or "")
    return {"n_files": code_map.get("total_files", len(files)),
            "n_modules": len({f["path"].rpartition("/")[0] for f in files}),
            "fanout": meta.get("graph_edges", 0) / max(1, meta.get("graph_nodes", 0)),
            "retrieval_entropy": meta.get("retrieval_entropy", 0),
            "has_concurrency": bool(re.search(r"concurren|thread|parallel|race condition|并发|线程|竞态", text, re.I)),
            "has_migration": bool(re.search(r"migrat|迁移", text, re.I)),
            "test_availability": int(bool(checks)),
            "history_failure_rate": sum(r["state"] == "failed" for r in previous) / max(1, len(previous))}


def _difficulty_model(store, project, key):
    model = LogisticDifficultyModel()
    if store is not None:
        # Production assignments are observational. Only randomized evidence trains this model.
        rows = store.query("SELECT features_json,passed FROM routing_difficulty_observations "
                           "WHERE project=? AND is_eval_pool=1 AND model_key=? ORDER BY created DESC LIMIT 2000",
                           (project, key))
        model.fit((json.loads(r["features_json"]), r["passed"]) for r in rows)
    return model


def record_difficulty_observation(store, project, run_id, task_id, model_key, features, *,
                                  assignment_prob, passed, marginal_cost, latency_seconds, is_eval_pool=False,
                                  decision_id=None, forecast=None):
    if not _valid(assignment_prob) or not 0 < assignment_prob <= 1 or type(is_eval_pool) is not bool:
        raise ValueError("Invalid difficulty assignment")
    if decision_id:
        if is_eval_pool or not forecast or any(v is not None for v in (passed, marginal_cost, latency_seconds)):
            raise ValueError("A live forecast must precede its outcome")
    elif (not all(map(_valid, (marginal_cost, latency_seconds))) or forecast is not None
          or is_eval_pool and assignment_prob == 1 or passed not in (0, 1)):
        raise ValueError("Invalid assignment or difficulty outcome")
    frozen = dict(zip(PRECALL_FEATURES, _vector(features)[1:]))
    identifier = uid()
    forecast = forecast or {}
    store.execute("INSERT INTO routing_difficulty_observations(id,project,run,task,model_key,features_json,"
                  "assignment_prob,passed,marginal_cost,latency_seconds,is_eval_pool,created,decision_id,"
                  "predicted_probability,quality_lower_bound,cold_start) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (identifier, project, run_id, task_id, model_key, encode(frozen), assignment_prob,
                   passed, marginal_cost, latency_seconds, is_eval_pool, time.time(), decision_id,
                   forecast.get("probability"), forecast.get("lcb"), forecast.get("cold_start")))
    return identifier


def observe_difficulty(store, decision):
    """Forecast only the already selected route. Never return a route to the dispatcher."""
    if decision is None:
        return
    try:
        run = store.one("SELECT task FROM runs WHERE project=? AND id=? AND ended IS NULL",
                        (decision.project, decision.run_id))
        if not run:
            return
        key = encode([decision.role, decision.selected_provider, decision.model_version, decision.reasoning_effort])
        features = extract_precall_features({**(_precall_context.get() or {}), "risk": decision.risk})
        model = _difficulty_model(store, decision.project, key)
        forecast = dict(probability=model.predict_proba(features), lcb=model.lcb(features),
                        cold_start=model.n < model.min_samples)
        record_difficulty_observation(store, decision.project, decision.run_id, run["task"], key, features,
                                      assignment_prob=decision.assignment_probability, passed=None,
                                      marginal_cost=None, latency_seconds=None, decision_id=decision.id,
                                      forecast=forecast)
    except Exception as exc:
        # Observation failure must not trigger a provider retry or redirect a write.
        logging.getLogger(__name__).warning("Difficulty forecast skipped (%s)", type(exc).__name__)


def settle_difficulty(db, project, run, outcome, *, source="automatic", retried=None):
    """Correct a decision in place. Retain the fixed-check verdict across later human actions."""
    db.execute("SAVEPOINT difficulty_settlement")
    try:
        rows = [dict(r) for r in db.execute(
            "SELECT d.id,d.run_id,d.role,d.selected_provider AS provider,d.selected_model,d.excluded_json,"
            "x.value AS execution,o.passed,o.terminal_outcome,o.outcome_source FROM routing_difficulty_observations o "
            "JOIN routing_decisions d ON d.id=o.decision_id AND d.run_id=o.run AND d.project=o.project "
            "JOIN settings x ON x.key='routing-execution:'||d.id "
            "WHERE o.project=? AND o.run=? AND o.is_eval_pool=0", (project, run))]
        for row in rows:
            detail = decode_object(row.pop("excluded_json"))
            row.update(call_ids=decode_object(row.pop("execution")).get("call_ids", []),
                       reasoning_effort=_effort(detail), parent=detail.get("parent_decision"))
        if retried is None:
            retried = {row["parent"] for row in rows}
        _attach_call_metrics(db.execute, project, rows)
        for row in rows:
            if not row["calls_matched"]:
                continue
            label = "attempt_failed" if row["id"] in retried else outcome
            origin = "automatic" if label == "attempt_failed" else source
            if (row["terminal_outcome"], row["outcome_source"]) == (label, origin):
                continue
            passed = OUTCOMES[label]
            if row["passed"] == 0 and passed:
                continue
            verified = passed if label in ("verified", "verification_failed") else None
            db.execute("UPDATE routing_difficulty_observations SET passed=?,terminal_outcome=?,outcome_source=?,"
                       "verification_passed=coalesce(verification_passed,?),marginal_cost=?,latency_seconds=?,settled=? "
                       "WHERE project=? AND decision_id=? AND is_eval_pool=0",
                       (passed, label, origin, verified, row["cost_usd"], row["latency"], time.time(), project, row["id"]))
    except Exception as exc:
        db.execute("ROLLBACK TO difficulty_settlement")
        logging.getLogger(__name__).warning("Difficulty settlement skipped (%s)", type(exc).__name__)
    finally:
        db.execute("RELEASE difficulty_settlement")


def route_by_difficulty(context, candidates, *, models=None, q_min=.8, escalation_cost=0.,
                        eval_pool=False, eval_pool_prob=0., rng=None, store=None, project=None):
    """Choose among pre-admitted routes only. The host records the returned assignment at settlement."""
    if (not 0 <= q_min <= 1 or not 0 <= eval_pool_prob <= 1 or not _valid(escalation_cost)
            or type(eval_pool) is not bool):
        raise ValueError("Invalid routing thresholds")
    features = extract_precall_features(context) if "log_files" not in context else dict(
        zip(PRECALL_FEATURES, _vector(context)[1:]))
    options = list(candidates)
    keys = [row["model_key"] for row in options]
    if not keys or not all(keys) or len(set(keys)) != len(keys):
        raise ValueError("Expected distinct, admitted model keys")
    rng = rng or random.SystemRandom()
    pooled = eval_pool or bool(eval_pool_prob and rng.random() < eval_pool_prob)
    if pooled and len(keys) < 2:
        raise ValueError("Random assignment requires at least two models")
    forecasts = []
    for row in options:
        key = row["model_key"]
        cost = row.get("cost", row.get("expected_cost_usd"))
        if not _valid(cost):
            raise ValueError("Expected a known nonnegative model cost")
        model = (models or {}).get(key)
        if model is None:
            model = _difficulty_model(store, project, key)
        p, lower = model.predict_proba(features), model.lcb(features)
        forecasts.append({"model_key": key, "probability": p, "lcb": lower,
                          "expected_total_cost": cost + (1 - p) * escalation_cost,
                          "cold_start": model.n < model.min_samples, "strong": bool(row.get("strong"))})
    eligible = [row for row in forecasts if row["lcb"] >= q_min]
    if pooled:
        best, reason = rng.choice(forecasts), "randomized_eval_pool"
    elif eligible:
        best = min(eligible, key=lambda r: (r["expected_total_cost"], -r["lcb"]))
        reason = "lowest_expected_cost"
    else:
        cold = all(r["cold_start"] for r in forecasts)
        best = max(forecasts, key=lambda r: (r["lcb"], r["strong"], r["probability"]))
        reason = "cold_start_strong_fallback" if cold else "difficulty_escalated"
    return {**best, "features": features, "reason": reason, "is_eval_pool": pooled,
            "assignment_prob": 1 / len(options) if pooled else 1.}
