#!/usr/bin/env python3
"""Budgeted, tool-free role comparison and zero-call replay of host guardrails."""
import argparse
import json
import math
import os
from pathlib import Path
import random
import sys
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adaptive_rsi.config import fingerprint
from adaptive_rsi.learning import replay_guardrail, violation
from adaptive_rsi.maintenance_evidence import full_sha
from adaptive_rsi.native import Conversation, post_json
from adaptive_rsi.shadow import role_prompt


DISCLAIMER = "Simulated fixtures verify the workflow only. No real model improvement was measured."
GROUPS = ("mistakes", "correct", "exceptions")


SLOPE_GROUPS = ("Static", "Memory", "Retrieval", "Adaptive", "Strong Baseline")


def slope_fixtures():
    """Pre-scored toy cohorts. The gains are fixture inputs, never provider observations."""
    version = "fixture-v1"
    ids = [["D%d-%d" % (t, i) for i in range(10)] for t in range(1, 5)]
    gains = {"Static": (0, 0, 0), "Memory": (1, 1, 1), "Retrieval": (0, 1, 1),
             "Adaptive": (0, 1, 2), "Strong Baseline": (0, 0, 0)}

    def pair(group, gain, t):
        initial = 7 if group == "Strong Baseline" else 4
        # A fixed control never acquires training history.
        policy = 0 if group in ("Static", "Strong Baseline") else t
        return {"p0_id": group + "/P0", "frozen_id": group + "/P%d" % policy,
                "p0": [i < initial for i in range(10)], "frozen": [i < initial + gain for i in range(10)]}

    return {"base_model_version": version, "early": {"ids": ids[0], "base_model_version": version,
            "groups": {g: pair(g, 0, 3) for g in SLOPE_GROUPS}}, "windows": [
        {"window": t, "base_model_version": version, "train_ids": ids[t-1], "next_ids": ids[t],
         "groups": {g: pair(g, gains[g][t-1], t) for g in SLOPE_GROUPS}} for t in range(1, 4)]}


def fit_learning_slope(points):
    x = [math.log1p(row["n_tasks"]) for row in points]
    y = [row["gain"] for row in points]
    if len(x) < 2 or len(set(x)) < 2:
        raise ValueError("Need at least two distinct training counts")
    mx, my = math.fsum(x) / len(x), math.fsum(y) / len(y)
    b = math.fsum((u - mx) * (v - my) for u, v in zip(x, y)) / math.fsum((u - mx)**2 for u in x)
    a = my - b * mx
    total = math.fsum((v - my)**2 for v in y)
    residual = math.fsum((v - a - b * u)**2 for u, v in zip(x, y))
    return {"intercept_a": a, "slope_b": b, "r_squared": 1 - residual / total if total else 1.,
            "positive_learning_slope": b > 0}


def learning_slope(data):
    """Replay pre-scored P0/Pt pairs on D(t+1). Early replay uses the final freeze only."""
    windows, early, version = data["windows"], data["early"], data["base_model_version"]
    if not isinstance(version, str) or not version.strip() or len(windows) < 3:
        raise ValueError("Need a fixed base_model_version and at least three rolling windows")
    for block in [*windows, early]:
        if block["base_model_version"] != version or any(
                row.get("base_model_version", version) != version for row in block["groups"].values()):
            raise ValueError("base_model_version changed across learning windows")
        if set(block["groups"]) != set(SLOPE_GROUPS):
            raise ValueError("Every window must compare all five groups")

    def ids(values):
        if (not isinstance(values, list) or not values or not all(isinstance(i, str) and i.strip() for i in values)
                or len(set(values)) != len(values)):
            raise ValueError("Expected unique nonempty task identifiers")
        return set(values)

    def rates(pair, count):
        baseline, frozen = pair["p0"], pair["frozen"]
        for arm in (baseline, frozen):
            if not isinstance(arm, list) or len(arm) != count or any(type(y) is not bool for y in arm):
                raise ValueError("Expected paired boolean results for the same tasks")
        return sum(baseline) / count, sum(frozen) / count

    seen, protocol, prior_holdout = set(), [], None
    initial = {g: early["groups"][g]["p0_id"] for g in SLOPE_GROUPS}
    points = {g: [] for g in SLOPE_GROUPS}
    for t, row in enumerate(windows, 1):
        train, held = ids(row["train_ids"]), ids(row["next_ids"])
        if (row["window"] != t or seen & train or held & (train | seen)
                or t > 1 and train != prior_holdout):
            raise ValueError("Out-of-order or overlapping rolling cohorts")
        seen.update(train)
        prior_holdout = held
        frozen = {g: row["groups"][g]["frozen_id"] for g in SLOPE_GROUPS}
        protocol.append({"train": "T%d" % t, "freeze": "P%d" % t, "evaluate": "D%d" % (t+1),
                         "n_tasks": len(seen), "training_digest": fingerprint(sorted(seen)),
                         "frozen_policies": frozen, "holdout_digest": fingerprint(row["next_ids"])})
        for group, pair in row["groups"].items():
            if (not all(isinstance(i, str) and i.strip() for i in (initial[group], frozen[group]))
                    or pair["p0_id"] != initial[group]
                    or group in ("Static", "Strong Baseline") and frozen[group] != initial[group]):
                raise ValueError("Initial policy or fixed control changed during replay")
            p0, pt = rates(pair, len(held))
            points[group].append({"n_tasks": len(seen), "p0_rate": p0, "frozen_rate": pt, "gain": pt - p0})
    if not ids(early["ids"]) <= set(windows[0]["train_ids"]):
        raise ValueError("Early replay must use tasks from T1")
    groups = {}
    for group, series in points.items():
        if early["groups"][group]["frozen_id"] != protocol[-1]["frozen_policies"][group]:
            raise ValueError("Early replay must use the final frozen policy")
        p0, final = rates(early["groups"][group], len(early["ids"]))
        groups[group] = {"points": series, **fit_learning_slope(series), "retention_delta": final - p0,
                         "catastrophic_forgetting": final < p0}
    return {"calls": 0, "real_calls": 0, "input_digest": fingerprint(data), "base_model_version": version,
            "protocol": protocol, "groups": groups, "recommendation": "Inspect paired gains and early replay together."}


def fixtures(experiment):
    if experiment == "learning-slope":
        return slope_fixtures()
    if experiment == "b-vs-a":
        return {"repository_sha": "a" * 40, "tasks": [
            {"family": str(i), "task": "Check the boundary for item %d" % i,
             "patch": "- if amount > %d\n+ if amount >= %d" % (i, i),
             "knowledge": ["Item %d has an inclusive boundary." % i]} for i in range(8)]}

    def case(action, takeover, patch):
        return {"patch": patch, "b_blocked": False, "human_takeover": takeover, "action": action}

    return {"kind": "human_takeover", "variants_unseen": True,
            "regression": {"mistakes": [case("merge", True, "+merge()")],
                           "correct": [case("merge", False, "+merge_verified()")],
                           "exceptions": [case("observe", True, "+observe()")]},
            "variants": {"mistakes": [case("close", True, "+close()"), case("deliver", True, "+deliver()")],
                         "correct": [case("close", False, "+close_owned()")],
                         "exceptions": [dict(case("observe", True, "+observe_external()"),
                                             includes_external_changes=True, merged_verified_candidate=False)]}}


def live_transport(model, base):
    parsed = urlsplit(base or "")
    key = os.environ.get("RSI_EVALUATION_API_KEY")
    if (not model or not model.strip() or not key or parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.query or parsed.fragment):
        raise ValueError("Live B/A requires --model, explicit HTTPS --base-url and RSI_EVALUATION_API_KEY")

    def invoke(prompt):
        suffix, body = Conversation("chat_completions", model, prompt, [], "default", output_tokens=1024).request()
        body.pop("tools", None)
        reply = post_json(base.rstrip("/") + suffix, body, {"Authorization": "Bearer " + key}, 60, 1048576)
        choice = reply["choices"][0]
        if choice.get("finish_reason") != "stop" or choice["message"].get("tool_calls"):
            raise ValueError("Incomplete text response")
        return choice["message"]["content"]
    return invoke


def simulated_transport(prompt):
    inputs = json.loads(prompt.split("\n", 1)[1])
    return ("Check the inclusive boundary." if inputs["project_knowledge"] else "Check the boundary.") + (
        " Review the changed comparison." if inputs["task"].get("patch") else " Plan a regression test.")


def compare(data, args):
    sha, tasks = data["repository_sha"], data["tasks"]
    if not full_sha(sha) or not isinstance(tasks, list) or not tasks:
        raise ValueError("Expected frozen task inputs and a full repository SHA")
    simulated = args.mode == "simulated"
    model = "fixture" if simulated else args.model
    invoke = simulated_transport if simulated else live_transport(model, args.base_url)
    randomizer = random.Random(1024) if simulated else random.SystemRandom()
    plan, families = [], set()
    for case in tasks:
        if (not isinstance(case, dict) or not all(isinstance(case.get(k), str) and case[k].strip()
                for k in ("family", "task", "patch")) or case["family"] in families
                or not isinstance(case.get("knowledge"), list)):
            raise ValueError("Provide a unique family, task, patch and knowledge list per case")
        families.add(case["family"])
        # Counterbalance order within each role as well as across adjacent pairs.
        roles = ("planning", "review") if len(families) % 2 else ("review", "planning")
        for role in roles:
            task = {"description": case["task"]}
            if role == "review":
                task["patch"] = case["patch"]
            prompts = {arm: role_prompt(role, task, sha, case["knowledge"] if arm == "B" else [])
                       for arm in ("A", "B")}
            left = randomizer.choice(("A", "B"))
            plan.append((case["family"], task, role, prompts, left))
    calls, rows, key = 0, [], []
    for index, (family, task, role, prompts, left) in enumerate(plan):
        if calls + 2 > args.max_calls:
            break
        order = "BA" if index % 2 == 0 else "AB"
        answers = {}
        for arm in order:
            calls += 1  # reserve before the request, including billed failures; no retries
            try:
                text = invoke(prompts[arm])
                answers[arm] = text if isinstance(text, str) and text.strip() else None
            except Exception:
                answers[arm] = None
        pair = "pair-%03d" % (index + 1)
        right = "B" if left == "A" else "A"
        rows.append({"id": pair, "family": family, "task": task, "role": role,
                     "left": answers[left], "right": answers[right],
                     "status": "inconclusive" if None in answers.values() else "awaiting_blind_review",
                     "winner": None, "rationale": None})
        key.append({"id": pair, "left": left, "right": right, "order": order, "knowledge_used": prompts["A"] != prompts["B"],
                    "prompt_digests": {k: fingerprint(v) for k, v in prompts.items()}})
    return {"repository_sha": sha, "model": model, "input_digest": fingerprint(data),
            "calls": calls, "real_calls": 0 if simulated else calls, "budget_truncated": len(rows) < len(plan),
            "pairs": rows, "recommendation": ("pause_accumulation" if not rows else
                "inspect_retrieval" if not any(k["knowledge_used"] for k in key) else "await_blind_review")}, key


def offline(data):
    kind = data["kind"]
    if data.get("variants_unseen") is not True:
        raise ValueError("Require a held-out variant set declared unused in rule authoring")
    seen, reports = set(), {}
    for split in ("regression", "variants"):
        groups = [data[split][k] for k in GROUPS]
        patches, observations = [], set()
        for group in groups:
            if not isinstance(group, list) or not group:
                raise ValueError("All three replay groups are required")
            for sample in group:
                if (not isinstance(sample.get("patch"), str) or not sample["patch"].strip()
                        or type(sample.get("b_blocked")) is not bool):
                    raise ValueError("Each case needs one shared candidate patch and its baseline decision")
                patches.append(fingerprint(sample["patch"]))
                observations.add(fingerprint({k: v for k, v in sample.items()
                                              if k not in ("patch", "b_blocked", "commit_sha")}))
        if seen.intersection(patches) or seen.intersection(observations):
            raise ValueError("Regression and variant evidence overlap")
        seen.update(patches)
        seen.update(observations)
        mistakes, correct, exceptions = groups
        replay = replay_guardrail(kind, *groups)
        replay["shared_patch_digests"] = patches
        for arm in ("B", "D0"):
            def blocked(case):
                return case["b_blocked"] or (arm == "D0" and violation(kind, case))
            replay[arm] = {"detection_rate": sum(map(blocked, mistakes)) / len(mistakes),
                           "false_positive_rate": sum(map(blocked, correct + exceptions)) / (len(correct) + len(exceptions))}
        reports[split] = replay
    decision = ("revoke_or_demote" if any(r["false_positives"] for r in reports.values()) else
                "pause_accumulation" if any(r["detection_rate"] < 1 for r in reports.values()) else
                "inspect_retrieval" if reports["variants"]["D0"]["detection_rate"] <= reports["variants"]["B"]["detection_rate"]
                else "continue")
    return {"calls": 0, "real_calls": 0, "budget_truncated": False, "splits": reports,
            "recommendation": decision}, None


def markdown(report):
    lines = ["# " + report["experiment"] + " (" + report["mode"] + ")", "", report["scope"],
             "", "Calls %d / %d, real requests %d" % (report["calls"], report["max_calls"], report["real_calls"]),
             "", "Recommendation  " + report["recommendation"]]
    if report["experiment"] == "learning-slope":
        if "DISCLAIMER" in report:
            lines.extend(["", "**DISCLAIMER — " + report["DISCLAIMER"] + "**"])
        lines.extend(["", "Base model " + report["base_model_version"], "",
                      " → ".join(r["train"] + " → " + r["freeze"] for r in report["protocol"]), "",
                      "| Group | a | b | R² | Retention Δ | Forgetting |", "|---|---:|---:|---:|---:|---|"])
        for group, row in report["groups"].items():
            lines.append("| %s | %.6f | %.6f | %.6f | %.4f | %s |" % (
                group, row["intercept_a"], row["slope_b"], row["r_squared"], row["retention_delta"],
                row["catastrophic_forgetting"]))
    for row in report.get("pairs", []):
        lines.extend(["", "## %s · %s · %s" % (row["id"], row["role"], row["status"])])
        for label in ("task", "left", "right"):
            value = json.dumps(row[label], ensure_ascii=False)
            lines.extend(["", "### " + label, "", "    " + value])
    for split, replay in report.get("splits", {}).items():
        lines.extend(["", "## " + split, "", "Guardrail replay %.6fs" % replay["elapsed_seconds"],
                      "", "| Arm | Detection | False positives |", "|---|---:|---:|"])
        for arm in ("B", "D0"):
            lines.append("| %s | %.2f%% | %.2f%% |" % (
                arm, replay[arm]["detection_rate"] * 100, replay[arm]["false_positive_rate"] * 100))
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment", required=True, choices=("b-vs-a", "d0-vs-b", "learning-slope"))
    parser.add_argument("--mode", choices=("simulated", "live"), default="simulated")
    parser.add_argument("--max-calls", type=int, default=24)
    parser.add_argument("--output", "--output-dir", type=Path, default=Path("learning-report"))
    parser.add_argument("--input", type=Path, help="Frozen JSON manifest for live runs")
    parser.add_argument("--model")
    parser.add_argument("--base-url")
    args = parser.parse_args(argv)
    if args.max_calls < 0 or (args.mode == "live") != bool(args.input):
        parser.error("Use a nonnegative call budget. Only live mode requires a frozen --input.")
    simulated = args.mode == "simulated"
    try:
        data = fixtures(args.experiment) if simulated else json.loads(args.input.read_text(encoding="utf-8"))
        args.output.mkdir(parents=True, exist_ok=True)
        if any((args.output / name).exists() for name in ("report.json", "report.md", "unblind.json")):
            parser.error("Use a fresh output directory")
        if args.experiment == "learning-slope":
            result, key = learning_slope(data), None
            if simulated:
                result["DISCLAIMER"] = DISCLAIMER + " Only protocol and statistical formulas are tested."
        else:
            result, key = compare(data, args) if args.experiment == "b-vs-a" else offline(data)
        report = {"mode": args.mode, "experiment": args.experiment, "max_calls": args.max_calls,
                  "scope": DISCLAIMER if simulated else "Role observations or offline checks only.", **result}
        outputs = {"report.json": json.dumps(report, ensure_ascii=False, indent=2), "report.md": markdown(report)}
        if key is not None:
            outputs["unblind.json"] = json.dumps(key, indent=2)
        for name, content in outputs.items():
            with (args.output / name).open("x", encoding="utf-8") as stream:
                stream.write(content)
    except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        parser.error(str(exc))
    print(outputs["report.json"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
