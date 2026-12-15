"""Offline, project-local diagnosis. Never resolve a case, prompt, path or overlay."""
from collections import defaultdict
from dataclasses import dataclass
import re
import time

from .config import fingerprint
from .evolution import failure_reason_fingerprint
from .learning import CORRECTIONS
from .store import decode_evidence, encode
from .usage_report import HISTORY_CALL_COLUMNS, _history_cost


STAGES = ("planning", "implementation", "verification", "review", "delivery")
ALIASES = {"executing": "implementation", "evaluating": "verification", "evaluation": "verification",
           "acceptance": "verification", "publishing": "delivery", "risk_review": "review"}
NOISE = {"auth", "credential", "credentials", "missing_key", "rate_limit", "provider", "provider_paused",
         "environment", "infrastructure", "baseline", "budget", "budget_exhausted", "interrupted",
         "cancelled", "incomplete", "timeout", "connection", "model_missing", "insufficient_evidence"}
RULES = {
    "planning": "List the allowed paths before editing.",
    "implementation": "Reproduce the failure before editing.",
    "verification": "Replay the failing check on both trees.",
    "review": "Check the sealed diff against the original scope.",
    "delivery": "Check the approved revision before delivery.",
}


@dataclass(frozen=True)
class TraceCase:
    family: str
    base: str
    stage: str
    outcomes: dict
    evidence_refs: tuple = ()
    cost: float = None
    takeover: bool = False
    correction: str = None
    run_id: str = None
    split: str = "observed"


def prefer_simpler_candidate(simple_result, complex_result):
    """Only conclusive, comparable outcomes can support the one-rule alternative."""
    if not isinstance(simple_result, dict) or not isinstance(complex_result, dict):
        return simple_result is not None and simple_result == complex_result
    if (simple_result.get("hard_regressions") or simple_result.get("inconclusive") or
            simple_result.get("inconclusive_rate")):
        return False
    if any(simple_result.get(k) != complex_result.get(k) for k in
           ("task_families", "compat_digest", "assignment_digest", "samples")):
        return False
    for key, direction in (("cost", -1), ("latency", -1), ("quietness", 1), ("consistent_wins", 1)):
        if key in complex_result or key in simple_result:
            a, b = simple_result.get(key), complex_result.get(key)
            if a is None or b is None or direction * a < direction * b:
                return False
    for key in ("quality", "pass_rate", "passed"):
        if key in simple_result and key in complex_result:
            a, b = simple_result[key], complex_result[key]
            return (isinstance(a, (int, float)) and isinstance(b, (int, float)) and a >= b
                    and all(simple_result.get(k) == complex_result.get(k) for k in
                            ("losses", "delayed_regressions", "missed_alerts")))
    return False


def _stage(name):
    return ALIASES.get(name, name) if isinstance(name, str) else None


def _signal(case):
    if case.split not in ("observed", "validation", "train") or not isinstance(case.outcomes, dict):
        return None
    if any(isinstance(ref, str) and "holdout" in ref.lower() for ref in case.evidence_refs):
        return None
    data = case.outcomes
    if (data.get("split") == "holdout" or data.get("holdout") or data.get("complete") is False
            or any(str(data.get(k)).lower() in NOISE for k in ("failure_code", "code", "status", "failure", "category"))
            or isinstance(data.get("failure"), dict) and data["failure"].get("code") in NOISE
            or case.correction in ("style_preference", "requirement_change", "unrelated")):
        return None
    passed = data.get("passed", data.get("success"))
    if type(passed) is not bool:
        return None
    stages = data.get("stages", data)
    if not isinstance(stages, dict):
        return None
    # Compare typed outcomes only. A missing observation is not a divergent action.
    marks = {_stage(k): v for k, v in stages.items() if _stage(k) in STAGES and
             (type(v) is bool or v in ("pass", "fail", "failed", "completed", "skipped"))}
    if not isinstance(data.get("tools", ()), (list, tuple)):
        return None
    for pulse in data.get("tools", ()):
        if isinstance(pulse, dict) and pulse.get("status") == "failed" and _stage(pulse.get("stage")) in STAGES:
            marks[_stage(pulse["stage"])] = False
    if case.correction in CORRECTIONS:
        corrected_stage = {"correctness_fix": "implementation", "scope_shrink": "planning",
                           "verification_addition": "verification"}[case.correction]
        marks[corrected_stage] = False
        passed = False
    if _stage(case.stage) in STAGES:
        marks.setdefault(_stage(case.stage), passed)
    return passed, {k: v in (True, "completed", "pass") for k, v in marks.items()}


def _reference(case):
    # References are opaque. Never echo prose, review bodies, commands, secrets or absolute paths.
    for ref in case.evidence_refs:
        if isinstance(ref, str) and re.fullmatch(r"(?:run|event)/[a-zA-Z0-9_.-]{1,64}", ref):
            return ref
    return "trace/" + fingerprint([case.family, case.base, case.run_id, case.evidence_refs])[:24]


def diagnose_traces(store, project, cases, *, checkpoint=None):
    """Compare only same-base peers. One idempotent hypothesis per observed cluster."""
    peers, failures, clusters = defaultdict(list), [], {}
    for case in cases:
        signal = _signal(case)
        if not signal or not re.fullmatch(r"[\w./:-]{1,128}", case.family or ""):
            continue
        passed, marks = signal
        if passed and not case.takeover:
            peers[case.family, case.base].append((case, marks))
        elif not passed or case.correction in CORRECTIONS:
            failures.append((case, marks))
    for case, marks in failures:
        if checkpoint:
            checkpoint()
        matches = peers[case.family, case.base] if case.base else ()
        stage, counter = None, None
        for name in STAGES:
            if marks.get(name) is not False:
                continue
            controls = [other for other, trace in matches if trace.get(name) and
                        other.evidence_refs and _reference(other) != _reference(case)]
            if controls:
                stage, counter = name, min(map(_reference, controls))
                break
        stage = stage or next((k for k in STAGES if marks.get(k) is False), _stage(case.stage))
        if stage not in STAGES:
            stage = "unknown"
        correction = case.correction if case.correction in CORRECTIONS else None
        symptom = case.outcomes.get("failure_fingerprint") or case.outcomes.get("failure_code") or "failed"
        digest = fingerprint([correction, failure_reason_fingerprint(symptom)])
        key = (case.family, stage, digest)
        if key not in clusters or (counter and not clusters[key][1]):
            clusters[key] = (case, counter, correction)
    reports = []
    with store.connect() as db:
        for (family, stage, digest), (case, counter, correction) in clusters.items():
            if checkpoint:
                checkpoint()
            rule = RULES.get(stage, "Record each stage outcome.")
            if correction:
                rule = CORRECTIONS[correction][0]
            simple = {"rule": rule}
            change = {"stage": stage, "action": "request_evidence", "rule": rule}
            status = "proposed" if counter and case.evidence_refs and stage in STAGES else "pending_investigation"
            hypothesis = "Requiring evidence at " + stage + " reduces repeated failures of this fingerprint."
            plan = ("Compare unchanged policy, one rule and one evidence request on frozen same-family pairs. "
                    "Keep checks, acceptance and judge fixed. Reject regressions or no gain. Prefer the rule on ties.")
            identifier = fingerprint([project, family, stage, digest, case.base])
            run_id = case.run_id if re.fullmatch(r"[\w.-]{1,128}", case.run_id or "") else None
            db.execute("INSERT INTO trace_diagnoses VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                       "ON CONFLICT(id) DO UPDATE SET status=excluded.status,counterexample_ref=excluded.counterexample_ref,"
                       "run_id=excluded.run_id WHERE trace_diagnoses.status='pending_investigation' "
                       "AND excluded.status='proposed'",
                       (identifier, project, run_id, family, stage, digest, hypothesis, encode(change), encode(simple),
                        counter, plan, status, time.time()))
            reports.append(dict(id=identifier, task_family=family, earliest_divergence_stage=stage,
                                failure_fingerprint=digest, hypothesis=hypothesis, minimal_change=change,
                                simple_baseline=simple, counterexample_ref=counter, verification_plan=plan, status=status))
    return reports


def observed_peers(store, project, runs, checkpoint):
    """Revisit earlier attempts for touched tasks only, even across event-page boundaries."""
    seen = set()
    for run in runs:
        checkpoint()
        if run in seen:
            continue
        peers = store.query("SELECT p.id FROM runs r JOIN runs p ON p.task=r.task AND p.base=r.base "
                            "AND p.project=r.project WHERE r.id=? AND r.project=? AND p.ended IS NOT NULL "
                            "ORDER BY p.started DESC LIMIT 8", (run, project))
        for identifier in [run] + [p["id"] for p in peers]:
            if identifier not in seen:
                checkpoint()
                seen.add(identifier)
                case = observed_case(store, project, identifier)
                if case:
                    yield case


def observed_case(store, project, run):
    """Project ordinary terminal task evidence through a closed vocabulary, excluding experiments."""
    row = store.one("SELECT r.id,r.base,r.result,r.state,t.fingerprint FROM runs r JOIN tasks t "
                    "ON t.id=r.task AND t.project=r.project WHERE r.project=? AND r.id=? AND r.ended IS NOT NULL "
                    "AND t.source NOT LIKE 'system_%' AND r.state IN ('failed','completed','awaiting_approval','merged','pr_open') "
                    "AND length(CAST(r.result AS BLOB))<=1048576", (project, run))
    if not row:
        return None
    result = decode_evidence(row["result"])
    if result.get("evidence_error"):
        return None
    failure = result.get("failure", {})
    stage = _stage(result.get("stage", failure.get("stage")))
    checks = result.get("evaluation", {}).get("checks", {})
    verified = [c.get("passed") for k in ("candidate", "acceptance_candidate", "candidate_full")
                for c in checks.get(k, [])]
    passed = row["state"] != "failed"
    if passed and not (result.get("pipeline_passed") or verified and all(v is True for v in verified)):
        return None
    phases = store.query("SELECT phase FROM phase_times WHERE run=? AND ended IS NOT NULL ORDER BY started", (run,))
    marks = {_stage(p["phase"]): True for p in phases}
    if not passed:
        marks[stage] = False
    if verified:
        marks["verification"] = all(v is True for v in verified)
    draft = store.one("SELECT category FROM learning_candidates WHERE project=? AND json_valid(evidence_json) "
                      "AND json_extract(evidence_json,'$.run_id')=? LIMIT 1", (project, run))
    tools = store.tool_history(run)
    costs = [_history_cost(c)[1] for c in store.query("SELECT " + HISTORY_CALL_COLUMNS +
             " FROM calls c WHERE project=? AND run=?", (project, run))]
    # Group repeated symptoms without storing check output or tool arguments.
    failed_checks = sorted(failure_reason_fingerprint(c.get("name")) for checks_in_branch in checks.values()
                           for c in checks_in_branch if c.get("passed") is False)
    failed_tools = sorted(p.get("tool") for p in tools["tools"] if p.get("status") == "failed")
    data = {"passed": passed, "stages": marks, "failure_code": failure.get("code"),
            "failure_fingerprint": fingerprint([failure.get("code"), failed_checks, failed_tools]),
            "category": failure.get("category"), "tools": tools["tools"], "complete": not tools["tools_truncated"]}
    return TraceCase(fingerprint(row["fingerprint"]), row["base"], stage, data, ("run/" + run,),
                     sum(costs) if costs and None not in costs else None, bool(result.get("human_takeover")),
                     draft["category"] if draft else None, run)
