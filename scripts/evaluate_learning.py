#!/usr/bin/env python3
"""Budgeted, tool-free role comparison and zero-call replay of host guardrails."""
import argparse
import json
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


def fixtures(experiment):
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
    parser.add_argument("--experiment", required=True, choices=("b-vs-a", "d0-vs-b"))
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
