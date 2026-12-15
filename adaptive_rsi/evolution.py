import contextlib
from dataclasses import dataclass, fields
import random
import statistics
import hashlib
import json
import math
import os
import re
import shutil
import time
from pathlib import Path

from .config import BUILTIN_PROVIDERS, compatibility, fingerprint, merge, validate
from .gitops import git, repository, snapshot
from .observation import strategy_window, timestamp
from .process import Cancelled, scrub_tree
from .store import decode_object, encode, uid
from .usage_report import HISTORY_CALL_COLUMNS, _history_cost, one_snapshot
from .shadow import _freeze, _plain
from .solver_policy import SolverPolicy, policy_fingerprint, validate_solver_candidate
from .pareto_archive import sync_candidate


FEEDBACK_LABELS = ("false_positive", "confirmed_regression", "rejected")
FEEDBACK_SOURCE_PREFIX = "human:"
# 受控消融沿用 attribution() 的四配置命名，避免报告与试验标签不一致。
ABLATION_CONFIGURATIONS = ("baseline", "strategy_only", "skill_only", "combined")
# 配对试验只有 pass/fail 是结论性结果。insufficient_evidence / error / interrupted /
# 缺失都表示那一臂没有跑成：既不是改进，也不是回归。
CONCLUSIVE_DECISIONS = ("pass", "fail")
PROMOTION_MIN_REPEATS = 2
PROMOTION_SIGN_TEST_ALPHA = 0.05
# 输入签名只收录影响试验执行的 limits：retention_days 等清理参数、旧额度键改动的是
# 运维策略而非实验内容，不应让同一份证据重新付费演化。新增会改变试验结果的 limits
# 键时须同步扩充这里，避免执行参数变化被去重逻辑放过。
EXPERIMENT_LIMITS = ("command_seconds", "max_output_mb", "concurrency", "retries",
                     "min_free_disk_mb", "min_available_memory_mb")
# 技能正文的评估上限：配对试验与消融注入的候选技能、生产检索注入的已验证技能
# （runtime.memories 使用同一数值）都按此截断。提案校验与晋升写库必须共用这个
# 常量，否则晋升会把试验从未覆盖的正文标成「已验证」。
SKILL_CONTENT_LIMIT = 2000


@dataclass(frozen=True)
class FrozenCase:
    family_id: str
    base_sha: str
    requirement_hash: str
    context_snapshot: object
    environment_hash: str
    regression_hash: str
    hidden_judge_hash: str
    knowledge_snapshot: object
    budget_hash: str

    def __post_init__(self):
        for name in ("context_snapshot", "knowledge_snapshot"):
            object.__setattr__(self, name, _freeze(json.loads(json.dumps(getattr(self, name), allow_nan=False))))

    @property
    def digest(self):
        return fingerprint({f.name: _plain(getattr(self, f.name)) for f in fields(self)})

    @classmethod
    def capture(cls, store, project, case, spec, config, overlay):
        from .pipeline import replay_snapshot
        task = {"id": case["id"], "title": spec["task"].splitlines()[0], "body": spec["task"], "evidence": "[]"}
        context, knowledge = replay_snapshot(store, project, task, spec["repository"], spec["base"])
        return cls(case.get("family") or case["id"], spec["base"], fingerprint(spec["task"]), context,
                   fingerprint([config.get("environment"), config.get("sandbox")]), fingerprint(spec["checks"]),
                   fingerprint([spec["base"], spec["checks"], overlay]), knowledge,
                   fingerprint([config.get("limits"), config.get("deadlines")]))

    def verify(self, spec, config):
        overlay = Evolution.overlay_digest(spec.get("overlay"))
        if spec.get("overlay") and overlay is None:
            raise ValueError("Case overlay is unavailable")
        if (spec["base"] != self.base_sha or fingerprint(spec["task"]) != self.requirement_hash
                or fingerprint(spec["checks"]) != self.regression_hash
                or fingerprint([spec["base"], spec["checks"], overlay]) != self.hidden_judge_hash
                or fingerprint([config.get("environment"), config.get("sandbox")]) != self.environment_hash
                or fingerprint([config.get("limits"), config.get("deadlines")]) != self.budget_hash):
            raise ValueError("Frozen case inputs changed")

    def judge(self, evaluator, spec, trial_dir, config, cancel, *, candidate_dir=None):
        """The host supplies the only check list and protected overlay, outside the model workspace."""
        self.verify(spec, config)
        baseline = trial_dir / "baseline"
        if not baseline.exists():
            snapshot(spec["repository"], baseline, self.base_sha)
        if (git(baseline, "rev-parse", "HEAD", local_only=True) != self.base_sha or
                git(baseline, "status", "--porcelain", local_only=True)):
            raise ValueError("Shared judge baseline changed")
        result = evaluator.evaluate_frozen(baseline, (candidate_dir or trial_dir) / "candidate", spec["checks"],
                                           trial_dir / "protected-evaluation", config, cancel,
                                           overlay=spec.get("overlay"))
        self.verify(spec, config)
        return {"decision": result["decision"], "judge_hash": self.hidden_judge_hash,
                "reason": result.get("reason", "Shared host checks"),
                "report": str(trial_dir / "protected-evaluation" / "report.json")}


@dataclass(frozen=True)
class FrozenSolverArm:
    """A host assignment is local to one case, run, policy and isolated workspace."""
    seal: str
    ceiling: int
    before: int
    history_json: str

    @property
    def history(self):
        return json.loads(self.history_json)

    @staticmethod
    def binding(frozen, run, directory, source, policy, config, guide, ceiling, before, history_json):
        return fingerprint([frozen.digest, run["id"], run["project"], run["task"], run["_case_exposure"],
                            str(directory), str(source), policy_fingerprint(policy), config, guide,
                            ceiling, before, history_json])


def paired_bootstrap(trials, weights=None, *, iterations=2000, seed=0, confidence=.95):
    """Weighted paired difference with whole-family percentile resampling."""
    if type(iterations) is not int or iterations < 1 or not 0 < confidence < 1:
        raise ValueError("Invalid bootstrap parameters")
    grouped = {}
    for trial in trials:
        family = trial.get("family") or trial.get("case")
        if not family:
            raise ValueError("Independent family required")
        old, new = (trial.get(key) for key in ("stable", "candidate"))
        if any(arm_decision(arm) not in CONCLUSIVE_DECISIONS or arm.get("no_change") for arm in (old, new)):
            return {"estimate": None, "interval": None, "reason": "inconclusive_pair"}
        grouped.setdefault(family, []).append(int(arm_decision(new) == "pass") - int(arm_decision(old) == "pass"))
    if not grouped:
        return {"estimate": None, "interval": None, "families": 0}
    blocks = []
    for family, changes in sorted(grouped.items()):
        weight = (weights or {}).get(family, 1)
        if type(weight) not in (int, float) or not math.isfinite(weight) or weight <= 0:
            raise ValueError("Expected positive finite family weights")
        blocks.append((weight, statistics.mean(changes)))

    def estimate(sample):
        return math.fsum(w*d for w, d in sample) / math.fsum(w for w, _ in sample)

    rng = random.Random(seed)
    samples = sorted(estimate(rng.choices(blocks, k=len(blocks))) for _ in range(iterations))
    tail = int(iterations * (1 - confidence) / 2)
    return {"estimate": estimate(blocks), "interval": [samples[tail], samples[-1-tail]],
            "confidence": confidence, "families": len(blocks), "iterations": iterations, "seed": seed}


def arm_decision(arm):
    """Return one trial arm's decision, or None when it carries no conclusion.

    ``run_configuration`` 原样记录评估器返回的 ``decision``。早期封存证据里只有布尔
    ``pass``，对这类记录按 True/False 还原 pass/fail，既让旧证据保持原有含义，也不把
    「字段缺失」误判成失败。
    """
    if not isinstance(arm, dict):
        return None
    decision = arm.get("decision")
    if isinstance(decision, str) and decision:
        return decision
    if "decision" in arm:
        # 显式记录了未知取值：这一臂没有可用结论。
        return None
    passed = arm.get("pass")
    return "pass" if passed is True else "fail" if passed is False else None


DEFAULT_PROVIDER_ENV_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "google": "GOOGLE_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "opencode_go": "OPENCODE_API_KEY",
}
# 复现包的完整性校验只覆盖「已导出的文件未被篡改」，不证明包里存在可执行的
# 基线用例：没有 dataset.manifest 的旧候选/手写 ready 行会导出只有 json 的空包，
# manifest 登记但库中缺失的用例也可能没有随包导出。复现侧据此判不可复现，
# 并在限制说明里写明缺了哪些用例。
BUNDLE_NO_CASES = ("Bundle is incomplete: no registered case.json was exported, "
                   "so offline reproduction has no executable baseline")
BUNDLE_MISSING_CASES = "Bundle is incomplete: %d of %d registered dataset cases are missing (%s)"

# 重复抑制签名的失败文本归一化：临时目录、绝对路径、run/case/请求 id、UUID 与
# 时间戳逐实例变化，但同属一类故障；剥掉这些易变成分后同一根因聚成一个签名，
# 不再因每次路径不同而反复触发付费 evolve。规则按宽到窄顺序应用，先吃掉最长片段。
VOLATILE_DETAIL_RULES = [
    (re.compile(r"(?<![\w.:-])(?:\.{1,2})?/(?:[\w.~-]+/?)+"), "<path>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ][0-9:.]+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<ts>"),
    (re.compile(r"\b\d{1,3}:\d{2}(?::\d{2}(?:\.\d+)?)?\b"), "<ts>"),
    (re.compile(r"\b[0-9a-fA-F]{16,}\b"), "<id>"),
    (re.compile(r"\b(?=\w*\d)(?=\w*[A-Za-z])\w{8,}\b"), "<id>"),
    (re.compile(r"\b\d{4,}\b"), "<n>"),
    (re.compile(r"\s+"), " "),
]


def failure_reason_fingerprint(text):
    """Normalize one failure detail string down to its stable shape."""
    normalized = str(text or "")
    for pattern, replacement in VOLATILE_DETAIL_RULES:
        normalized = pattern.sub(replacement, normalized)
    return normalized.strip()


def human_feedback(store, project=None, candidate=None):
    """Read accepted human labels, ignoring unreadable or unsupported rows.

    标签只来自事件日志：损坏的 JSON、未支持的标签或非人工来源都不计入汇总，
    既不中断只读视图，也不能借由事件注入把模型信号当作人工校准依据。
    """
    clause, args = "kind='monitor_feedback'", []
    if project:
        clause += " AND project=?"
        args.append(project)
    labels = []
    for row in store.query("SELECT data FROM events WHERE " + clause, tuple(args)):
        try:
            data = json.loads(row["data"])
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("label") not in FEEDBACK_LABELS:
            continue
        source = data.get("source")
        if not isinstance(source, str) or not source.startswith(FEEDBACK_SOURCE_PREFIX):
            continue
        if candidate is not None and data.get("candidate") != candidate:
            continue
        labels.append(data)
    return labels


@one_snapshot()
def feedback_overview(store, project=None):
    """Read-only summary of human monitoring labels for manual threshold calibration.

    The view reports its own selection bias and never writes candidate evidence,
    sealed trial outcomes or monitoring thresholds. Operators decide separately
    whether a threshold is worth changing after reading these counts.
    """
    rows = human_feedback(store, project)
    labels = {label: sum(row["label"] == label for row in rows) for label in FEEDBACK_LABELS}
    sources = {}
    for row in rows:
        sources[row["source"]] = sources.get(row["source"], 0) + 1
    clause, args = (" WHERE project=?", (project,)) if project else ("", ())
    candidates = {row["id"] for row in store.query("SELECT id FROM candidates" + clause, args)}
    labeled = {row.get("candidate") for row in rows if row.get("candidate")} & candidates
    bias = ("Optional, self-selected human reports; " + str(len(labeled)) + " of " + str(len(candidates)) +
            " candidates carry a label, so unlabeled and unreported failures are invisible; report mix reflects "
            "who chose to label, not a random sample; labels never overwrite sealed trials or monitoring thresholds")
    return {"project": project or None, "read_only": True, "samples": len(rows), "labels": labels,
            "sources": {key: sources[key] for key in sorted(sources)},
            "labeled_candidates": len(labeled), "unlabeled_candidates": len(candidates - labeled),
            "bias": bias, "automatic_threshold_changes": False}


def planned_repeats(evidence):
    plan = evidence.get("preregistered_plan")
    data = plan.get("data") if isinstance(plan, dict) else None
    repeats = data.get("repeats") if isinstance(data, dict) else None
    return repeats if type(repeats) is int and 1 <= repeats <= 1000 else None


def paired_summary(trials, repeats=None):
    families = {}
    unknown = 0
    for trial in trials:
        case = trial.get("case")
        if not isinstance(case, str) or not case:
            unknown += 1
            continue
        family = trial.get("family")
        families.setdefault(family if isinstance(family, str) and family else case, []).append(trial)
    wins = losses = ties = partial = real_wins = 0
    expected = set(range(repeats)) if repeats else None
    no_change = inconclusive = 0
    cohorts = {}
    for family, rows in families.items():
        complete = [row for row in rows if all(isinstance(row.get(v), dict) for v in ("stable", "candidate"))]
        if any(row[v].get("no_change") for row in complete for v in ("stable", "candidate")):
            # 空补丁与 baseline 是同一棵树，记成 win/loss/tie 都会伪造证据。
            no_change += 1
            cohorts[family] = {"source": rows[0].get("source"), "split": rows[0].get("split"),
                               "outcome": "no_change", "repetitions": len(complete)}
            continue
        lost = any(arm_decision(row["stable"]) == "pass" and arm_decision(row["candidate"]) == "fail" for row in complete)
        incomplete = len(complete) != len(rows) or any(
            row.get(key) != rows[0].get(key) for row in rows for key in ("case", "split", "source"))
        if expected is not None:
            incomplete |= (len(rows) != repeats or any(type(row.get("repetition")) is not int for row in rows)
                           or {row["repetition"] for row in rows} != expected)
        if not lost and (incomplete or any(arm_decision(row[v]) not in CONCLUSIVE_DECISIONS
                                           for row in complete for v in ("stable", "candidate"))):
            # 没跑成的臂没有结论，记成 win/tie 也会伪造证据；单独计数便于报告说明原因。
            # 已确认的回归（另一轮 stable=pass、candidate=fail）先计入 loss：同族有一轮
            # 没跑完不能抹掉已有的负证据，否则 losses 归零会把 estimate 抬成 1.0，
            # 与 split_decision() 先判真实回归的结论自相矛盾。
            inconclusive += 1
            cohorts[family] = {"source": rows[0].get("source"), "split": rows[0].get("split"),
                               "outcome": "inconclusive", "repetitions": len(complete),
                               "arms": sorted({str(variant) + ":" + str(arm_decision(row[variant]) or "unknown")
                                               for row in complete for variant in ("stable", "candidate")})}
            continue
        gains = sum(arm_decision(row["stable"]) == "fail" and arm_decision(row["candidate"]) == "pass"
                    for row in complete)
        won = not lost and gains == len(rows)
        mixed = not lost and 0 < gains < len(rows)
        wins += won
        real_wins += won and rows[0].get("source") == "real"
        partial += mixed
        losses += lost
        ties += not gains and not lost
        cohorts[family] = {"source": rows[0].get("source"), "split": rows[0].get("split"),
                           "outcome": "loss" if lost else "win" if won else "partial_win" if mixed else "tie",
                           "repetitions": len(complete)}
    n = wins + losses
    summary = {"wins": wins, "consistent_wins": wins, "partial_wins": partial,
               "any_improvement": wins + partial, "real_consistent_wins": real_wins,
               "losses": losses, "ties": ties, "no_change": no_change, "inconclusive": inconclusive,
               "unit": "independent_case_family", "unknown_identity_trials": unknown,
               "estimate": wins / n if n else None, "cohorts": cohorts}
    if n:
        z = 1.959963984540054
        p = wins / n
        divisor = 1 + z * z / n
        center = (p + z * z / (2 * n)) / divisor
        half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / divisor
        summary["wilson_95"] = [max(0, center - half), min(1, center + half)]
    return summary


def case_spec(case):
    """Decode a stored case spec; a malformed row is skipped, never fatal."""
    try:
        spec = json.loads(case["spec"])
    except (TypeError, ValueError):
        return None
    return spec if isinstance(spec, dict) else None


def case_live(spec):
    """family 占用判定：与 import_case/update_case 共用同一口径——spec 里 active 与
    available 都为真（缺省视为真）时该行仍占住 family 名；任一显式为假即视为非活跃，
    不再参与调度也不占 family 槽位。调用方须先把损坏/非 dict spec 归一化为 {}。"""
    return bool(spec.get("active", True) and spec.get("available", True))


def overlay_available(directory):
    """配置了 overlay 但目录不可用时返回 False；没有配置 overlay 视为可用。

    用例 overlay 位于维护流程会清理的 suite 目录，也可能随工作树或临时导入目录被删除。
    调度路径把这种情况当成「不可用」继续轮转，但封存、执行与结果校验必须显式拒绝：评估器
    应用 overlay 时用 ``os.walk()``，缺失目录只会静默产出空集合，试验会在没有受保护输入的
    情况下照常判定通过。
    """
    if not directory:
        return True
    try:
        return Path(directory).is_dir()
    except (OSError, TypeError, ValueError):
        # 非路径类型的 overlay 同样属于「配置了却不可用」；调度与封存都不能因此崩溃。
        return False


ELIGIBLE_CASE = ("CASE WHEN json_valid(spec) THEN (json_type(spec)='object' "
                 "AND json_type(spec,'$.task')='text' AND json_type(spec,'$.repository')='text' "
                 "AND json_type(spec,'$.base')='text' "
                 "AND (SELECT COUNT(*)=0 OR (COUNT(*)=1 AND MIN(type)='text') "
                 "FROM json_each(spec) WHERE key='source') "
                 "AND (json_type(spec,'$.available') IS NULL OR (EXISTS(SELECT 1 FROM json_each(spec,'$.available')) "
                 "AND json_extract(spec,'$.available') NOT IN (0,''))) "
                 "AND (json_type(spec,'$.active') IS NULL OR (EXISTS(SELECT 1 FROM json_each(spec,'$.active')) "
                 "AND json_extract(spec,'$.active') NOT IN (0,'')))) ELSE 0 END")


@one_snapshot()
def case_counts(store):
    """Count unused live holdout cases independently of cumulative exposure."""
    rows = store.query("SELECT project,split,count(*) AS count,sum(uses) AS uses FROM cases GROUP BY project,split")
    fresh = {}
    for case in store.query("SELECT project,spec FROM cases WHERE split='holdout' AND uses=0 AND " + ELIGIBLE_CASE):
        if overlay_available(case_spec(case).get("overlay")):
            fresh[case["project"]] = fresh.get(case["project"], 0) + 1
    for row in rows:
        if row["split"] == "holdout":
            row["fresh"] = fresh.get(row["project"], 0)
    return rows


def file_digest(path):
    """按 64 KiB 分块计算文件 SHA-256。

    封存包里可能含数据集、二进制或缓存目录；整文件 ``read_bytes()`` 会让峰值内存
    随单个文件大小线性增长（300 MiB 文件即多占约 300 MiB），并与后续复制包体的
    峰值叠加。分块读取的摘要与整文件读取完全一致，但内存占用恒定。
    """
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def sealed_tree(root):
    """清掉用例树里的 git 元数据；删不掉就失败，不导出夹带宿主机路径的包。

    `snapshot()` 写出的 `.git/config` 记录了源仓库的本地绝对路径，而导出端只登记
    工作树文件，`.git` 既不进 `manifest["files"]` 也无法被校验，属于路径泄漏加
    校验盲区；`reproduce_bundle` 只按 `case.json` 的 checks 执行，不需要 git 元
    数据。overlay 由宿主机目录整棵复制，同样可能自带 `.git`，两处都要清理。
    """
    root = Path(root)
    for parent, dirs, files in os.walk(root, followlinks=False):
        for name in list(dirs) + files:
            if name != ".git":
                continue
            item = Path(parent) / name
            if item.is_symlink() or not item.is_dir():
                # gitfile（`gitdir: …`）与符号链接都指向宿主机路径，同样不能留。
                item.unlink()
            else:
                shutil.rmtree(item)
        dirs[:] = [name for name in dirs if name != ".git"]
    if next(root.rglob(".git"), None) is not None:
        raise ValueError("Reproduction bundle cannot contain git metadata")


def sealed_evidence(evidence):
    """就地删掉导出证据里的宿主绝对路径（试验的评估报告路径）。

    ``run_configuration`` 把 ``<state>/experiments/<case>-<rep>/<variant>/evaluation/
    report.json`` 的绝对路径记进每个试验，导出时会带上用户名与状态目录布局；报告
    本身不随包导出，也没有读取方，因此导出副本直接删除该字段，而不是写一个包里
    并不存在的相对路径。只裁剪传入的副本，数据库里的原始证据保持不变。
    """
    if isinstance(evidence, dict):
        for key in list(evidence):
            item = evidence[key]
            if key == "report" and isinstance(item, str) and Path(item).is_absolute():
                del evidence[key]
            else:
                sealed_evidence(item)
    elif isinstance(evidence, list):
        for item in evidence:
            sealed_evidence(item)
    return evidence


def case_stratum(case):
    spec = case_spec(case) or {}
    # 历史数据或绕过 import_case 写入的 spec 可能把 task 存成非字符串；
    # len() 会直接 TypeError，这类用例归入 unknown 层而不是让调度崩溃。
    task = spec.get("task")
    if not isinstance(task, str):
        return ("unknown", "unknown")
    length = len(task)
    source = spec.get("source", "unknown")
    if not isinstance(source, str):
        source = "unknown"
    return (source, "small" if length < 1000 else "medium" if length < 10000 else "large")


def stratum_quotas(sizes, count):
    """Allocate `count` samples across strata in proportion to their populations.

    每个非空层先占 1 个名额（`count` 不少于层数时），剩余名额按各层人口占比
    逐个补给缺口最大的一层；全程用整数缺口计算，结果可复现。配额只取决于
    各层规模与 `count`：换 seed 只会在层内换序，不会改变每层选中数量。
    """
    order = sorted(sizes, key=lambda value: fingerprint({"stratum": value}))
    total = sum(sizes.values())
    count = max(0, min(count, total))
    quotas = {key: 0 for key in order}
    if count <= len(order):
        # 层数多于样本量时按固定 hash 顺序整层选取，保证同样的输入得到同样的层集合。
        for key in order[:count]:
            quotas[key] = 1
        return quotas
    for key in order:
        quotas[key] = 1
    remaining = count - len(order)
    while remaining:
        best = None
        for key in order:
            if quotas[key] >= sizes[key]:
                continue
            deficit = count * sizes[key] - quotas[key] * total
            if best is None or deficit > best[0]:
                best = (deficit, key)
        if best is None:
            break
        quotas[best[1]] += 1
        remaining -= 1
    return quotas


def case_allocation(population, selected):
    """Describe per-stratum population and sampled counts for the sealed plan."""
    sizes, sampled = {}, {}
    for case in population:
        stratum = case_stratum(case)
        sizes[stratum] = sizes.get(stratum, 0) + 1
    for case in selected:
        stratum = case_stratum(case)
        sampled[stratum] = sampled.get(stratum, 0) + 1
    return [{"stratum": list(stratum), "population": sizes[stratum], "sampled": sampled.get(stratum, 0)}
            for stratum in sorted(sizes, key=lambda value: fingerprint({"stratum": value}))]


def select_cases(cases, count, seed, stratum=case_stratum):
    """Pick up to `count` cases with traffic-weighted allocation across strata.

    每层按其在候选总体中的占比获得样本，样本数允许时每层至少 1 个；同一
    `seed` 结果稳定，不同 `seed` 只改变层内挑选顺序，不改变各层配额。
    `stratum` 允许审计复算直接使用封存记录的分层，而不必重建用例 spec。
    """
    strata = {}
    for case in cases:
        strata.setdefault(stratum(case), []).append(case)
    quotas = stratum_quotas({key: len(rows) for key, rows in strata.items()}, count)
    selected = []
    for key in sorted(quotas, key=lambda value: fingerprint({"stratum": value})):
        rows = sorted(strata.get(key, []), key=lambda case: (case["uses"], fingerprint({"id": case["id"], "seed": seed})))
        selected.extend(rows[:quotas[key]])
    return selected


def _stale_running_attempt(attempt):
    """进程在 ``record_attempt(..., "running")`` 后崩溃/中断时，这条记录再也不会被
    终态覆盖：in_flight 一小时后虽变假，signature 匹配却把重复抑制永久锁死。
    与 candidates 预留行同一个 3600s 过期时钟，把过期的 running 记录视为陈旧，
    不计为「已评估过相同输入」，让正常重试路径接管。"""
    if not isinstance(attempt, dict) or attempt.get("status") != "running":
        return False
    started = attempt.get("at")
    return not isinstance(started, (int, float)) or time.time() - started > 3600


class Evolution:
    ROLLBACK_MESSAGES = {
        "restored": "Restored previous stable strategy and invalidated its learned skill",
        "rollback_incompatible_parent": "Previous stable strategy is incompatible with the current configuration; no strategy is active, re-promote it explicitly after restoring the old configuration",
        "rollback_unreadable_parent": "Previous stable strategy has unreadable evidence; no strategy is active until an explicit revalidation",
        "rollback_missing_parent": "Previous stable strategy no longer exists; no strategy is active",
        "rollback_without_parent": "Rolled back the active strategy; no previous stable strategy to restore",
    }

    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        self._plan_keys = {}

    validate_solver_candidate = staticmethod(validate_solver_candidate)

    def load_solver_policy(self, project, identifier):
        row = self.store.one("SELECT diff_json FROM pareto_policies WHERE project=? AND id=? AND kind='solver'",
                             (project, identifier))
        if not row:
            raise ValueError("Unknown solver policy")
        return SolverPolicy.from_json(row["diff_json"])

    def archive_policy(self, project, identifier, kind, diff, families, assignments, *,
                       parent=None, epsilon=0.01, simple_baseline=None, compat_digest=None):
        """Host-supplied frozen assignments are separate from the legacy candidate promotion path."""
        from .pareto_archive import PolicyVersion, archive_policy, policy_metrics
        from .trace_reflection import prefer_simpler_candidate
        if kind == "solver":
            base = self.load_solver_policy(project, parent) if parent else SolverPolicy()
            diff = self.validate_solver_candidate(base, diff).to_dict()
        metrics = policy_metrics(assignments)
        if kind == "reflection" and simple_baseline:
            simple = policy_metrics(simple_baseline["assignments"])
            if prefer_simpler_candidate(simple, metrics):
                diff, metrics = {"rule": simple_baseline["rule"]}, simple
        policy = PolicyVersion(identifier, project, kind, diff, tuple(families),
                               compat_digest or compatibility(self.runtime.config(project)), metrics, parent)
        return archive_policy(self.store, policy, epsilon=epsilon)

    def policy_parents(self, project, digest):
        """Only compatible references enter the proposer. Activation still has a separate human gate."""
        from .pareto_archive import _version, evaluate_frontier, select_parents
        rows = self.store.query("SELECT * FROM pareto_policies WHERE project=? AND compat_digest=? "
                                "AND frontier_status IN ('stable','frontier') ORDER BY updated DESC LIMIT 64",
                                (project, digest))
        groups = {}
        for row in rows:
            version = _version(row)
            groups.setdefault((version.cohort, version.metrics.get("assignment_digest")), []).append(version)
        selected = []
        statuses = {row["id"]: row["frontier_status"] for row in rows}
        for policies in groups.values():
            valid = evaluate_frontier(policies)
            seeds = [v for v in policies if valid[v.id] == "frontier" or
                     statuses[v.id] == "stable" and valid[v.id] == "dominated"]
            if not seeds:
                continue
            root = min(seeds, key=lambda v: (statuses[v.id] != "stable", len(encode(v.diff)), v.id))
            index = {v.id: v for v in seeds}
            for key in select_parents(seeds, valid, root.id):
                selected.append({"id": key, "kind": index[key].kind, "content": index[key].diff,
                                 "status": statuses[key]})
        return sorted(selected, key=lambda row: row["status"] != "stable")[:8]

    def _archive_trials(self, project, candidate, proposal, evidence, parent):
        trials = evidence["trials"]
        evidence["paired_bootstrap"] = paired_bootstrap(trials)
        manifest = {item["case"]: item for item in evidence["dataset"]["manifest"]}
        rows = []
        for trial in trials:
            case = manifest[trial["case"]]
            old, new = trial["stable"], trial["candidate"]
            judged = all(arm.get("judge", {}).get("judge_hash") == case["hidden_judge_hash"] and
                         arm.get("frozen_case") == case["frozen_case"] for arm in (old, new))
            rows.append(dict(family=trial["family"], task_id=trial["case"], version=case["spec"],
                             requirement_hash=case["task"], base_sha=case["base"], checks_hash=case["checks"],
                             hidden_judge_hash=case["hidden_judge_hash"], frozen_case=case["frozen_case"],
                             repetition=trial["repetition"],
                             split=trial["split"], source=trial["source"], calls=new.get("calls"),
                             passed=new.get("pass") if judged else None, baseline_passed=old.get("pass") if judged else None,
                             latency=new.get("seconds"), invalid_interruptions=new.get("invalid_interruptions"),
                             gates_passed=evidence["decision"] == "pass",
                             hard_regressions=evidence["decision"] == "fail"))
        if not rows:
            return
        # A proposer seed is not necessarily the stable version this trial inherited.
        archived_parent = parent if parent and self.store.one(
            "SELECT 1 FROM pareto_policies WHERE project=? AND kind=? AND id=?",
            (project, proposal["kind"], parent)) else None
        status = self.archive_policy(project, candidate, proposal["kind"], proposal,
                                     sorted({row["family"] for row in rows}), rows,
                                     parent=archived_parent, compat_digest=evidence["compatibility"])
        evidence["pareto_policy"] = {"id": candidate, "parent": parent, "status_at_evaluation": status}

    def shadow_compare(self, project, task_id, role, transport, **options):
        """Observational comparison, separate from holdout exposure and promotion."""
        from .pipeline import shadow_compare
        return shadow_compare(self.runtime, project, task_id, role, transport, **options)

    def verify_inputs(self, project, manifest, case_rows=None):
        mismatches = []
        unsampled_mismatches = []
        for item in manifest:
            row = (case_rows.get(item["case"]) if case_rows is not None else
                   self.store.one("SELECT spec,split,family FROM cases WHERE id=? AND project=?", (item["case"], project)))
            try:
                try:
                    spec = json.loads(row["spec"]) if row else {}
                except (TypeError, ValueError):
                    spec = {}
                if not isinstance(spec, dict):
                    spec = {}
                actual = {"spec": fingerprint(spec), "task": fingerprint(spec["task"]),
                          "checks": fingerprint(spec["checks"]),
                          "tree": git(spec["repository"], "rev-parse", spec["base"] + "^{tree}"),
                          "overlay": self.overlay_digest(spec.get("overlay"))}
                changed = [key for key, value in actual.items() if item.get(key) != value]
                changed.extend(key for key in ("split", "family")
                               if key in item and row and item[key] != row[key])
                # 配置了 overlay 却已不可用时，封存值与当前值都可能取不到（同为 None）；
                # 相等不代表输入未变，这类用例必须在封存校验里失败，不能支持晋升。
                if spec.get("overlay") and actual["overlay"] is None:
                    changed = sorted(set(changed) | {"overlay"})
            except (KeyError, ValueError, RuntimeError, OSError):
                changed = ["unavailable"]
            if changed:
                entry = {"case": item["case"], "fields": changed}
                # 封存覆盖 eligible 全集，但付费试验只执行抽样项：未抽中用例在执行窗口内被
                # 例行维护（退休、重分类、overlay 过期）改动时只留档，不作废整轮证据；
                # 抽中项变化仍判无效。无 sampled 标记的旧证据一律按抽中处理，保持严格校验。
                if item.get("sampled", True):
                    mismatches.append(entry)
                else:
                    unsampled_mismatches.append(entry)
        return {"valid": bool(manifest) and not mismatches, "mismatches": mismatches,
                "unsampled_mismatches": unsampled_mismatches}

    @staticmethod
    def verify_plan(sealed, trials):
        data = sealed.get("data", {})
        if fingerprint(data) != sealed.get("sha256"):
            return {"valid": False, "reason": "plan_hash_mismatch"}
        expected = {(sample["id"], sample["split"], repeat)
                    for sample in data.get("samples", []) for repeat in range(data.get("repeats", 0))}
        actual = [(row.get("case"), row.get("split"), row.get("repetition")) for row in trials
                  if "stable" in row and "candidate" in row]
        valid = bool(expected) and set(actual) == expected and len(actual) == len(expected) == len(trials)
        for trial in trials:
            expected_case = data.get("frozen_cases", {}).get(trial.get("case"))
            for name in ("stable", "candidate"):
                arm = trial.get(name) or {}
                if expected_case and isinstance(arm, dict) and arm.get("judge"):
                    judge = arm["judge"]
                    expected_judge = data.get("hidden_judges", {}).get(trial["case"])
                    if (arm.get("frozen_case") != expected_case or judge.get("judge_hash") != expected_judge
                            or judge.get("decision") != arm_decision(arm)):
                        return {"valid": False, "reason": "frozen_case_mismatch"}
        return {"valid": valid, "reason": "complete_preregistered_analysis" if valid else "incomplete_or_unplanned_trials",
                "analysis": "preregistered" if valid else "exploratory", "expected": len(expected), "observed": len(actual)}

    @staticmethod
    def verify_selection(plan):
        """Recompute the sealed sample from the recorded population and seed.

        计划记录 ``selection_seed`` 与每个 split 的 eligible 全集 (id, stratum, uses)，
        审计方可用同一 ``select_cases`` 复算，区分策略抽样与人工挑选。
        """
        data = plan if isinstance(plan, dict) else {}
        seed, population, samples = data.get("selection_seed"), data.get("selection_population"), data.get("samples")
        if not isinstance(seed, str) or not seed:
            return {"valid": False, "reason": "selection_seed_missing"}
        if not isinstance(population, dict) or not isinstance(samples, list):
            return {"valid": False, "reason": "selection_population_missing"}
        allocation = data.get("allocation") if isinstance(data.get("allocation"), dict) else {}
        expected, observed, uses, considered = [], [], [], {}
        for split in ("validation", "holdout"):
            target, rows = allocation.get(split), population.get(split)
            requested = target.get("requested") if isinstance(target, dict) else None
            if not isinstance(rows, list) or type(requested) is not int or requested < 0:
                return {"valid": False, "reason": "selection_population_incomplete", "split": split}
            cases = []
            for row in rows:
                if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                        or type(row.get("uses")) is not int or row["uses"] < 0
                        or not isinstance(row.get("stratum"), list) or len(row["stratum"]) != 2
                        or not all(isinstance(part, str) for part in row["stratum"])):
                    return {"valid": False, "reason": "selection_population_malformed", "split": split}
                cases.append({"id": row["id"], "uses": row["uses"], "stratum": tuple(row["stratum"])})
                considered[(split, row["id"])] = row["uses"]
            picked = select_cases(cases, requested, seed, stratum=lambda case: case["stratum"])
            expected.extend(split + ":" + case["id"] for case in picked)
        for sample in samples:
            if (not isinstance(sample, dict) or sample.get("split") not in ("validation", "holdout")
                    or not isinstance(sample.get("id"), str)):
                return {"valid": False, "reason": "samples_malformed"}
            key = (sample["split"], sample["id"])
            observed.append(sample["split"] + ":" + sample["id"])
            if key in considered and (type(sample.get("prior_uses")) is not int
                                      or sample["prior_uses"] != considered[key]):
                uses.append(sample["split"] + ":" + sample["id"])
        valid = (expected == observed and len(set(observed)) == len(observed) and not uses)
        return {"valid": valid,
                "reason": "recomputed_from_recorded_population" if valid else
                          "sample_prior_uses_mismatch" if uses else "sample_not_rederivable",
                "expected": expected, "observed": observed}

    def update_case(self, project, case, *, active, split=None, source):
        """Retire instead of deleting; exposure identities and all prior uses survive."""
        if type(active) is not bool or not isinstance(source, str) or not source.strip():
            raise ValueError("Lifecycle changes require an explicit state and provenance")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM cases WHERE id=? AND project=?", (case, project)).fetchone()
            if not row:
                raise ValueError("Case not found")
            target = split or row["split"]
            if target not in ("development", "validation", "holdout"):
                raise ValueError("Unknown evaluation split")
            if target == "holdout" and row["split"] != "holdout":
                raise ValueError("A previously classified case cannot become fresh holdout")
            try:
                spec = json.loads(row["spec"] or "{}")
            except (TypeError, ValueError):
                spec = {}
            if not isinstance(spec, dict):
                spec = {}
            history = spec.setdefault("lifecycle", [])
            history.append({"from": row["split"], "to": target, "active": active, "uses": row["uses"],
                            "family": row["family"], "source": source, "created": time.time()})
            spec["active"] = active
            # cases 表有 UNIQUE(project,family) 硬约束：退休行保留行与曝光身份但不再占住
            # family 名，否则同家族修订用例永远无法重新导入（import_case 只按活跃行互斥）。
            # 改名时把原名记入 spec.origin_family；重新激活反向恢复原名而非沿用
            # -retired-<id>——否则原名被替代用例占住后再激活会得到两条同一家族
            # 的活跃行，评估把相关用例当成独立证据。原名被仍活跃行占住时拒绝激活；
            # 占住行已不活跃则当场改名为它释放（与 import_case 事务内复检同一形式）。
            family = row["family"]
            if not case_live(spec):
                if not family.endswith("-retired-" + case):
                    spec.setdefault("origin_family", family)
                    family = family + "-retired-" + case
            else:
                origin = spec.get("origin_family")
                if not isinstance(origin, str) and family.endswith("-retired-" + case):
                    origin = family[: -len("-retired-" + case)]
                if isinstance(origin, str) and origin and origin != family:
                    holder = db.execute("SELECT id,family,spec FROM cases WHERE project=? AND family=?",
                                        (project, origin)).fetchone()
                    if holder and holder["id"] != case:
                        try:
                            holder_spec = json.loads(holder["spec"] or "{}")
                        except (TypeError, ValueError):
                            holder_spec = {}
                        if not isinstance(holder_spec, dict):
                            holder_spec = {}
                        if case_live(holder_spec):
                            raise ValueError("Original family occupied by a live replacement case")
                        if not holder["family"].endswith("-retired-" + holder["id"]):
                            db.execute("UPDATE cases SET family=? WHERE id=?",
                                       (holder["family"] + "-retired-" + holder["id"], holder["id"]))
                    spec.pop("origin_family", None)
                    family = origin
            db.execute("UPDATE cases SET split=?,family=?,spec=? WHERE id=?",
                       (target, family, encode(spec), case))
            db.execute("INSERT INTO events(project,kind,message,data,created) VALUES (?,?,?,?,?)",
                       (project, "case_lifecycle", "Evaluation case retired or reclassified; exposure retained",
                        encode({**history[-1], "case": case, "released_family": family}), time.time()))

    def eligible_cases(self, project, limit):
        """Fresh-enough cases for one experiment, filtered inside SQLite in one query.

        通常与逐行 json.loads 过滤等价：损坏 spec 与缺失/空/假值字段的行被跳过；
        available/active 缺省视为 True，标量、对象或 "0" 这类非布尔值视为不可用。
        CASE WHEN json_valid 先行，保证 json_type/json_each 永不求值于损坏 JSON；有效对象中的重复顶层 source 键也被刻意排除。
        """
        return self.store.query("SELECT * FROM cases WHERE project=? AND uses<? AND split IN ('validation','holdout') "
                                "AND " + ELIGIBLE_CASE + " ORDER BY created,id", (project, limit))

    def record_feedback(self, candidate, label, source, run=None, note=""):
        if label not in ("false_positive", "confirmed_regression", "rejected") or not source or not source.startswith("human:"):
            raise ValueError("Feedback requires a supported label and human provenance")
        row = self.store.one("SELECT project FROM candidates WHERE id=?", (candidate,))
        if not row:
            raise ValueError("Candidate not found")
        self.store.event("monitor_feedback", "Optional human monitoring label", row["project"], run,
                         {"candidate": candidate, "label": label, "source": source, "note": note[:4000]})
        return self.feedback_summary(candidate)

    def feedback_overview(self, project=None):
        return feedback_overview(self.store, project)

    def feedback_summary(self, candidate):
        rows = human_feedback(self.store, candidate=candidate)
        sources = {}
        for row in rows:
            sources[row["source"]] = sources.get(row["source"], 0) + 1
        return {"samples": len(rows), "labels": {label: sum(row["label"] == label for row in rows)
                for label in FEEDBACK_LABELS}, "sources": {key: sources[key] for key in sorted(sources)},
                "read_only": True,
                "bias": "Optional, self-selected human reports; not representative and never overwrite sealed trials",
                "automatic_threshold_changes": False}

    @staticmethod
    def attribution(rows):
        """把四配置结果折算成描述性归因，不做任何自动因果推断。

        前置不变量：``combined`` 行必须来自真正注入了候选技能的初筛候选，
        ``baseline``/``strategy_only``/``skill_only`` 是同一输入上的对照。
        只有在这个前提下 ``strategy_wins``/``skill_wins`` 才表示单因子边际收益，
        ``interaction_only`` 才表示「只有两者同时生效才通过」；若初筛候选仍按
        strategy_only 运行，采样条件会把 strategy_only 锁成恒真，使
        interaction_only 永远为空。
        """
        groups = {}
        variants = {"baseline", "strategy_only", "skill_only", "combined"}
        for row in rows:
            decision = arm_decision(row)
            if not row.get("input") or row.get("variant") not in variants or decision not in CONCLUSIVE_DECISIONS:
                return {"state": "insufficient_evidence", "reason": "All four arms require a pass or fail decision"}
            if row.get("no_change"):
                # 空补丁的变体与 baseline 是同一棵树，任何“胜出”都来自空转而非被测因素。
                return {"state": "insufficient_evidence", "no_change": True,
                        "reason": "A variant produced no code changes; an empty patch cannot be attributed"}
            group = groups.setdefault(row["input"], {})
            if row["variant"] in group:
                return {"state": "insufficient_evidence"}
            group[row["variant"]] = decision == "pass"
        if not groups or any(set(group) != variants for group in groups.values()):
            return {"state": "insufficient_evidence", "reason": "Four matched configurations required"}
        return {"state": "complete", "samples": len(groups),
                "strategy_wins": [key for key, group in groups.items() if not group["baseline"] and group["strategy_only"]],
                "skill_wins": [key for key, group in groups.items() if not group["baseline"] and group["skill_only"]],
                "interaction_only": [key for key, group in groups.items() if group["combined"] and not any(group[v] for v in variants - {"combined"})],
                "limitation": "Descriptive matched outcomes; no causal attribution without controlled execution"}

    def experiment_config(self, candidate_row, evidence):
        """Configuration of the sealed experiment run for export-time metadata.

        The recorded run configuration is authoritative; candidates without a
        stored run fall back to the current project configuration.
        """
        run_id = evidence.get("run") if isinstance(evidence, dict) else None
        if isinstance(run_id, str) and run_id:
            run_row = self.store.one("SELECT config FROM runs WHERE id=?", (run_id,))
            if run_row:
                try:
                    config = json.loads(run_row["config"])
                except (TypeError, ValueError):
                    config = None
                if isinstance(config, dict):
                    return config
        try:
            config = self.runtime.config(candidate_row["project"])
        except Exception:
            return {}
        return config if isinstance(config, dict) else {}

    @staticmethod
    def provider_requirements(config):
        """Non-secret provider requirements: provider id plus credential env var name.

        Mirrors readiness semantics by incorporating built-in providers. Upstream
        providers map deterministically to standard credential environment
        variables unless overridden; login-based or local providers carry an
        empty env_key.
        """
        if not isinstance(config, dict):
            return []
        builtin_providers = {
            p["id"]: p for p in BUILTIN_PROVIDERS if isinstance(p, dict) and p.get("id")
        }
        configured = {p.get("id"): p for p in (config.get("providers") or []) if isinstance(p, dict)}
        providers = {**builtin_providers, **configured}
        requirements = []
        seen = set()
        models = config.get("models")
        routes = models.values() if isinstance(models, dict) else []
        for route in routes:
            if not isinstance(route, dict):
                continue
            for item in [route, route.get("fallback")]:
                if not isinstance(item, dict):
                    continue
                provider_id = item.get("provider", "openai")
                if not isinstance(provider_id, str) or provider_id in seen:
                    continue
                seen.add(provider_id)
                if provider_id in providers:
                    entry = providers[provider_id]
                    env_key = entry.get("env_key")
                    if isinstance(env_key, str):
                        requirements.append({"id": provider_id, "env_key": env_key})
                    else:
                        requirements.append({"id": provider_id, "env_key": DEFAULT_PROVIDER_ENV_KEYS.get(provider_id, "")})
                elif provider_id in DEFAULT_PROVIDER_ENV_KEYS:
                    requirements.append({"id": provider_id, "env_key": DEFAULT_PROVIDER_ENV_KEYS[provider_id]})
                else:
                    requirements.append({"id": provider_id, "env_key": ""})
        return requirements
    @staticmethod
    def validate_proposal(proposal):
        """校验模型提案结构与必需字段：必须是字典且包含合法 kind、非空 guidance 及 triggers 列表。"""
        if not isinstance(proposal, dict) or "kind" not in proposal:
            return False, "Model proposal must be an object with kind and content"
        if proposal.get("kind") not in ("strategy", "meta_strategy", "adapter"):
            return False, "Model proposal kind must be strategy, meta_strategy, or adapter"
        guidance = proposal.get("guidance")
        if not isinstance(guidance, str) or not guidance.strip():
            return False, "Model proposal guidance must be a non-empty string"
        # 试验只注入前 SKILL_CONTENT_LIMIT 个字符；更长正文的尾部永远不会被评估，
        # 因此直接拒绝，不把未经试验覆盖的内容晋升为已验证技能。
        if len(guidance) > SKILL_CONTENT_LIMIT:
            return False, "Model proposal guidance exceeds %d characters" % SKILL_CONTENT_LIMIT
        if not isinstance(proposal.get("triggers"), list):
            return False, "Model proposal triggers must be a list"
        return True, ""

    @staticmethod
    def ablation_required(proposal):
        """策略候选同时写入可检索技能；引导与触发词都非空时两者才会共同生效。

        triggers 为空的候选不写技能行（检索永远不会命中），报告无从区分两个
        模块，因此也不排入消融，保留原来的 insufficient_evidence。
        """
        if not isinstance(proposal, dict) or proposal.get("kind") not in ("strategy", "meta_strategy", "adapter"):
            return False
        guidance = proposal.get("guidance")
        triggers = proposal.get("triggers")
        return (isinstance(guidance, str) and bool(guidance.strip()) and isinstance(triggers, list) and
                any(isinstance(trigger, str) and trigger.strip() for trigger in triggers))

    @staticmethod
    def skill_relevant(triggers, text):
        """与 runtime.memories 相同的字面量触发规则，用于挑选真正会命中技能的输入。"""
        lower = (text or "").lower()
        # 与 runtime.memories 逐字一致：先按 strip 过滤空触发词，再按原样小写匹配，
        # 否则带有空白字符的触发词会在消融里命中、在真实检索里命中不了。
        return any(trigger.lower() in lower for trigger in triggers
                   if isinstance(trigger, str) and trigger.strip())

    @staticmethod
    def candidate_skill(candidate, proposal, now=None):
        """构造候选提案对应的临时技能对象，用于初筛配对评估与受控消融。"""
        guidance = proposal.get("guidance", "") if isinstance(proposal, dict) else ""
        triggers = proposal.get("triggers", []) if isinstance(proposal, dict) else []
        return {"content": str(guidance)[:SKILL_CONTENT_LIMIT],
                "evidence": {"candidate": candidate, "ablation": True},
                "triggers": [trigger for trigger in triggers if isinstance(trigger, str)],
                "created": time.time() if now is None else now}

    def ablate(self, project, directory, run, config, current, proposal, candidate, trials, frozen_cases=None):
        """在出现组合收益的输入上补跑 strategy_only 与 skill_only 两种配置。

        配对试验已经按同一输入执行过 baseline（旧策略+旧技能）与 combined
        （新策略+候选技能），因此只补跑缺少的两种单因子配置，并把四行结果交给
        attribution()。任何缺口都保留 insufficient_evidence，不自动归因。
        """
        record = {"state": "insufficient_evidence", "configurations": list(ABLATION_CONFIGURATIONS),
                  "scope": "validation inputs with a demonstrated joint gain", "sampled": 0,
                  "rows": [], "trials": [], "partial": False,
                  "attribution": {"state": "insufficient_evidence",
                                  "reason": "Controlled ablation has not run"},
                  "limitation": "Descriptive matched outcomes on sampled inputs; the learned skill is injected "
                                "only where its triggers match; no automatic attribution"}
        limit = config["evolution"].get("ablation_cases", 0)
        if not limit:
            record["reason"] = "Controlled ablation is disabled (evolution.ablation_cases=0)"
            return record
        wins, seen = [], set()
        for trial in trials:
            # 按输入去重：attribution 要求每个输入各配置恰有一行，同一案例的多次重复
            # 若都补跑会生成重复配置行，使四配置比较永久停在 insufficient_evidence。
            case = trial.get("case")
            if (trial.get("split") != "validation" or case in seen or
                    arm_decision(trial.get("stable", {})) != "fail" or
                    arm_decision(trial.get("candidate", {})) != "pass" or
                    trial.get("stable", {}).get("no_change") or
                    trial.get("candidate", {}).get("no_change")):
                # 空转变体没有可比较的收益；没有结论的臂（评估器不可用/异常）也不能作为消融输入。
                continue
            seen.add(case)
            wins.append(trial)
        if not wins:
            record["reason"] = "No joint validation gain was observed, so no ablation input was scheduled"
            return record
        skill = self.candidate_skill(candidate, proposal)
        guide = [c for c in current if c["kind"] != proposal["kind"]] + [
            {"kind": proposal["kind"], "content": proposal}]
        # 技能因素是上线时的整套替换。strategy_only 沿用旧技能，skill_only 与 combined 一致。
        baseline_ids = {c["id"] for c in current if c.get("id")}
        retained_ids = {c["id"] for c in current if c.get("id") and c["kind"] != proposal["kind"]}
        error, invisible = None, False
        try:
            for trial in wins:
                if len({row["input"] for row in record["rows"]}) >= limit:
                    break
                row = self.store.one("SELECT * FROM cases WHERE id=? AND project=?", (trial["case"], project["id"]))
                spec = case_spec(row) if row else None
                if spec is None or not self.skill_relevant(proposal["triggers"], spec.get("task", "")):
                    continue
                # 候选技能必须在生产检索（runtime.memories → context.related）下可见，
                # 否则 skill_only 与 baseline 实际相同，四行结果只是在为看不见的技能报数。
                if not self.skill_retrievable(project["id"], spec.get("task", ""), skill, retained_ids):
                    invisible = True
                    continue
                if self.runtime.is_cancelled(run):
                    raise Cancelled("Evolution cancelled")
                if frozen_cases:
                    row["_frozen"] = frozen_cases[trial["case"]]
                strategy_only = self.run_configuration(run, project, row, spec, "strategy_only", trial["repetition"],
                                                       guide, directory, candidate, config, branch="ablation",
                                                       experiment_skills=None, baseline_ids=baseline_ids)
                if self.runtime.is_cancelled(run):
                    raise Cancelled("Evolution cancelled")
                skill_only = self.run_configuration(run, project, row, spec, "skill_only", trial["repetition"],
                                                    current, directory, candidate, config, branch="ablation",
                                                    experiment_skills=[skill], baseline_ids=retained_ids)
                for variant, arm in (("baseline", trial["stable"]), ("strategy_only", strategy_only),
                                     ("skill_only", skill_only), ("combined", trial["candidate"])):
                    decision = arm_decision(arm)
                    record["rows"].append({"input": trial["case"], "variant": variant, "decision": decision,
                                           "pass": decision == "pass" if decision in CONCLUSIVE_DECISIONS else None,
                                           "no_change": arm.get("no_change", False)})
                record["trials"].append({"case": trial["case"], "repetition": trial["repetition"],
                                         "strategy_only": strategy_only, "skill_only": skill_only})
        except Cancelled:
            raise
        except Exception as exc:
            error = "Controlled ablation did not complete: " + str(exc)[:300]
        record["sampled"] = len({row["input"] for row in record["rows"]})
        if error:
            # 后续输入抛异常时已完成的四行只是部分证据，不能因为 attribution() 能
            # 凑齐一个输入就报 complete；晋升评审引用同一份不足证据。
            record["state"] = "insufficient_evidence"
            record["attribution"] = {"state": "insufficient_evidence", "reason": error}
            record["reason"] = error
            record["partial"] = bool(record["rows"])
        else:
            record["attribution"] = self.attribution(record["rows"])
            record["state"] = record["attribution"].get("state", "insufficient_evidence")
            if record["state"] != "complete":
                record["reason"] = (record["attribution"]["reason"] if record["rows"] and record["attribution"].get("reason") else
                                    "Four matched configurations are unavailable for the sampled inputs; " +
                                    ("the candidate skill is not visible under production retrieval" if invisible
                                     else "the learned skill may not be retrieved by any sampled task"))
        return record

    def skill_retrievable(self, project, text, skill, active_ids=None):
        """候选技能是否能被生产检索选中（与晋升后真实任务同一条 related() 规则）。"""
        evidence = skill.get("evidence", {})
        retrieved = self.runtime.memories(project, text, extra=[skill], active_ids=active_ids)
        return any(item.get("evidence", {}).get("candidate") == evidence.get("candidate") and
                   item.get("evidence", {}).get("ablation") for item in retrieved)

    def export_bundle(self, candidate, destination):
        """Export sealed local inputs, never credentials or arbitrary evidence paths."""
        row = self.store.one("SELECT * FROM candidates WHERE id=?", (candidate,))
        if not row:
            raise ValueError("Candidate not found")
        root = Path(destination)
        root.mkdir(parents=True, exist_ok=False)
        try:
            evidence = json.loads(row["evidence"] or "{}")
        except (TypeError, ValueError):
            evidence = {}
        if not isinstance(evidence, dict):
            evidence = {}
        # 试验记录带有宿主状态目录下的 report 绝对路径；封存包用于跨机器分享，
        # 只保留判定字段，路径不进包（本地候选证据仍保留完整路径）。
        evidence = sealed_evidence(evidence)
        try:
            # 非机密 provider 需求随包导出：只记录 provider id 与所需环境变量名，不含密钥值。
            # 证据中已登记的列表逐项裁剪为 {id, env_key}，任何多余字段（可能夹带密钥值）
            # 一律丢弃；未登记时才从实验 run 配置计算。
            providers_meta = evidence.get("providers")
            if isinstance(providers_meta, list):
                evidence["providers"] = [
                    {"id": item.get("id") if isinstance(item.get("id"), str) else "",
                     "env_key": item.get("env_key") if isinstance(item.get("env_key"), str) else ""}
                    for item in providers_meta if isinstance(item, dict)]
            else:
                evidence["providers"] = self.provider_requirements(self.experiment_config(row, evidence))
            (root / "evidence.json").write_text(encode(evidence), encoding="utf-8")
            (root / "candidate.json").write_text(row["content"], encoding="utf-8")
            limitations = ["Credentials are excluded; external services, model availability and host tools must be supplied independently",
                           "Integrity verification is not proof of isolated-machine reproduction"]
            # 每个 manifest 条目都登记身份；只有实际抽中执行的用例才封存工作树。
            # 封存清单覆盖 eligible 全集，但未抽中项从未运行；逐项复制同一
            # (repository, base) 的完整工作树只会让包体按候选集线性膨胀（N 份相同副本），
            # 审计所需的 tree/spec 指纹仍由 evidence.json 的 manifest 与这里的身份条目
            # 保留。无 sampled 标记的旧证据按抽中处理，与 verify_inputs 同口径。
            entries = []
            unsampled = 0
            for item in evidence.get("dataset", {}).get("manifest", []):
                if item["case"] != Path(item["case"]).name or item["case"] in (".", ".."):
                    raise ValueError("Invalid sealed case identity")
                sampled = bool(item.get("sampled", True))
                entry = {"case": item["case"], "split": item.get("split"), "tree": item.get("tree"),
                         "sampled": sampled, "exported": False}
                entries.append(entry)
                if not sampled:
                    unsampled += 1
                    continue
                case = self.store.one("SELECT spec FROM cases WHERE id=? AND project=?", (item["case"], row["project"]))
                if not case:
                    limitations.append("Missing case " + item["case"])
                    continue
                try:
                    spec = json.loads(case["spec"] or "{}")
                except (TypeError, ValueError):
                    spec = None
                if not isinstance(spec, dict) or not spec.get("repository") or not spec.get("base"):
                    limitations.append("Unreadable case " + item["case"])
                    continue
                target = root / "cases" / item["case"]
                target.mkdir(parents=True)
                # 同一个 tree 的抽中用例共用一份仓库基线：tree 哈希由 git 现算，
                # N 份完全相同的检出只会让包体、清单和逐文件校验按样本数放大，
                # 对校验没有增量信息。case.json 记相对路径指过去，接收方仍按
                # 用例目录定位各自的树，不必猜包内固定目录名。
                tree = git(spec["repository"], "rev-parse", spec["base"] + "^{tree}")
                shared = root / "repositories" / tree
                if not shared.exists():
                    snapshot(spec["repository"], shared, spec["base"])
                    # bundle 只封存工作树文件：snapshot 写出的 .git 既含 origin 指向的宿主机
                    # suite 绝对路径（本地路径泄漏），又因不入 manifest 成为校验盲区，且
                    # 对象库白白增大包体。reproduce_bundle 只按 case.json 的 checks 执行，
                    # 不依赖 git 元数据，导出时整棵删除；删不干净即失败而不是照常导出。
                    sealed_tree(shared)
                if spec.get("overlay"):
                    scrub_tree(spec["overlay"])
                    shutil.copytree(spec["overlay"], target / "overlay", symlinks=True)
                    # overlay 是宿主机目录，同样可能自带 .git：留下会把宿主机路径带进
                    # 包体，并让 verify_bundle 把刚导出的包判为失效。
                    sealed_tree(target / "overlay")
                spec = {**spec, "repository": Path(os.path.relpath(shared, target)).as_posix(),
                        "overlay": "overlay" if spec.get("overlay") else None}
                (target / "case.json").write_text(encode(spec), encoding="utf-8")
                entry["exported"] = True
            if unsampled:
                limitations.append(f"{unsampled} unsampled case(s) are recorded by identity only; "
                                   "their working trees are not sealed in this bundle")
            files = {}
            for path in sorted(root.rglob("*")):
                if ".git" in path.relative_to(root).parts:
                    # 用例树导出前已由 sealed_tree 清空 git 元数据；这里再出现只能是
                    # 删除失败或有人绕过导出路径。此时拒绝导出，而不是把 .git 排除在
                    # 哈希之外、留下一个既泄漏宿主机路径又无法校验的包。
                    raise ValueError("Reproduction bundle cannot contain git metadata")
                if path.is_symlink():
                    raise ValueError("Reproduction bundles require regular files")
                if path.is_file():
                    files[path.relative_to(root).as_posix()] = file_digest(path)
            # `cases` 是解包方的索引：条目身份与 evidence.json 的 dataset.manifest 同源，
            # 后者随 files 逐文件校验；未导出条目没有本地副本可校验，只登记身份。
            manifest = {"version": 2, "files": files, "cases": entries, "limitations": limitations}
            (root / "bundle.json").write_text(encode(manifest), encoding="utf-8")
            return manifest
        except Exception:
            shutil.rmtree(root)
            raise

    @staticmethod
    def verify_bundle(directory):
        import os
        root = Path(directory).resolve()
        manifest = json.loads((root / "bundle.json").read_text(encoding="utf-8"))
        files = manifest["files"]
        mismatches = []
        for relative, digest in files.items():
            path = root / relative
            if Path(relative).is_absolute() or ".." in Path(relative).parts or any(p.is_symlink() for p in [path] + list(path.parents)):
                mismatches.append(relative)
            elif not path.is_file() or file_digest(path) != digest:
                mismatches.append(relative)
        # 反向检查：磁盘上存在但未登记的文件同样是包被改动的证据。逐项比对登记摘要
        # 只能证明"登记过的文件没变"，无法证明"包里只有登记过的文件"：
        # sitecustomize.py / conftest.py / .pth 这类未登记文件不改动任何摘要，却会在
        # 复现执行检查时改变结果。bundle.json 写于摘要计算之后，是唯一允许的未登记
        # 文件；.git 不随包导出，出现即属注入，记为未登记条目且不展开其内部对象。
        for parent, dirs, names in os.walk(root, followlinks=False):
            base = Path(parent)
            for name in list(dirs):
                path = base / name
                if path.is_symlink() or name == ".git":
                    mismatches.append(path.relative_to(root).as_posix())
                    dirs.remove(name)
            dirs.sort()
            for name in sorted(names):
                path = base / name
                relative = path.relative_to(root).as_posix()
                if relative == "bundle.json" and not path.is_symlink():
                    continue
                if relative not in files:
                    mismatches.append(relative)
        return {"valid": not mismatches, "mismatches": mismatches, "limitations": manifest.get("limitations", [])}

    @staticmethod
    def reproduce_bundle(directory, env=None, which=None, required_credentials=None, run_checks=False,
                         timeout_seconds=None):
        """Inspect and verify offline reproduction readiness for a sealed bundle.

        Verifies input integrity, requires at least one exported case with every
        registered dataset case present, and itemizes all missing tool
        dependencies and credentials without failing fast on the first missing
        requirement.

        ``timeout_seconds`` is the default budget for checks that do not declare
        their own ``timeout_seconds``; it defaults to the evaluator's 300 s so a
        check the evaluation side accepts is not killed early offline.
        """
        import math
        import os
        import shutil
        import subprocess

        root = Path(directory).resolve()
        bundle_file = root / "bundle.json"
        if not bundle_file.is_file():
            return {
                "valid": False,
                "integrity": {"valid": False, "mismatches": ["bundle.json"]},
                "cases": {"exported": [], "registered": [], "missing": []},
                "dependencies": {"available": [], "missing": []},
                "credentials": {"available": [], "missing": []},
                "limitations": ["Missing bundle.json: target is not a valid reproduction bundle directory"],
                "reproducible": False,
                "checks_executed": 0,
                "checks_failed": 0,
                "checks_passed": None,
                "executed_checks": [],
            }

        try:
            integrity = Evolution.verify_bundle(root)
        except Exception as exc:
            integrity = {"valid": False, "mismatches": [f"bundle.json: {exc}"], "limitations": []}

        manifest = {}
        try:
            manifest = json.loads(bundle_file.read_text(encoding="utf-8"))
        except Exception:
            pass
        # bundle.json 可能是合法的 JSON 标量/数组而非对象：manifest.get 会抛
        # AttributeError，这里显式拒绝并归入完整性失败之外的输入错误。
        if not isinstance(manifest, dict):
            raise ValueError("bundle.json must contain a JSON object manifest")

        limitations = list(manifest.get("limitations") or integrity.get("limitations") or [])

        evidence = {}
        if (root / "evidence.json").is_file():
            try:
                evidence = json.loads((root / "evidence.json").read_text(encoding="utf-8"))
            except Exception:
                pass

        env_dict = os.environ if env is None else env
        path_env = env["PATH"] if (env is not None and "PATH" in env) else os.environ.get("PATH")
        lookup = which or shutil.which

        available_tools = []
        missing_tools = []

        # 1. VCS dependency (git) is derived from registered checks, not assumed.
        # bundle 明确不含 .git（sealed_tree 导出时整棵删除，残留即判篡改），复现只按
        # case.json 的 checks 执行，不需要 VCS 元数据。只有某个登记检查的 argv[0] 为
        # git 时才把宿主 git 计入必需项；未被引用时只记录可用性，缺失既不参与
        # reproducible 判定，也不阻止 --run-checks 执行其它可运行的检查。
        git_found = lookup("git", path=path_env) if path_env else lookup("git")
        git_referenced = False

        # 2. Inspect case check dependencies across verified manifest entries only.
        # 未登记的用例目录一律不读、不执行；用例路径出现符号链接则按 verify_bundle
        # 同一套规则判 integrity 失效（防 verify 与读取之间被调包）。
        # 先按 bundle.json 自身登记的 cases/<id>/case.json 统计「随包导出的用例」：
        # 空包与缺包即便 integrity 有效，也没有可执行的离线基线。
        files = manifest.get("files")
        exported_cases = []
        if isinstance(files, dict):
            for relative in sorted(files):
                parts = Path(relative).parts
                if len(parts) == 3 and parts[0] == "cases" and parts[2] == "case.json":
                    exported_cases.append(parts[1])
        registered_cases = []
        dataset = evidence.get("dataset") if isinstance(evidence, dict) else None
        if isinstance(dataset, dict) and isinstance(dataset.get("manifest"), list):
            for item in dataset["manifest"]:
                if not isinstance(item, dict):
                    continue
                # 未抽中执行的条目（sampled=false）只登记身份、不封存工作树，
                # 不属于必须随包导出的基线；无标记的旧证据按抽中处理。
                if not item.get("sampled", True):
                    continue
                case_id = item.get("case")
                if isinstance(case_id, str) and case_id not in registered_cases:
                    registered_cases.append(case_id)
        missing_cases = [case_id for case_id in registered_cases if case_id not in exported_cases]
        case_items = []
        invalid_cases = []
        if integrity.get("valid"):
            if isinstance(files, dict):
                for relative in sorted(files):
                    parts = Path(relative).parts
                    if len(parts) != 3 or parts[0] != "cases" or parts[2] != "case.json":
                        continue
                    case_json = root.joinpath(*parts)
                    if any(p.is_symlink() for p in [case_json] + list(case_json.parents)):
                        invalid_cases.append(relative)
                        continue
                    try:
                        spec = json.loads(case_json.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        invalid_cases.append(relative)
                        continue
                    if isinstance(spec, dict):
                        case_items.append((parts[1], case_json.parent, spec))
                # 未登记的用例目录与符号链接条目按 verify_bundle 同一规则判失效：
                # 只做存在性检查，不读取其内容，更不执行。
                cases_dir = root / "cases"
                if cases_dir.is_dir():
                    for entry in sorted(cases_dir.iterdir()):
                        if entry.is_symlink():
                            invalid_cases.append(f"cases/{entry.name}")
                        elif (entry / "case.json").is_file() and f"cases/{entry.name}/case.json" not in files:
                            invalid_cases.append(f"cases/{entry.name}/case.json")
            if invalid_cases:
                integrity = {**integrity, "valid": False,
                             "mismatches": list(integrity.get("mismatches", [])) + invalid_cases}
                case_items = []

        # 检查规格先做结构校验，供依赖扫描、限制说明和执行路径共用：argv 不是
        # 非空字符串数组时，依赖扫描会静默跳过、subprocess 又会把整个字符串当
        # 可执行文件名（FileNotFoundError 被吞成一条 error）；cwd 为绝对路径或
        # 含 .. 时，执行会落到一次性副本之外。两者都属于畸形规格，必须显式记录。
        def check_spec_error(check):
            argv = check.get("argv")
            if (not isinstance(argv, list) or not argv
                    or not all(isinstance(arg, str) for arg in argv)):
                return "argv is not a non-empty list of strings"
            # argv[0] 是可执行名，空串必然启动失败；其后的参数允许空字符串，
            # 与 config.py 的规格校验和 subprocess 直接执行的行为保持一致。
            if not argv[0]:
                return "argv[0] is an empty executable name"
            cwd = check.get("cwd", ".")
            if (not isinstance(cwd, str) or not cwd
                    or Path(cwd).is_absolute() or ".." in Path(cwd).parts):
                return "cwd is not a relative path inside the case"
            return None

        malformed_checks = []
        for case_id, case_entry, spec in case_items:
            checks = spec.get("checks")
            if not isinstance(checks, list):
                malformed_checks.append(f"Case {case_id}: checks is not a list")
                continue
            for i, check in enumerate(checks):
                if not isinstance(check, dict):
                    malformed_checks.append(f"Case {case_id}: checks[{i}] is not an object")
                    continue
                error = check_spec_error(check)
                if error:
                    malformed_checks.append(f"Case {case_id}: checks[{i}] {error}")

        # case.json 的 repository/overlay 是相对用例目录的路径。新包把同 tree 的
        # 仓库基线去重到 repositories/<tree>/，旧包（"repository"）仍按用例目录
        # 解析，两种布局都要能定位。解析结果必须留在 bundle 内：绝对路径、../
        # 或符号链接把目录指到包外时一律当缺失，交给调用方记录失败，不读取包外内容。
        def sealed_dir(case_entry, value, fallback):
            value = value if isinstance(value, str) and value else fallback
            try:
                path = (case_entry / value).resolve()
            except (OSError, RuntimeError):
                return None
            if root not in path.parents:
                return None
            return path if path.is_dir() else None

        invalid_overlays = {}
        for case_id, case_entry, spec in case_items:
            declared = spec.get("overlay")
            if declared is not None and (not isinstance(declared, str) or not declared
                                         or sealed_dir(case_entry, declared, None) is None):
                invalid_overlays[case_id] = "overlay is missing or escapes the bundle"

        # argv[0] 含路径分隔符且不是绝对路径时，subprocess 按检查 cwd（一次性副本
        # 内）解析，不是宿主 PATH 查询：必须到用例 repository/overlay 里定位。否则
        # 包内自带的 ./run.sh 会被 which() 按宿主进程当前目录判成缺工具，整包检查
        # 随之全部跳过，失败原因还会指向宿主环境。绝对路径仍指宿主文件，照旧处理。
        def bundle_executable(case_entry, spec, check, cmd):
            relative = Path(check.get("cwd", ".")) / cmd
            for value, fallback in ((spec.get("overlay"), "overlay"),
                                    (spec.get("repository"), "repository")):
                root_dir = sealed_dir(case_entry, value, fallback)
                if root_dir is None:
                    continue
                try:
                    target = (root_dir / relative).resolve()
                except (OSError, RuntimeError):
                    continue
                if root_dir not in target.parents:
                    continue
                # overlay 叠在 repository 之上：同名文件以 overlay 为准，存在但不是
                # 可执行文件时不能再回退到 repository 的旧版本。
                if target.is_file():
                    return target if os.access(target, os.X_OK) else None
            return None

        def bundle_command(cmd):
            return (not os.path.isabs(cmd)
                    and (os.sep in cmd or (os.altsep is not None and os.altsep in cmd)))

        seen_tools = {}
        seen_bundle = {}
        for case_id, case_entry, spec in case_items:
            checks = spec.get("checks")
            if not isinstance(checks, list):
                continue
            for check in checks:
                # checks 可能是字符串/数字等非对象条目：check.get 会抛
                # AttributeError，bundle 内容不可信，逐条跳过。畸形规格已在上面
                # 记录，不进入依赖清单（否则会按半截 argv 报出误导性的缺工具）。
                if not isinstance(check, dict) or check_spec_error(check):
                    continue
                argv = check.get("argv")
                cmd = argv[0]
                if cmd == "git":
                    git_referenced = True
                check_name = check.get("name", "check")
                # 同一个相对命令在不同用例（或同一用例的不同 cwd）里指向不同文件，
                # 按「用例 + cwd + 命令」分别记录；宿主工具仍按命令名合并。
                bundled = bundle_command(cmd)
                key = (case_id, check.get("cwd", "."), cmd) if bundled else cmd
                table = seen_bundle if bundled else seen_tools
                if key not in table:
                    if bundled:
                        found = bundle_executable(case_entry, spec, check, cmd)
                        if found:
                            info = {"name": cmd, "type": "bundle",
                                    "path": found.relative_to(root).as_posix(),
                                    "cases": [case_id], "checks": [check_name]}
                            table[key] = ("available", info)
                        else:
                            info = {"name": cmd, "type": "bundle",
                                    "reason": f"Command '{cmd}' is not an executable file in the case bundle",
                                    "cases": [case_id], "checks": [check_name]}
                            table[key] = ("missing", info)
                    else:
                        found = lookup(cmd, path=path_env) if path_env else lookup(cmd)
                        if found:
                            info = {"name": cmd, "type": "executable", "path": str(found),
                                    "cases": [case_id], "checks": [check_name]}
                            table[key] = ("available", info)
                        else:
                            info = {"name": cmd, "type": "executable",
                                    "reason": f"Command '{cmd}' not found in PATH",
                                    "cases": [case_id], "checks": [check_name]}
                            table[key] = ("missing", info)
                else:
                    status, info = table[key]
                    if case_id not in info["cases"]:
                        info["cases"].append(case_id)
                    if check_name not in info["checks"]:
                        info["checks"].append(check_name)

        missing_bundle = []
        for status, info in seen_bundle.values():
            if status == "available":
                available_tools.append(info)
            else:
                missing_bundle.append(info)
        # git 未被任何登记检查引用：可用时仍作为环境信息列出（required=False），
        # 缺失时只记录说明，不进 missing、不参与 reproducible。
        git_optional_missing = (bool(integrity.get("valid")) and not git_referenced
                                and not git_found)
        if not git_referenced and git_found:
            available_tools.append({"name": "git", "type": "vcs", "path": str(git_found),
                                    "required": False})

        for status, info in seen_tools.values():
            if status == "available":
                available_tools.append(info)
            else:
                missing_tools.append(info)

        # 3. Model credentials check, derived from exported provider requirements
        credential_limitation = None
        if required_credentials is not None:
            needed_creds = list(required_credentials)
        else:
            providers_meta = evidence.get("providers") if isinstance(evidence, dict) else None
            if isinstance(providers_meta, list):
                # 导出包已记录非机密 provider 需求：只有 env_key 指向环境变量的
                # provider 才需要凭据；login 或本地 provider 不暗示任何默认密钥。
                needed_creds = []
                for prov in providers_meta:
                    if isinstance(prov, dict):
                        env_key = prov.get("env_key")
                        if isinstance(env_key, str) and env_key and env_key not in needed_creds:
                            needed_creds.append(env_key)
            else:
                # 导出包未记录 provider 需求：凭据可用性无法判定，不再默认要求 OPENAI_API_KEY。
                needed_creds = []
                credential_limitation = ("Bundle does not record provider requirements; "
                                         "credential availability cannot be determined")

        available_creds = []
        missing_creds = []
        for cred_key in sorted(needed_creds):
            val = env_dict.get(cred_key)
            if val:
                available_creds.append({"name": cred_key, "type": "env_key"})
            else:
                missing_creds.append({"name": cred_key, "type": "env_key",
                                      "reason": f"Credential environment variable '{cred_key}' is not set"})

        # 4. Formulate limitations
        repro_limitations = list(limitations)
        if credential_limitation and credential_limitation not in repro_limitations:
            repro_limitations.append(credential_limitation)
        if missing_creds:
            msg = f"Missing credentials: {', '.join(c['name'] for c in missing_creds)} not configured; online model generation cannot be reproduced without external provider access"
            if msg not in repro_limitations:
                repro_limitations.append(msg)
        if git_optional_missing:
            msg = ("git executable not found in PATH; no registered check invokes git, "
                   "so it is not required for this bundle")
            if msg not in repro_limitations:
                repro_limitations.append(msg)
        if missing_tools:
            msg = f"Missing host tools: {len(missing_tools)} required executable(s) missing ({', '.join(t['name'] for t in missing_tools)})"
            if msg not in repro_limitations:
                repro_limitations.append(msg)
        if missing_bundle:
            msg = (f"Missing bundle executables: {len(missing_bundle)} declared command(s) "
                   f"not executable in the case bundle ({', '.join(t['name'] for t in missing_bundle)})")
            if msg not in repro_limitations:
                repro_limitations.append(msg)
        offline_note = "Isolated offline environment: external model APIs cannot be contacted without network egress and valid credentials"
        if offline_note not in repro_limitations:
            repro_limitations.append(offline_note)

        # 用例齐备性：integrity 只覆盖已导出文件，空包/缺包此前仍被判「具备离线
        # 复现条件」。没有已登记 case.json，或 evidence.dataset.manifest 的用例
        # 没有全部随包导出，都意味着没有（完整的）可执行基线。
        if not exported_cases and BUNDLE_NO_CASES not in repro_limitations:
            repro_limitations.append(BUNDLE_NO_CASES)
        if missing_cases:
            msg = BUNDLE_MISSING_CASES % (len(missing_cases), len(registered_cases), ", ".join(missing_cases))
            if msg not in repro_limitations:
                repro_limitations.append(msg)

        if malformed_checks:
            msg = f"Malformed check specifications: {'; '.join(malformed_checks)}"
            if msg not in repro_limitations:
                repro_limitations.append(msg)

        for case_id, error in invalid_overlays.items():
            repro_limitations.append(f"Case {case_id}: {error}")

        # 5. Optional check execution
        # 检查命令在一次性临时副本上执行：先复制 repository，再把封存 overlay
        # 叠上去（与 evaluator 同一套 scrub + 符号链接拒绝语义），bundle 原文件保持不变。
        # 每个检查的预算：用例声明 timeout_seconds 时按声明执行（evaluator 为派生
        # 检查读取同一字段），未声明时沿用调用方缺省值。旧实现写死 60 s，会把评估侧
        # 允许更久的编译/集成检查杀成 TimeExpired，得出与基线相反的假失败结论。
        default_timeout = 300 if timeout_seconds is None else timeout_seconds

        def clipped(value):
            """失败行与成功行保持同一 stdout/stderr 形状；非文本异常输出记空串。"""
            return value[:1000] if isinstance(value, str) else ""

        def check_timeout(check):
            """本检查的秒级预算；声明值非法时返回 None，由执行路径显式记失败。

            评估侧直接 ``check.get("timeout_seconds", 300)`` 交给进程层，离线复现
            必须读同一字段，否则声明为 1 s 的检查会跑满整个旧 60 s 上限还判通过。
            """
            value = check.get("timeout_seconds", default_timeout)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            if not math.isfinite(value) or value <= 0:
                return None
            return value

        executed_checks = []
        if run_checks and integrity.get("valid") and not missing_tools and not missing_bundle:
            import tempfile
            for case_id, case_entry, spec in case_items:
                repo_dir = sealed_dir(case_entry, spec.get("repository"), "repository")
                overlay_dir = sealed_dir(case_entry, spec.get("overlay"), "overlay")
                if case_id in invalid_overlays:
                    executed_checks.append({
                        "case": case_id, "check": None, "argv": [],
                        "exit_code": -1, "passed": False, "error": invalid_overlays[case_id],
                    })
                    continue
                if repo_dir is None:
                    executed_checks.append({
                        "case": case_id, "check": None, "argv": [],
                        "exit_code": -1, "passed": False,
                        "error": "repository is missing or escapes the bundle",
                    })
                    continue
                staging_tmp = None
                try:
                    staging_tmp = tempfile.mkdtemp(prefix="bundle-check-")
                    # mkdtemp 沿用 TMPDIR 的原始字符串：macOS 的 /var -> private/var
                    # 以及其它符号链接型临时目录会让 staging 自带与本进程无关的祖先
                    # 符号链接。先解析成真实路径，才只拒绝 overlay 写入路径自身的
                    # 符号链接层，而不是把运行环境的 TMPDIR 布局判成 bundle 逃逸。
                    staging = (Path(staging_tmp) / "repository").resolve()
                    overlay_applied = False
                    try:
                        shutil.copytree(repo_dir, staging, symlinks=True)
                        if overlay_dir is not None:
                            scrub_tree(overlay_dir)
                            for parent, dirs, files in os.walk(overlay_dir, followlinks=False):
                                for name in files:
                                    source = Path(parent) / name
                                    relative = source.relative_to(overlay_dir)
                                    target = staging / relative
                                    # 只检查 staging 根到 target 之间的层：staging 之上
                                    # 的系统路径不属于 bundle 内容，staging 之下的任何
                                    # 符号链接（含仓库内原有的）都仍然拒绝。
                                    probe = staging
                                    for part in relative.parts:
                                        probe = probe / part
                                        if probe.is_symlink():
                                            raise RuntimeError("Symlink overlaps reproduction overlay")
                                    target.parent.mkdir(parents=True, exist_ok=True)
                                    shutil.copy2(source, target)
                                    overlay_applied = True
                    except Exception as exc:
                        executed_checks.append({
                            "case": case_id, "check": None, "argv": [],
                            "exit_code": -1, "passed": False, "error": str(exc),
                        })
                        continue
                    checks = spec.get("checks")
                    if not isinstance(checks, list):
                        checks = []
                    for check in checks:
                        # 畸形规格已在前面记入 limitations，不执行：字符串 argv
                        # 会被当成可执行文件名，错误又被吞成一条 executed_check。
                        if not isinstance(check, dict) or check_spec_error(check):
                            continue
                        argv = check.get("argv")
                        timeout = check_timeout(check)
                        if timeout is None:
                            executed_checks.append({
                                "case": case_id,
                                "check": check.get("name"),
                                "argv": argv,
                                "exit_code": -1,
                                "passed": False,
                                "overlay_applied": overlay_applied,
                                "timeout_seconds": check.get("timeout_seconds", default_timeout),
                                "error": "timeout_seconds must be a positive finite number of seconds",
                            })
                            continue
                        declared_cwd = check.get("cwd", ".")
                        cwd = (staging / declared_cwd).resolve()
                        # 声明的 cwd 缺失、不是目录或经符号链接逃出一次性副本时，
                        # 不能退回 staging 根目录继续执行：那样检查会在错误的工作
                        # 目录里通过，复现结论不可核对。记一条失败并保留声明的
                        # cwd，让接收方能看出它没在声明目录里跑。
                        inside = cwd == staging or staging in cwd.parents
                        if not inside or not cwd.is_dir():
                            executed_checks.append({
                                "case": case_id,
                                "check": check.get("name"),
                                "argv": argv,
                                "cwd": declared_cwd,
                                "exit_code": -1,
                                "passed": False,
                                "overlay_applied": overlay_applied,
                                "error": "cwd is missing or escapes the case copy",
                            })
                            continue
                        try:
                            proc = subprocess.run(
                                argv,
                                cwd=cwd,
                                capture_output=True,
                                text=True,
                                timeout=timeout,
                                env=env_dict,
                            )
                            executed_checks.append({
                                "case": case_id,
                                "check": check.get("name"),
                                "argv": argv,
                                "cwd": declared_cwd,
                                "exit_code": proc.returncode,
                                "passed": proc.returncode == 0,
                                "overlay_applied": overlay_applied,
                                "timeout_seconds": timeout,
                                "stdout": proc.stdout[:1000],
                                "stderr": proc.stderr[:1000],
                            })
                        except Exception as exc:
                            # 失败行也保留 stdout/stderr 键：超时异常会带上被杀前
                            # 的部分输出，调用方不必区分成功/失败两种形状。
                            executed_checks.append({
                                "case": case_id,
                                "check": check.get("name"),
                                "argv": argv,
                                "cwd": declared_cwd,
                                "exit_code": -1,
                                "passed": False,
                                "overlay_applied": overlay_applied,
                                "timeout_seconds": timeout,
                                "stdout": clipped(getattr(exc, "stdout", "")),
                                "stderr": clipped(getattr(exc, "stderr", "")),
                                "error": str(exc),
                            })
                except Exception as exc:
                    executed_checks.append({
                        "case": case_id, "check": None, "argv": [],
                        "exit_code": -1, "passed": False, "error": str(exc),
                    })
                finally:
                    if staging_tmp:
                        shutil.rmtree(staging_tmp, ignore_errors=True)

        # 6. Verdict
        # reproducible 表示「条件齐备，且本次实际执行的检查全部通过」。未请求
        # --run-checks 时 checks_passed 为 None，判定只看条件；一旦执行过检查，
        # 任一 passed=False 都必须反映到机器可读结果和结论里，不能让失败被当成成功。
        checks_failed = sum(1 for row in executed_checks if not row.get("passed"))
        checks_passed = (checks_failed == 0) if executed_checks else None
        if checks_failed:
            msg = (f"Offline checks failed: {checks_failed} of {len(executed_checks)} "
                   f"executed check(s) did not pass")
            if msg not in repro_limitations:
                repro_limitations.append(msg)
        is_reproducible = (
            bool(integrity.get("valid")) and
            len(exported_cases) > 0 and
            len(missing_cases) == 0 and
            len(missing_tools) == 0 and
            len(missing_bundle) == 0 and
            len(missing_creds) == 0 and
            credential_limitation is None and
            len(malformed_checks) == 0 and
            len(invalid_overlays) == 0 and
            checks_passed is not False
        )

        return {
            "valid": bool(integrity.get("valid")),
            "integrity": integrity,
            "cases": {
                "exported": exported_cases,
                "registered": registered_cases,
                "missing": missing_cases,
            },
            "dependencies": {
                "available": available_tools,
                "missing": missing_tools + missing_bundle,
            },
            "credentials": {
                "available": available_creds,
                "missing": missing_creds,
            },
            "limitations": repro_limitations,
            "reproducible": is_reproducible,
            "checks_executed": len(executed_checks),
            "checks_failed": checks_failed,
            "checks_passed": checks_passed,
            "executed_checks": executed_checks,
        }

    def import_case(self, project, manifest):
        self.runtime.project(project)
        required = {"family", "split", "repository", "base", "task", "checks", "source"}
        if not isinstance(manifest, dict) or not required.issubset(manifest):
            raise ValueError("Case requires family, split, repository, base, task, checks, source")
        if manifest["split"] not in ["development", "validation", "holdout"]:
            raise ValueError("Unknown evaluation split")
        if manifest["source"] not in ["real", "synthetic"]:
            raise ValueError("Case source must be real or synthetic")
        # task 必须是字符串：case_stratum 与下游 len()/splitlines() 都按 str 处理，
        # int/float/bool 会在调度路径抛 TypeError，导入时就要拒绝。
        if not isinstance(manifest["task"], str):
            raise ValueError("Case task must be a string")
        if not manifest["family"] or not manifest["task"] or not manifest["checks"]:
            raise ValueError("Empty evaluation case")
        source = repository(manifest["repository"])
        base = git(source, "rev-parse", "--verify", manifest["base"] + "^{commit}")
        validate(merge(self.runtime.config(project), {"checks": manifest["checks"]}))
        signature = fingerprint({"task": manifest["task"], "tree": git(source, "rev-parse", base + "^{tree}")})
        # family 是“同一任务/缺陷家族”的身份：退休或不可用（active/available 显式为假）的
        # 用例不再参与调度，不应永久占住 family 名迫使用户伪造新家族；损坏或缺省 spec 仍按
        # 活跃处理，保持严格拦截。signature（同一任务快照）比对不受退休影响——同一快照不
        # 得借退休重入另一集合。
        for row in self.store.query("SELECT family,spec FROM cases WHERE project=?", (project,)):
            try:
                existing = json.loads(row["spec"] or "{}")
            except (TypeError, ValueError):
                existing = {}
            if not isinstance(existing, dict):
                existing = {}
            if (row["family"] == manifest["family"] and case_live(existing)
                    ) or existing.get("signature") == signature:
                raise ValueError("Same task/defect family cannot enter multiple splits")
        case = uid()
        directory = self.store.root / "suites" / case
        directory.mkdir(parents=True)
        try:
            snapshot(source, directory / "repository", base)
            overlay = manifest.get("overlay")
            if overlay:
                overlay = Path(overlay).expanduser().resolve()
                if not overlay.is_dir():
                    raise ValueError("Overlay must be a directory")
                scrub_tree(overlay)
                shutil.copytree(overlay, directory / "overlay", symlinks=True)
            spec = {"task": manifest["task"], "base": base, "checks": manifest["checks"],
                    "source": manifest["source"], "signature": signature,
                    "repository": str(directory / "repository"),
                    "overlay": str(directory / "overlay") if overlay else None}
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                # 与上面读侧检查同一口径、同一事务内复检：family 只在行仍活跃/可用时互斥；
                # 非活跃行占着的 family 在同一事务里改名释放（与 update_case 的退休改名同一
                # 形式，原 family 留在 -retired- 前缀中可追溯），否则 UNIQUE(project,family)
                # 硬约束仍会让 INSERT 失败。signature（同一任务快照）不受退休影响。
                rows = db.execute("SELECT id,family,spec FROM cases WHERE project=? AND (family=? OR "
                                  "(json_valid(spec) AND json_extract(spec,'$.signature')=?))",
                                  (project, manifest["family"], signature)).fetchall()
                duplicate = None
                for row in rows:
                    try:
                        existing = json.loads(row["spec"] or "{}")
                    except (TypeError, ValueError):
                        existing = {}
                    if not isinstance(existing, dict):
                        existing = {}
                    if (row["family"] == manifest["family"] and case_live(existing)
                            ) or existing.get("signature") == signature:
                        duplicate = row
                        break
                    if row["family"] == manifest["family"] and not row["family"].endswith("-retired-" + row["id"]):
                        db.execute("UPDATE cases SET family=? WHERE id=?",
                                   (row["family"] + "-retired-" + row["id"], row["id"]))
                if duplicate:
                    raise ValueError("Same task/defect family cannot enter multiple splits")
                db.execute("INSERT INTO cases VALUES (?,?,?,?,?,?,?)",
                           (case, project, manifest["family"], manifest["split"], encode(spec), 0, time.time()))
        except Exception:
            shutil.rmtree(directory)
            raise
        self.store.event("case", "Protected evaluation case imported", project,
                         data={"case": case, "split": manifest["split"], "source": manifest["source"]})
        return case

    def proposal_inputs(self, project):
        """Read the local inputs shared by proposal prompting and repeat suppression."""
        observations = self.store.query("SELECT content,evidence,status FROM skills WHERE project=? "
                                        "ORDER BY created DESC LIMIT 10", (project,))
        failures = []
        seen = set()
        for row in self.store.query("SELECT r.state,r.result FROM runs r JOIN tasks t ON r.task=t.id "
                                    "WHERE r.project=? AND r.state='failed' AND t.source NOT LIKE 'system_%' "
                                    "ORDER BY r.started DESC LIMIT 5", (project,)):
            try:
                result = json.loads(row["result"]) if row["result"] else {}
            except (ValueError, TypeError):
                result = {}
            if not isinstance(result, dict):
                result = {}
            problem = result.get("failure")
            if not isinstance(problem, dict):
                problem = {}
            # 签名只取结构化 code/action 与归一化后的 reason；str(exc) 原文含
            # 临时路径、run/case id、provider_request_id 等逐实例成分，直接指纹
            # 会让同一根因的重复故障绕过 attempt_due 去重而反复付费提案。
            entry = {"state": row["state"], "code": problem.get("code"),
                     "action": problem.get("action"),
                     "reason": failure_reason_fingerprint(result.get("reason", ""))[:1000]}
            key = (entry["state"], entry["code"], entry["action"], entry["reason"])
            if key not in seen:
                seen.add(key)
                failures.append(entry)
        # 同一根因的 N 次故障实例归并成一条，且按稳定键排序：再发或两类故障交替
        # 出现都不改变输入签名；真正的新故障类别才会让签名变化。
        failures.sort(key=lambda item: (item["state"], str(item["code"]),
                                        str(item["action"]), item["reason"]))
        development = []
        for row in self.store.query("SELECT spec FROM cases WHERE project=? AND split='development' "
                                    "AND (NOT json_valid(spec) OR json_extract(spec,'$.active') IS NOT 0) "
                                    "ORDER BY created DESC, id LIMIT 10", (project,)):
            try:
                task = json.loads(row["spec"])["task"]
            except (TypeError, ValueError, KeyError):
                continue
            if isinstance(task, str):
                development.append(task)
        return {"observations": observations, "failures": failures, "development": development,
                "current": self.runtime.active_strategies(project),
                "archive": self.store.query("SELECT id,kind,content,status FROM candidates WHERE project=? "
                                            "ORDER BY created DESC LIMIT 20", (project,)),
                "cases": self.store.query("SELECT * FROM cases WHERE project=? ORDER BY id", (project,))}

    def input_signature(self, project, config, inputs=None):
        """Fingerprint the evidence, samples, policy and strategies that frame one experiment."""
        from .build import BUILD_ID
        inputs = inputs or self.proposal_inputs(project)
        cases = []
        for case in inputs["cases"]:
            spec = case_spec(case)
            overlay = spec.get("overlay") if spec else None
            cases.append({"id": case["id"], "split": case["split"], "family": case["family"],
                          "spec": fingerprint(spec) if spec is not None else None,
                          # 不可用的 overlay 与未配置 overlay 一样按 None 计入调度签名；配置项本身
                          # 已包含在 spec 指纹里，两者仍可区分。签名阶段只负责轮转，不在这里抛错。
                          "overlay": self.overlay_digest(overlay) if spec and overlay_available(overlay) else None,
                          "active": spec.get("active", True) if spec else None,
                          "available": spec.get("available", True) if spec else None})
        limits = {key: config["limits"].get(key) for key in EXPERIMENT_LIMITS}
        return fingerprint({"build": BUILD_ID, "limits": limits,
            "observations": inputs["observations"], "failures": inputs["failures"],
            "development": inputs["development"],
            "strategies": [{"id": c["id"], "kind": c["kind"], "content": c["content"]} for c in inputs["current"]],
            "cases": cases,
            "policy": {"triage": config["triage"]["policy"],
                       "compatibility": compatibility(config),
                       "proposer": config["models"].get("evolution"),
                       "allow_synthetic_promotion": config["evolution"].get("allow_synthetic_promotion", False),
                       "ablation_cases": config["evolution"].get("ablation_cases", 0),
                       "evolution": {key: config["evolution"][key] for key in
                                     ("min_cases_per_split", "repeats", "max_holdout_uses", "max_cost_ratio")}}})

    def attempt_due(self, project, config):
        signature = self.input_signature(project, config)
        attempt = self.store.setting("evolution-attempt:" + project, {})
        return not (isinstance(attempt, dict) and attempt.get("signature") == signature
                    and not _stale_running_attempt(attempt)), signature, attempt

    def record_attempt(self, project, signature, status, candidate=None, reason=None):
        self.store.put_setting("evolution-attempt:" + project, {
            "signature": signature, "status": status, "candidate": candidate,
            "reason": str(reason or "")[:1000], "at": time.time()})

    def run_solver_pair(self, run, project, case, spec, repetition, guide, directory, candidate, config,
                        *, solver_policy, stable=SolverPolicy()):
        """Measure one adjacent policy change. Never promote or deliver from a trial."""
        from .hypothesis_search import SEARCH_CALLS, search_history
        solver = validate_solver_candidate(stable, solver_policy)
        frozen = case.get("_frozen") or FrozenCase.capture(
            self.store, project["id"], case, spec, config, self.overlay_digest(spec.get("overlay")))
        frozen.verify(spec, config)
        maxima = (config["limits"].get("run_calls"), config["evolution"].get("max_calls"))
        allowance = SEARCH_CALLS
        if any(maxima):
            used = self.store.one("SELECT calls FROM runs WHERE id=?", (run["id"],))["calls"]
            allowance = min(allowance, max(0, min(filter(None, maxima)) - used) // 2)
        case = {**case, "_frozen": frozen, "_arm_calls": allowance,
                "_search_history": search_history(self.store, project["id"], run["id"])}
        order = ["stable", "candidate"] if repetition % 2 == 0 else ["candidate", "stable"]
        trial = {"case": case["id"], "split": case["split"], "family": frozen.family_id,
                 "source": spec.get("source", "unknown"), "repetition": repetition, "order": order}
        for variant in order:
            if self.runtime.is_cancelled(run):
                raise Cancelled("Solver experiment cancelled")
            trial[variant] = self.run_configuration(
                run, project, case, spec, variant, repetition, guide, directory, candidate, config,
                solver_policy=stable if variant == "stable" else solver)
        return trial

    def run_configuration(self, run, project, case, spec, variant, repetition, guide, directory, candidate, config,
                          branch="experiments", experiment_skills=None, baseline_ids=None, *, solver_policy=None):
        """Run one controlled configuration through the normal experimental pipeline.

        配对试验与消融试验共用这条路径：同样的案例曝光上限、取消检查、预算记录和
        overlay 评估。``baseline_ids`` 指定当前变体在检索前保留哪些既有技能。
        """
        trial_dir = directory / branch / (case["id"] + "-" + str(repetition)) / variant
        trial_dir.mkdir(parents=True)
        worker = snapshot(spec["repository"], trial_dir / "workspace", spec["base"])
        frozen = case.get("_frozen") or FrozenCase.capture(
            self.store, project["id"], case, spec, config, self.overlay_digest(spec.get("overlay")))
        before = self.store.one("SELECT coalesce(max(rowid),0) AS n FROM calls WHERE run=?", (run["id"],))["n"]
        started = time.monotonic()
        trial_config = merge(config, {"checks": spec["checks"]})
        new_context = getattr(self.runtime, "new_trial_context", None)
        trial_run = new_context(run) if new_context else {**run}
        trial_run.update({"config": encode(trial_config), "_frozen_case": frozen,
                          "_case_exposure": {"case": case["id"], "experiment": candidate,
                                             "limit": config["evolution"]["max_holdout_uses"]}})
        solver_args, solver_evidence = {}, {}
        if solver_policy is not None:
            from .hypothesis_search import SEARCH_CALLS, search_history
            if not isinstance(solver_policy, SolverPolicy) or variant not in ("stable", "candidate"):
                raise ValueError("Invalid solver arm")
            used = self.store.one("SELECT calls FROM runs WHERE id=?", (run["id"],))["calls"]
            ceiling = used + min(SEARCH_CALLS, case.get("_arm_calls", SEARCH_CALLS))
            for limit in (config["limits"].get("run_calls"), config["evolution"].get("max_calls")):
                if limit:
                    ceiling = min(ceiling, limit)
            history = encode(case.get("_search_history") or search_history(self.store, project["id"], run["id"]))
            seal = FrozenSolverArm.binding(frozen, trial_run, trial_dir, spec["repository"], solver_policy,
                                           trial_config, guide, ceiling, before, history)
            trial_run["_solver_arm"] = FrozenSolverArm(seal, ceiling, before, history)
            solver_args = {"solver_policy": solver_policy}
            solver_evidence = {"solver_policy": solver_policy.to_dict(), "policy_fingerprint": policy_fingerprint(solver_policy),
                               "assignment": seal, "call_budget": max(0, ceiling - used)}
        trial_task = {"id": run["task"], "title": spec["task"].splitlines()[0], "body": spec["task"],
                      "source": "evaluation", "evidence": "[]", "acceptance": "[]"}
        outcome, judge, candidate_dir = {}, None, trial_dir
        try:
            try:
                frozen.verify(spec, trial_config)
            except ValueError as exc:
                outcome = {"decision": "error", "reason": str(exc)}
            else:
                outcome = self.runtime.execute_candidate(trial_run, {**project, "path": spec["repository"]},
                    trial_task, spec["repository"], spec["base"], trial_dir, worker, guide,
                    experiment=True, experiment_skills=experiment_skills, baseline_ids=baseline_ids, **solver_args) or {}
                if solver_args:
                    solver_evidence.update({key: outcome[key] for key in ("hypothesis_search", "counterexample")
                                            if key in outcome})
                    # A failed staged candidate never replaces A. Judge the actual
                    # attempt and retain the shared baseline and dependency seeds.
                    search = outcome.get("hypothesis_search", {})
                    if outcome.get("decision") != "pass":
                        if search.get("branch") == "B":
                            candidate_dir = trial_dir / "workspace-B" / "second"
                        elif search.get("repair"):
                            candidate_dir = trial_dir / "workspace-B" / "repair"
                if (candidate_dir / "candidate").is_dir() and not outcome.get("no_change"):
                    judge = frozen.judge(self.runtime.evaluator, spec, trial_dir, trial_config,
                                         lambda: self.runtime.is_cancelled(trial_run), candidate_dir=candidate_dir)
                elif (spec.get("overlay") or solver_args) and outcome.get("decision") == "pass":
                    outcome = {"decision": "error", "reason": "Missing candidate tree for the shared judge"}
        finally:
            # 普通执行和保护性补评估的取消/超时都必须传播给父 run。
            if hasattr(self.runtime, "propagate_deadline"):
                self.runtime.propagate_deadline(run, trial_run)
        calls = self.store.query("SELECT " + HISTORY_CALL_COLUMNS + " FROM calls c WHERE c.run=? AND c.rowid>? "
                                 "ORDER BY c.rowid", (run["id"], before))
        pipeline_decision = outcome.get("decision")
        # 共享隐藏裁判只能收紧、绝不能豁免生产门禁（如评审、护栏或独立验收失败）。
        decision = judge["decision"] if pipeline_decision == "pass" and judge else pipeline_decision
        reason = (judge.get("reason") if pipeline_decision == "pass" and judge and judge.get("decision") != "pass"
                  else outcome.get("reason")) or (judge or {}).get("reason") or "No change"
        interruptions = self.store.one("SELECT count(*) AS n FROM graph_interrupts WHERE run=? AND branch=?",
                                       (run["id"], "experiment/" + fingerprint(str(trial_dir))))["n"]
        # 只保留布尔 pass 会把「用例确实失败」和「这一臂没跑成」压成同一结论；
        # 原样记录 decision，配对判定才能把 insufficient_evidence/error 视为无结论。
        return {**solver_evidence, "pass": decision == "pass" if decision in CONCLUSIVE_DECISIONS else None,
                "decision": decision if isinstance(decision, str) and decision else "error",
                "no_change": bool(outcome.get("no_change")), "review": outcome.get("review", {}),
                "reason": reason,
                "seconds": time.monotonic() - started, "tokens": sum(c["tokens"] or 0 for c in calls),
                "usage_known": bool(calls) and all(c["usage_known"] == 1 for c in calls),
                "calls": [{"id": c["call"], "tokens": c["tokens"] if c["usage_known"] else None,
                           "cost_usd": _history_cost(c)[1]} for c in calls],
                "invalid_interruptions": 0 if judge and not interruptions else None, "frozen_case": frozen.digest,
                "judge": judge or {}, "pipeline_decision": outcome.get("decision"),
                "report": str(candidate_dir / "evaluation" / "report.json")}

    def propose_and_evaluate(self, project, workspace, directory, run, force=False):
        try:
            config = json.loads(run["config"] or "{}")
        except (TypeError, ValueError):
            config = {}
        if not isinstance(config, dict):
            config = {}
        inputs = self.proposal_inputs(project["id"])
        signature = self.input_signature(project["id"], config, inputs)
        attempt = self.store.setting("evolution-attempt:" + project["id"], {})
        started = attempt.get("at") if isinstance(attempt, dict) else None
        in_flight = (isinstance(attempt, dict) and attempt.get("status") == "running"
                     and isinstance(started, (int, float)) and time.time() - started <= 3600)
        if not force and not in_flight and isinstance(attempt, dict) and \
                attempt.get("signature") == signature and not _stale_running_attempt(attempt):
            reason = ("Identical experiment inputs were already evaluated with status "
                      + str(attempt.get("status", "insufficient_evidence")) +
                      "; change evidence, cases, policy or strategies, or retry explicitly with force")
            self.store.event("evolution_not_repeated", reason, project["id"], run["id"],
                             {"signature": signature, "previous": attempt.get("status")})
            previous = attempt.get("status")
            return {"reason": reason,
                    "status": previous if previous in ("insufficient_evidence", "fail", "failed")
                    else "insufficient_evidence", "repeated": True,
                    "code": "evolution_inputs_unchanged"}
        policy = config["evolution"]
        minimum = policy["min_cases_per_split"]
        repeats = policy["repeats"]
        # Each split samples exactly `minimum` families, even with more eligible cases.
        max_wins = 2 * minimum
        best_p = 0.5 ** max_wins
        blockers = []
        if repeats < PROMOTION_MIN_REPEATS:
            blockers.append("insufficient_repeats")
        if best_p > PROMOTION_SIGN_TEST_ALPHA:
            blockers.append("insufficient_planned_families")
        if blockers:
            reason = (f"Evolution skipped: the configured plan samples {minimum} families per split "
                      f"with {repeats} repetitions per family. Even with all {max_wins} families winning, "
                      f"the sign-test p would be {best_p:g}. Promotion requires at least "
                      f"{PROMOTION_MIN_REPEATS} repetitions and p <= {PROMOTION_SIGN_TEST_ALPHA:g}. "
                      "Use evolution.min_cases_per_split >= 3 and evolution.repeats >= 2.")
            self.record_attempt(project["id"], signature, "insufficient_evidence", reason=reason)
            return {"status": "insufficient_evidence", "code": "evolution_promotion_unattainable",
                    "reason": reason, "blockers": blockers, "min_cases_per_split": minimum,
                    "repeats": repeats, "min_repeats": PROMOTION_MIN_REPEATS,
                    "max_consistent_family_wins": max_wins, "best_possible_sign_test_p": best_p,
                    "sign_test_alpha": PROMOTION_SIGN_TEST_ALPHA}
        limit = policy["max_holdout_uses"]
        cases = self.eligible_cases(project["id"], limit)
        # 用例导入后 overlay 可能被维护清理或随工作树删除：这类用例不得进入实验。评估器
        # 复制 overlay 时只遍历目录内容，缺失目录不会报错，试验会在没有受保护输入的情况下
        # 照常通过；因此这里先排除，让样本不足如实降级为证据不足。
        unavailable = sorted(case["id"] for case in cases
                             if (case_spec(case) or {}).get("overlay") and
                             self.overlay_digest((case_spec(case) or {})["overlay"]) is None)
        if unavailable:
            cases = [case for case in cases if case["id"] not in unavailable]
            self.store.event("evolution_overlay_unavailable",
                             "Cases with an unavailable overlay were excluded from the experiment",
                             project["id"], run["id"], {"cases": unavailable})
        validation_cases = [case for case in cases if case["split"] == "validation"]
        # 晋升要求未曝光的 holdout；先按用途过滤新鲜样本，再在新鲜样本内分层选择。
        fresh_holdout = [case for case in cases if case["split"] == "holdout" and case["uses"] == 0]
        validation_short = max(0, minimum - len(validation_cases))
        holdout_short = max(0, minimum - len(fresh_holdout))
        if validation_short or holdout_short:
            # 复用过的样本即使仍在 max_holdout_uses 内也必然在最终审核失败，因此在
            # 提案模型调用前直接跳过，不生成无用 candidate，也不消耗付费调用。
            # 两个 split 的恢复方式不同：validation 调高上限即可重新入选，holdout 必须
            # 导入从未曝光的样本，因此分开报告不足项，避免给出在本场景无效的补救建议。
            shortfalls = []
            if validation_short:
                shortfalls.append(f"validation has {len(validation_cases)} of {minimum} required cases "
                                  f"(short by {validation_short})")
            if holdout_short:
                shortfalls.append(f"holdout has {len(fresh_holdout)} of {minimum} fresh cases "
                                  f"(short by {holdout_short})")
            counts = " and ".join(shortfalls)
            if unavailable:
                counts += (" (excluded cases whose overlay is unavailable: "
                           + ", ".join(unavailable) + ")")
            if validation_short and holdout_short:
                reason = ("Fresh validation and holdout cases are required for promotion; " + counts +
                          ". Import new, previously unused cases for both splits (raising "
                          "evolution.max_holdout_uses re-admits exposed validation cases, but cannot "
                          "refresh exposed holdout cases)")
                code = "evolution_both_splits_exhausted"
            elif validation_short:
                reason = ("Fresh validation cases are required for promotion; " + counts +
                          ". Import new, previously unused validation cases, or raise "
                          "evolution.max_holdout_uses to re-admit exposed validation cases")
                code = "evolution_validation_cases_exhausted"
            else:
                reason = ("Fresh holdout cases are required for promotion; import new, previously unused cases "
                          "(raising evolution.max_holdout_uses cannot refresh exposed holdout cases)")
                code = "evolution_fresh_holdout_required"
            self.record_attempt(project["id"], signature, "insufficient_evidence", reason=reason)
            return {"reason": reason, "status": "insufficient_evidence", "code": code}
        cases = validation_cases + fresh_holdout
        reserved = sorted(case["id"] for case in fresh_holdout)
        reservation = uid()
        # 新鲜 holdout 已经在上面单独筛出，分层抽样只作用于这组未曝光样本。抽样先于封存：
        # 封存清单仍记录 eligible 全集供导出与审计，但逐项标记是否实际执行，执行期校验
        # 只约束抽中样本，未抽中项的漂移只计入 unsampled_mismatches 与晋升评审限制。
        selection_seed = run["id"]
        selection = {"validation": select_cases(validation_cases, minimum, selection_seed),
                     "holdout": select_cases(fresh_holdout, minimum, selection_seed)}
        # `uses` 是层内排序主键：只记录抽中样本会让「按策略抽样」与「人工挑选」在封存
        # 证据里无法区分；同时记录 seed 与 eligible 全集的 (id, stratum, uses) 供复算。
        selection_population = {split: [{"id": case["id"], "stratum": list(case_stratum(case)),
                                         "uses": case["uses"]} for case in rows]
                                for split, rows in (("validation", validation_cases), ("holdout", fresh_holdout))}
        sampled_ids = {case["id"] for rows in selection.values() for case in rows}
        manifest, frozen_cases = [], {}
        for case in cases:
            spec = case_spec(case) or {}
            repository, base = spec.get("repository"), spec.get("base")
            if not isinstance(repository, str) or not isinstance(base, str) or not isinstance(spec.get("task"), str):
                continue
            overlay = self.overlay_digest(spec.get("overlay"))
            if spec.get("overlay") and overlay is None:
                raise RuntimeError("Case overlay became unavailable before input sealing")
            manifest.append({"case": case["id"], "split": case["split"], "source": spec.get("source", "unknown"),
                             "signature": spec.get("signature", ""),
                             "tree": git(repository, "rev-parse", base + "^{tree}"),
                             "checks": fingerprint(spec.get("checks", [])), "family": case["family"],
                             "task": fingerprint(spec["task"]), "spec": fingerprint(spec),
                             "overlay": overlay, "sampled": case["id"] in sampled_ids,
                             "environment": fingerprint(config["environment"])})
            if case["id"] in sampled_ids:
                frozen = FrozenCase.capture(self.store, project["id"], case, spec, config, overlay)
                frozen_cases[case["id"]] = frozen
                manifest[-1].update(base=base, frozen_case=frozen.digest, hidden_judge_hash=frozen.hidden_judge_hash)
        # 本函数此前只读取本地状态；预留只覆盖即将开始的付费提案窗口。
        observations = inputs["observations"]
        failures = inputs["failures"]
        development = inputs["development"]
        current = inputs["current"]
        parents = self.policy_parents(project["id"], compatibility(config))
        archive = parents + inputs["archive"]
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # 过期预留不得永久阻塞；一小时与旧有的阻塞窗口保持一致。
            db.execute("UPDATE candidates SET status='interrupted' WHERE project=? AND status='reserved' AND created<=?",
                       (project["id"], now - 3600))
            if db.execute("SELECT 1 FROM candidates WHERE project=? AND status='reserved'",
                          (project["id"],)).fetchone():
                return {"reason": "Another proposal currently reserves the holdout cases",
                        "status": "insufficient_evidence", "code": "evolution_reservation_busy"}
            db.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) VALUES (?,?,?,?,?,?,?)",
                       (reservation, project["id"], "strategy", "reserved",
                        encode({"guidance": "", "triggers": []}),
                        encode({"reservation": {"holdout": reserved}, "reason": "reserved"}), now))
        self.record_attempt(project["id"], signature, "running", reason="Proposal started")
        try:
            proposal = self.runtime.invoke("evolution", "Propose one small, testable improvement to agent execution, "
                                       "opportunity discovery/meta-planning, or toolchain/context adapter guidance. "
                                       "Do not change evaluator, budgets, permissions, or promotion rules. "
                                       "Guidance is a retrieved instruction, never executable controller code. "
                                       "Use only observations and development examples; held-out tasks are unavailable.\n" +
                                       encode({"observations": observations, "failures": failures,
                                               "development_tasks": development, "current": current,
                                               "candidate_archive": archive}), workspace, run)
        except Exception as exc:
            self.store.execute("UPDATE candidates SET status='insufficient_evidence', evidence=? WHERE id=?",
                (encode({"reservation": {"holdout": reserved}, "reason": str(exc)}), reservation))
            self.record_attempt(project["id"], signature, "insufficient_evidence", reason=str(exc))
            raise
        valid, reason = self.validate_proposal(proposal)
        if not valid:
            self.store.execute("UPDATE candidates SET status='insufficient_evidence', evidence=? WHERE id=?",
                (encode({"reservation": {"holdout": reserved}, "reason": reason}), reservation))
            self.record_attempt(project["id"], signature, "insufficient_evidence", reason=reason)
            raise RuntimeError(reason)
        candidate = uid()
        previous = self.store.one("SELECT id FROM candidates WHERE project=? AND kind=? AND status='stable' ORDER BY promoted DESC LIMIT 1",
                                  (project["id"], proposal["kind"]))
        parent = previous["id"] if previous else None
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # 删除预留与写入候选同一事务：支付成功后不留下阻塞后续提案的孤儿预留。
            db.execute("DELETE FROM candidates WHERE id=?", (reservation,))
            db.execute("INSERT INTO candidates(id,project,kind,parent,status,content,created) VALUES (?,?,?,?,?,?,?)",
                       (candidate, project["id"], proposal["kind"], parent, "evaluating",
                        encode(proposal), time.time()))
        evidence = {"run": run["id"], "config_hash": fingerprint(config), "compatibility": compatibility(config),
                    "experiment_inputs": signature,
                    "dataset": {"version": 1, "manifest": sorted(manifest, key=lambda item: item["case"]),
                                "holdout_hash": fingerprint([item for item in manifest if item["split"] == "holdout"])},
                    "trials": [], "monitor": {"passed": 0, "failed": 0}}
        evidence["selection_attempts"] = self.store.one(
            "SELECT count(*) AS n FROM candidates WHERE project=? AND kind=? AND "
            "json_valid(evidence) AND json_extract(evidence,'$.compatibility')=?",
            (project["id"], proposal["kind"], evidence["compatibility"]))["n"] + 1
        plan = {"version": 3, "created": time.time(), "repeats": config["evolution"]["repeats"],
                "frozen_cases": {key: case.digest for key, case in frozen_cases.items()},
                "hidden_judges": {key: case.hidden_judge_hash for key, case in frozen_cases.items()},
                "metric": "independent_case_family_paired_pass", "max_cost_ratio": config["evolution"]["max_cost_ratio"],
                "stop_rules": ["validation_failure", "evolution_holdout_unpromotable", "cancelled",
                               "resource_budget", "complete_planned_trials"],
                "allow_synthetic_promotion": policy.get("allow_synthetic_promotion", False),
                "selection_policy": "traffic_weighted_min_one_per_stratum",
                "selection_seed": selection_seed, "selection_population": selection_population,
                "allocation": {split: {"requested": minimum, "population": len(rows),
                                       "strata": case_allocation(rows, selection[split])}
                               for split, rows in (("validation", validation_cases), ("holdout", fresh_holdout))},
                "samples": [{"id": case["id"], "split": split, "stratum": case_stratum(case), "prior_uses": case["uses"]}
                            for split, rows in selection.items() for case in rows],
                "proposal_hash": fingerprint(proposal), "baseline_hash": fingerprint(current),
                "configuration_hash": fingerprint(config),
                "proposal_inputs_hash": fingerprint({"observations": observations, "failures": failures,
                    "development_tasks": development, "current": current, "candidate_archive": archive})}
        ablation = self.ablation_required(proposal)
        if ablation:
            # 策略与技能共同变化时把受控消融一并封存进计划；采样上限沿用配置的
            # ablation_cases，不额外增加试验规模或绕过任何评估边界。
            plan["ablation"] = {"configurations": list(ABLATION_CONFIGURATIONS),
                                "sampling": "validation inputs with a demonstrated joint gain",
                                "limit": config["evolution"].get("ablation_cases", 0)}
        evidence["preregistered_plan"] = {"data": plan, "sha256": fingerprint(plan)}
        evidence["selection_verification"] = self.verify_selection(plan)
        evidence["promotion_review"] = {
            "baseline": current, "proposal": proposal, "experiment": candidate,
            "changed_kind": proposal["kind"], "plan_hash": fingerprint(plan),
            "covered_samples": plan["samples"], "allocation": plan["allocation"],
            "limitations": ["Only sampled task families, sources and size strata are covered",
                            "Cases are allocated by each stratum's share of the population with at least one case per non-empty stratum; the floor over-represents rare strata in small samples",
                            "Strategy and retrieved skills are jointly applied; individual causal effects are unproven"],
            "attribution": {"state": "insufficient_evidence",
                            "reason": "Four matched ablation configurations were not executed" if not ablation else
                                      "Controlled ablation is scheduled but has not completed"}}
        if ablation:
            evidence["ablation"] = {"state": "scheduled", "configurations": list(ABLATION_CONFIGURATIONS),
                                    "scope": "validation inputs with a demonstrated joint gain", "sampled": 0,
                                    "rows": [], "trials": [],
                                    "attribution": {"state": "insufficient_evidence",
                                                    "reason": "Controlled ablation has not run"}}
        evidence["final_review"] = {"split": "holdout", "purpose": "final_confirmation_only",
                                    "proposal_hash": fingerprint(proposal),
                                    "cases": [case["id"] for case in selection["holdout"]],
                                    "fresh": all(case["uses"] == 0 for case in selection["holdout"])}
        self.save(candidate, "evaluating", evidence)
        # 即使提案没有触发词，上线也会停用被替换策略的旧技能。
        baseline_ids = {c["id"] for c in current if c.get("id")}
        retained_ids = {c["id"] for c in current if c.get("id") and c["kind"] != proposal["kind"]}
        candidate_skill = self.candidate_skill(candidate, proposal) if ablation else None
        experiment_skills = [candidate_skill] if candidate_skill else None
        try:
            for split in ["validation", "holdout"]:
                selected = selection[split]
                for case in selected:
                    spec = case_spec(case)
                    if spec is None:
                        continue
                    case = {**case, "_frozen": frozen_cases[case["id"]]}
                    for repetition in range(config["evolution"]["repeats"]):
                        trial = {"case": case["id"], "split": split, "source": spec.get("source", "unknown"), "family": case["family"], "stratum": case_stratum(case), "repetition": repetition}
                        order = ["stable", "candidate"] if len(evidence["trials"]) % 2 == 0 else ["candidate", "stable"]
                        trial["order"] = order
                        for variant in order:
                            if self.runtime.is_cancelled(run):
                                raise Cancelled("Evolution cancelled")
                            guide = current if variant == "stable" else [c for c in current if c["kind"] != proposal["kind"]] + [{"kind": proposal["kind"], "content": proposal}]
                            trial[variant] = self.run_configuration(run, project, case, spec, variant, repetition,
                                                                    guide, directory, candidate, config,
                                                                    experiment_skills=experiment_skills if variant == "candidate" else None,
                                                                    baseline_ids=baseline_ids if variant == "stable" else retained_ids)
                        evidence["trials"].append(trial)
                        self.save(candidate, "evaluating", evidence)
                if split == "validation":
                    validation = self.validation_decision(evidence["trials"], config, len(selection["holdout"]))
                    if validation["decision"] != "pass":
                        evidence.update(validation)
                        if "ablation" in evidence:
                            # 验证未通过时消融不会执行：明确标记证据不足，避免把
                            # “已排入”长期留在已封存证据里冒充待补比较。
                            evidence["ablation"].update(
                                state="insufficient_evidence",
                                reason="Controlled ablation was scheduled but not executed because validation did not pass")
                            evidence["promotion_review"]["attribution"] = evidence["ablation"]["attribution"]
                        self._archive_trials(project["id"], candidate, proposal, evidence, parent)
                        self.save(candidate, validation["decision"], evidence)
                        self.record_attempt(project["id"], signature, validation["decision"],
                                            candidate, evidence["reason"])
                        return {**validation, "candidate": candidate, "status": evidence["decision"]}
            evidence.update(self.decide(evidence["trials"], config))
            evidence["plan_verification"] = self.verify_plan(evidence["preregistered_plan"], evidence["trials"])
            if not evidence["plan_verification"]["valid"]:
                evidence.update(decision="insufficient_evidence", reason="Preregistered trial plan is incomplete or changed")
            evidence["selection_verification"] = self.verify_selection(evidence["preregistered_plan"]["data"])
            if not evidence["selection_verification"]["valid"]:
                evidence.update(decision="insufficient_evidence",
                                reason="Sealed sample cannot be reproduced from the recorded selection population")
            evidence["input_verification"] = self.verify_inputs(project["id"], manifest)
            if not evidence["input_verification"]["valid"]:
                evidence.update(decision="insufficient_evidence", reason="Sealed experiment inputs changed during execution")
            drifted = evidence["input_verification"].get("unsampled_mismatches") or []
            review = evidence.get("promotion_review")
            if isinstance(review, dict):
                review["selection_verification"] = evidence["selection_verification"]
                if not evidence["selection_verification"]["valid"]:
                    review.setdefault("limitations", []).append(
                        "The sealed sample cannot be reproduced from the recorded population; "
                        "whether it followed the selection policy is unverifiable")
            if drifted and isinstance(review, dict):
                review.setdefault("limitations", []).append(
                    "Sealed cases not selected for execution changed during the experiment; "
                    "recorded in input_verification.unsampled_mismatches, they do not affect "
                    "validity: " + ", ".join(sorted(row["case"] for row in drifted)))
            if evidence["decision"] == "pass" and not evidence["final_review"]["fresh"]:
                evidence.update(decision="insufficient_evidence", reason="Final promotion requires previously unexposed holdout cases")
            if "sign_test_p" in evidence:
                evidence["selection_adjusted_p"] = min(1, evidence["sign_test_p"] * evidence["selection_attempts"])
                evidence["selection_warning"] = "Adaptive reuse and candidate selection limit generalization; adjusted p is a conservative attempt-count diagnostic, not independent replication"
            evidence["win_rate"] = paired_summary(evidence["trials"], repeats)
            if "ablation" in evidence:
                if evidence["decision"] == "pass":
                    # 只有出现组合收益才补齐消融；否则保留 insufficient_evidence，
                    # 不把未执行的比较写成归因结论。
                    evidence["ablation"] = self.ablate(project, directory, run, config, current,
                                                       proposal, candidate, evidence["trials"], frozen_cases)
                else:
                    evidence["ablation"].update(
                        state="insufficient_evidence",
                        reason="Controlled ablation was scheduled but not executed because no joint gain passed")
                evidence["promotion_review"]["attribution"] = evidence["ablation"]["attribution"]
                self.save(candidate, "evaluating", evidence)
            self._archive_trials(project["id"], candidate, proposal, evidence, parent)
            state = evidence["decision"]
            if state == "pass" and config["evolution"]["auto_promote"]:
                with self.runtime.dispatch_lock:
                    if self.runtime.is_cancelled(run):
                        raise Cancelled("Evolution cancelled before promotion")
                    live = self.runtime.config(project["id"])
                    if (not live["evolution"]["auto_promote"] or compatibility(live) != evidence["compatibility"]
                            or (evidence["evidence_level"] != "real" and
                                live["evolution"].get("allow_synthetic_promotion") is not True)):
                        evidence["reason"] = "Configuration changed; candidate retained for explicit revalidation"
                        self.save(candidate, "ready", evidence)
                        self.record_attempt(project["id"], signature, "ready", candidate, evidence["reason"])
                        return {"reason": evidence["reason"], "candidate": candidate, "status": "ready"}
                    promoted = time.time()
                    with self.store.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        self.activate(db, candidate, promoted, evidence)
                        skill = self.promoted_skill(project["id"], candidate, proposal, config, promoted)
                        if skill is not None:
                            db.execute("INSERT INTO skills VALUES (?,?,?,?,?,?,?,?,?)", skill)
                self.store.event("promotion", "Candidate passed paired validation and holdout; limited operational monitoring started",
                                 project["id"], run["id"], {"candidate": candidate})
                state = "stable"
                if hasattr(self, "_plan_keys"):
                    self._plan_keys.pop(candidate, None)
            else:
                self.save(candidate, "ready" if state == "pass" else state, evidence)
            self.record_attempt(project["id"], signature, state, candidate, evidence["reason"])
            return {"reason": evidence["reason"], "candidate": candidate, "status": state,
                    "evidence_level": evidence["evidence_level"]}
        except Exception as exc:
            evidence.update(decision="insufficient_evidence", reason=str(exc))
            outcome = "interrupted" if isinstance(exc, Cancelled) else "insufficient_evidence"
            self.save(candidate, outcome, evidence)
            self.record_attempt(project["id"], signature, outcome, candidate, str(exc))
            raise

    @staticmethod
    def activate(db, candidate, now, evidence=None):
        """在调用方事务内启用候选，并把 parent 重绑到刚被替换的稳定版。"""
        row = db.execute("SELECT project,kind,evidence FROM candidates WHERE id=?", (candidate,)).fetchone()
        previous = db.execute(
            "SELECT id FROM candidates WHERE project=? AND kind=? AND status='stable' "
            "ORDER BY coalesce(promoted,created) DESC, created DESC LIMIT 1",
            (row["project"], row["kind"])).fetchone()
        parent = previous["id"] if previous else None
        sealed = evidence if evidence is not None else decode_object(row["evidence"])
        reference = sealed.get("pareto_policy")
        if isinstance(reference, dict) and reference.get("parent") != parent:
            reference.setdefault("parent_at_evaluation", reference.get("parent"))
            reference["parent"] = parent
            evidence = sealed
        db.execute("UPDATE candidates SET status='superseded' WHERE project=? AND kind=? AND status='stable'",
                   (row["project"], row["kind"]))
        if evidence is None:
            db.execute("UPDATE candidates SET status='stable',promoted=?,parent=? WHERE id=?",
                       (now, parent, candidate))
        else:
            db.execute("UPDATE candidates SET status='stable',promoted=?,parent=?,evidence=? WHERE id=?",
                       (now, parent, encode(evidence), candidate))
        if parent:
            sync_candidate(db, parent)
        sync_candidate(db, candidate)
        return parent

    @staticmethod
    def skill_values(project, candidate, content, config, now):
        """自动晋升与手动晋升写同一种已验证技能，避免两条路径产生不同字段。

        正文与 candidate_skill 使用同一上限：试验只覆盖前 SKILL_CONTENT_LIMIT 个
        字符，写库也就只写这一段（历史候选可能超过该上限，不能被标成整段已验证）。
        """
        triggers = content.get("triggers", []) if isinstance(content, dict) else []
        guidance = content.get("guidance", "") if isinstance(content, dict) else ""
        triggers = [trigger for trigger in triggers if isinstance(trigger, str)] if isinstance(triggers, list) else []
        return (uid(), project, None, "verified", encode(triggers), str(guidance)[:SKILL_CONTENT_LIMIT],
                encode({"candidate": candidate, "config_hash": fingerprint(config)}),
                now + 30 * 86400, now)

    @classmethod
    def promoted_skill(cls, project, candidate, content, config, now):
        """晋升时写入的技能行；没有可检索触发词时返回 None，不写 verified 技能。

        与 ablation_required 一致：triggers 全为空（或只含空白）的候选永远不会被
        runtime.memories 检索到，写入 verified 行只会多加一条无法审计效果的技能
        记录并污染「已验证技能数」统计；策略晋升本身不受影响。
        """
        triggers = content.get("triggers", []) if isinstance(content, dict) else []
        if not isinstance(triggers, list) or not any(isinstance(trigger, str) and trigger.strip() for trigger in triggers):
            return None
        return cls.skill_values(project, candidate, content, config, now)

    def promote(self, candidate):
        """启用一个已通过配对验证但等待人工确认的候选。"""
        row = self.store.one("SELECT * FROM candidates WHERE id=?", (candidate,))
        if not row:
            raise ValueError("Candidate not found")
        if not self.store.one("SELECT id FROM projects WHERE id=?", (row["project"],)):
            raise ValueError("Project not found")
        config = self.runtime.config(row["project"])
        now = time.time()
        try:
            preflight = json.loads(row["evidence"] or "{}")
        except (TypeError, ValueError):
            preflight = {}
        if not isinstance(preflight, dict):
            preflight = {}
        # 手动晋升与自动晋升同一口径：人工复核可能隔很久，期间用例被退休/改分级、
        # overlay 被清理或仓库被重建。这里重算封存 manifest（含 git tree），必须在
        # 写事务之前完成，避免持锁执行外部命令；老证据没有 manifest 时保持原有行为。
        dataset = preflight.get("dataset")
        manifest = dataset.get("manifest") if isinstance(dataset, dict) else None
        preflight_project, preflight_evidence = row["project"], row["evidence"]
        case_rows = ({item["case"]: self.store.one(
            "SELECT spec,split,family FROM cases WHERE id=? AND project=?", (item["case"], preflight_project))
                      for item in manifest} if isinstance(manifest, list) and manifest else {})
        input_verification = (self.verify_inputs(preflight_project, manifest, case_rows)
                              if case_rows else None)
        if input_verification and input_verification["mismatches"]:
            raise ValueError("Sealed experiment inputs changed since evaluation: " + ", ".join(
                item["case"] + " (" + ", ".join(item["fields"]) + ")"
                for item in input_verification["mismatches"]))
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM candidates WHERE id=?", (candidate,)).fetchone()
            if not row:
                raise ValueError("Candidate not found")
            if row["project"] != preflight_project or row["evidence"] != preflight_evidence:
                raise ValueError("Candidate evidence changed during input verification; retry promotion")
            # 只在事务内比较数据库快照，不在写锁内执行 git 或扫描 overlay。
            for case, before in case_rows.items():
                current = db.execute("SELECT spec,split,family FROM cases WHERE id=? AND project=?",
                                     (case, preflight_project)).fetchone()
                if (tuple(current) if current else None) != (
                        tuple(before[key] for key in ("spec", "split", "family")) if before else None):
                    raise ValueError("Sealed experiment inputs changed during verification; retry promotion")
            if row["status"] != "ready":
                raise ValueError("Only a verified ready candidate can be promoted")
            if not db.execute("SELECT id FROM projects WHERE id=?", (row["project"],)).fetchone():
                raise ValueError("Project not found")
            if row["kind"] not in ("strategy", "meta_strategy", "adapter"):
                raise ValueError("Unknown candidate kind")
            content = json.loads(row["content"] or "{}")
            if (not isinstance(content, dict) or not isinstance(content.get("guidance"), str)
                    or not content["guidance"].strip() or not isinstance(content.get("triggers"), list)):
                raise ValueError("Candidate content is incomplete")
            # 与 active_strategies 相同：旧证据无兼容指纹时仍可用，有指纹则必须匹配。
            try:
                sealed_evidence = json.loads(row["evidence"] or "{}")
            except (TypeError, ValueError):
                sealed_evidence = {}
            if not isinstance(sealed_evidence, dict):
                sealed_evidence = {}
            if sealed_evidence.get("preregistered_plan"):
                plan = sealed_evidence["preregistered_plan"]
                verification = self.verify_plan(plan, sealed_evidence.get("trials", []))
                if not verification["valid"] or not sealed_evidence.get("final_review", {}).get("fresh"):
                    raise ValueError("Candidate lacks complete sealed trials and fresh final review")
                # 新版计划必须能从记录的总体复算抽样；旧证据没有 population 时保持可晋升，
                # 由 selection_verification 如实记录无法复算的原因。
                selection = self.verify_selection(plan.get("data", {}) if isinstance(plan, dict) else {})
                sealed = plan.get("data", {}) if isinstance(plan, dict) else {}
                if isinstance(sealed, dict) and sealed.get("selection_seed") and not selection["valid"]:
                    raise ValueError("Candidate selection cannot be reproduced from the sealed population")
            if (sealed_evidence.get("evidence_level") in ("synthetic_only", "insufficient_real_evidence")
                    and config["evolution"].get("allow_synthetic_promotion") is not True):
                raise ValueError("Promotion requires consistent real-task wins across both splits")
            expected = sealed_evidence.get("compatibility")
            if expected and expected != compatibility(config):
                raise ValueError("Candidate evidence is incompatible with current configuration")
            drifted = (input_verification or {}).get("unsampled_mismatches") or []
            if drifted:
                # 未抽中项漂移只留档，不作废整轮证据（与自动晋升 1579-1585 同口径）。
                sealed_evidence["input_verification"] = input_verification
                review = sealed_evidence.get("promotion_review")
                if isinstance(review, dict):
                    review.setdefault("limitations", []).append(
                        "Sealed cases not selected for execution changed before manual promotion; "
                        "recorded in input_verification.unsampled_mismatches: "
                        + ", ".join(sorted(item["case"] for item in drifted)))
                self.activate(db, candidate, now, sealed_evidence)
            else:
                # 与自动晋升一致：同项目同类型的旧稳定版让位，候选保留原有证据。
                self.activate(db, candidate, now)
            skill = self.promoted_skill(row["project"], candidate, content, config, now)
            if skill is not None:
                db.execute("INSERT INTO skills VALUES (?,?,?,?,?,?,?,?,?)", skill)
        self.store.event("promotion", "Ready candidate manually promoted; limited operational monitoring started",
                         row["project"], data={"candidate": candidate})
        return {"candidate": candidate, "status": "stable"}

    @staticmethod
    def split_decision(trials, config):
        if not trials or any("stable" not in t or "candidate" not in t for t in trials):
            return {"decision": "insufficient_evidence", "reason": "Incomplete paired trials"}
        if any(t[v].get("no_change") for t in trials for v in ("stable", "candidate")):
            # 空转的变体与 baseline 是同一棵树：它既不能证明改进，也不能算作回归。
            return {"decision": "insufficient_evidence",
                    "reason": "An experiment variant produced no code changes; an empty patch is not evidence"}
        # 任一臂没有结论（评估器不可用、超时、异常）时，这一配对不能计胜负：把没跑成的
        # stable 臂当成失败会凭空造出 10 次「改进」，把没跑成的 candidate 当成失败则会把
        # 一次瞬时故障记成回归。先判真实回归（两臂都有结论），再单独报告无结论的臂。
        inconclusive = [t for t in trials
                        if arm_decision(t["stable"]) not in CONCLUSIVE_DECISIONS or
                        arm_decision(t["candidate"]) not in CONCLUSIVE_DECISIONS]
        if any(arm_decision(t["stable"]) == "pass" and arm_decision(t["candidate"]) == "fail" for t in trials):
            return {"decision": "fail", "reason": "Candidate regressed on previously passing cases"}
        if inconclusive:
            arms = sorted({variant + ":" + str(arm_decision(t[variant]) or "unknown")
                           for t in inconclusive for variant in ("stable", "candidate")
                           if arm_decision(t[variant]) not in CONCLUSIVE_DECISIONS})
            return {"decision": "insufficient_evidence",
                    "reason": "A paired arm produced no conclusive result (" + ", ".join(arms) +
                              "); an unfinished arm is neither an improvement nor a regression",
                    "inconclusive_families": len({t.get("case") for t in inconclusive})}
        # Common-judge scores are paired independently. They cannot waive production gates.
        if any(t["candidate"].get("judge") and t["candidate"].get("pipeline_decision") != "pass" for t in trials):
            return {"decision": "insufficient_evidence", "reason": "Candidate did not clear the production gates"}
        for split in {t["split"] for t in trials}:
            group = [t for t in trials if t["split"] == split]
            if not any(arm_decision(t["stable"]) == "fail" and arm_decision(t["candidate"]) == "pass" for t in group):
                return {"decision": "insufficient_evidence", "reason": "No demonstrated improvement on each evaluated split"}
        return {"decision": "pass", "reason": "Paired quality improved without observed regressions; usage recorded separately"}

    @staticmethod
    def validation_decision(trials, config, holdout_count):
        result = Evolution.split_decision(trials, config)
        if result["decision"] != "pass":
            return result
        wins = paired_summary(trials, config["evolution"]["repeats"])["consistent_wins"]
        p_min = 0.5 ** (wins + holdout_count)
        if p_min > PROMOTION_SIGN_TEST_ALPHA:
            return {"decision": "insufficient_evidence", "code": "evolution_holdout_unpromotable",
                    "reason": "Even winning every holdout family cannot meet the promotion threshold",
                    "validation_consistent_wins": wins, "holdout_families": holdout_count,
                    "p_min": p_min, "sign_test_alpha": PROMOTION_SIGN_TEST_ALPHA}
        return result

    @staticmethod
    def decide(trials, config):
        summary = paired_summary(trials, config["evolution"]["repeats"])
        wins = summary["consistent_wins"]
        real_wins = summary["real_consistent_wins"]
        real_splits = {row["split"] for row in summary["cohorts"].values()
                       if row["outcome"] == "win" and row["source"] == "real"}
        real_sufficient = (0.5 ** real_wins <= PROMOTION_SIGN_TEST_ALPHA and
                           real_splits == {"validation", "holdout"})
        level = ("synthetic_only" if trials and all(t.get("source") == "synthetic" for t in trials)
                 else "real" if real_sufficient else "insufficient_real_evidence")
        result = {**Evolution.split_decision(trials, config),
                  **{key: summary[key] for key in ("consistent_wins", "partial_wins", "any_improvement")},
                  "consistent_family_wins": wins, "real_consistent_wins": real_wins,
                  "evidence_level": level, "real_sign_test_p": 0.5 ** real_wins, "sign_test_p": 0.5 ** wins}
        if result["decision"] != "pass":
            return result
        if {t["split"] for t in trials} != {"validation", "holdout"}:
            return {**result, "decision": "insufficient_evidence", "reason": "Both validation and holdout are required"}
        complete = not summary["unknown_identity_trials"] and not summary["inconclusive"]
        enough = all(sum(row["split"] == split for row in summary["cohorts"].values())
                     >= config["evolution"]["min_cases_per_split"] for split in ("validation", "holdout"))
        # Families, not repeated executions, are the independent units. With no losses,
        # a one-sided exact sign test still needs at least five consistent wins.
        probability = result["sign_test_p"]
        repeated = config["evolution"]["repeats"] >= PROMOTION_MIN_REPEATS and complete and enough
        if probability > PROMOTION_SIGN_TEST_ALPHA or not repeated:
            return {**result, "decision": "insufficient_evidence",
                    "reason": "Too few independent, repeated improvements for promotion"}
        stable_tokens = sum(trial["stable"].get("tokens", 0) for trial in trials)
        candidate_tokens = sum(trial["candidate"].get("tokens", 0) for trial in trials)
        stable_seconds = sum(trial["stable"].get("seconds", 0) for trial in trials)
        candidate_seconds = sum(trial["candidate"].get("seconds", 0) for trial in trials)
        # 只有两边所有变体均显式标记 usage_known 才能比较。任一侧漏计时，
        # 已记录的 token 总量不能确定候选与稳定版的比例。
        cost_known = all(trial[variant].get("usage_known") is True
                         for trial in trials for variant in ("stable", "candidate"))
        cost_ratio = candidate_tokens / stable_tokens if stable_tokens and cost_known else None
        latency_ratio = candidate_seconds / stable_seconds if stable_seconds else None
        if cost_ratio is not None and cost_ratio > config["evolution"]["max_cost_ratio"]:
            return {**result, "decision": "insufficient_evidence", "reason": "Candidate exceeds the configured token cost ratio",
                    "cost_ratio": cost_ratio, "latency_ratio": latency_ratio}
        partial_usage = not cost_known and (stable_tokens > 0 or candidate_tokens > 0)
        result = {**result, "cost_ratio": cost_ratio, "latency_ratio": latency_ratio,
                  "cost_comparable": cost_ratio is not None,
                  "cost_state": "known" if cost_ratio is not None else "zero_baseline" if cost_known else "unknown_usage",
                  "cost_warning": "" if cost_ratio is not None else
                                  "Usage is incomplete, so the candidate-to-stable token cost ratio is unknown and budget compliance cannot be determined" if partial_usage else
                                  "Token cost cannot be compared; quality evidence does not establish lower cost"}
        if not real_sufficient and config["evolution"].get("allow_synthetic_promotion") is not True:
            return {**result, "decision": "insufficient_evidence", "code": level,
                    "reason": "Promotion requires consistent real-task wins across both splits"}
        return {**result, "reason": "Repeated paired improvement on both splits without observed regressions"}

    def save(self, candidate, status, evidence):
        if not hasattr(self, "_plan_keys"):
            self._plan_keys = {}
        plan = evidence.get("preregistered_plan")
        plan_key = fingerprint(plan) if plan else None
        trials = evidence.get("trials", [])
        # 试验数同样是派生证据的输入。只按计划哈希缓存会让评估期间每次 save 都复用
        # 0 条试验时算出的 win_rate / plan_verification；进程中断后落库的就是
        # 「做了 N 条试验、胜场 0、计划未执行」的自相矛盾证据。
        cache_key = (plan_key, len(trials))
        sentinel = object()
        plan_changed = (self._plan_keys.get(candidate, sentinel) != cache_key) or (bool(plan) and "plan_verification" not in evidence)
        is_terminal = (status != "evaluating")

        if is_terminal or plan_changed or "win_rate" not in evidence:
            if plan:
                evidence["plan_verification"] = self.verify_plan(plan, trials)
                evidence["selection_verification"] = self.verify_selection(plan.get("data", {}) if isinstance(plan, dict) else {})
                if status == "evaluating" and not evidence["plan_verification"]["valid"]:
                    evidence["plan_verification"]["analysis"] = "planned_in_progress"
            evidence["win_rate"] = paired_summary(trials, planned_repeats(evidence))
            self._plan_keys[candidate] = cache_key
        if is_terminal:
            self._plan_keys.pop(candidate, None)
        with self.store.connect() as db:
            db.execute("UPDATE candidates SET status=?,evidence=? WHERE id=?", (status, encode(evidence), candidate))
            if is_terminal:
                sync_candidate(db, candidate)

    @staticmethod
    def overlay_digest(directory):
        """Fingerprint a sealed overlay, or return None when it is unavailable.

        用例 overlay 位于维护流程会清理的 suite 目录，也可能来自被删除的工作树或临时导入
        目录。历史用例的归档目录消失属于正常生命周期：调度路径（input_signature /
        attempt_due）只把它当作「不可用」，不能在周期演化检查里抛未捕获的 OSError。
        哈希过程中被并发删除或不可读同样降级为 None；overlay 含非常规文件仍显式报错，
        避免把无法复现的 overlay 当成有效输入。
        """
        if not directory:
            return None
        import hashlib
        import os
        import stat
        digest = hashlib.sha256()
        root = Path(directory)

        def field(value):
            digest.update(len(value).to_bytes(8, "big"))
            digest.update(value)

        try:
            if not root.is_dir():
                return None
            scrub_tree(root)
            for path in [root] + sorted(root.rglob("*")):
                info = path.lstat()
                field(encode({"path": path.relative_to(root).as_posix(), "mode": stat.S_IMODE(info.st_mode),
                              "type": "link" if path.is_symlink() else "directory" if path.is_dir() else "file"}).encode())
                if path.is_symlink():
                    field(os.readlink(path).encode("utf-8", "surrogateescape"))
                elif stat.S_ISREG(info.st_mode):
                    field(str(info.st_size).encode())
                    with path.open("rb") as source:
                        for block in iter(lambda: source.read(65536), b""):
                            digest.update(block)
                elif not path.is_dir():
                    raise ValueError("Overlay must contain regular files and directories")
        except OSError:
            return None
        return digest.hexdigest()

    def monitor(self, project, passed, run=None, attributable=False, db=None, config=None):
        if config is None:
            config = self.runtime.config(project)
        if not run:
            return
        with (contextlib.nullcontext(db) if db is not None else self.store.connect()) as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            recorded = db.execute("SELECT strategy,config,started,ended FROM runs WHERE id=? AND project=?",
                                  (run["id"], project)).fetchone()
            if not recorded:
                return
            # 记录生成时间：候选可能被重新晋升成同 id 的新一代，回滚必须对得上具体一代。
            active = {c["id"]: c.get("_candidate_created")
                      for c in json.loads(recorded["strategy"] or "[]")
                      if isinstance(c, dict) and c.get("id")}
            shared = len(active) > 1
            if not passed and (attributable or shared) and len(active) != 1:
                event = {"strategies": sorted(active)}
                if shared:
                    event["attribution"] = "shared"
                db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
                           (project, run["id"], "strategy_inconclusive",
                            "Regression cannot be attributed to a single strategy; no automatic rollback",
                            encode(event), time.time()))
            for row in db.execute("SELECT * FROM candidates WHERE project=? AND status='stable'", (project,)).fetchall():
                if row["id"] not in active:
                    continue
                current = db.execute("SELECT evidence,created FROM candidates WHERE id=? AND status='stable'",
                                     (row["id"],)).fetchone()
                if not current:
                    continue
                expected_created = active[row["id"]]
                if expected_created is None and not (passed or attributable or shared):
                    continue
                if expected_created is not None and current["created"] != expected_created:
                    continue
                try:
                    evidence = json.loads(current["evidence"] or "{}")
                except (TypeError, ValueError):
                    evidence = {}
                if not isinstance(evidence, dict):
                    evidence = {}
                try:
                    recorded_config = json.loads(recorded["config"] or "{}")
                except (TypeError, ValueError):
                    recorded_config = {}
                if not isinstance(recorded_config, dict):
                    recorded_config = {}
                if evidence.get("compatibility") and evidence["compatibility"] != compatibility(recorded_config):
                    continue
                # Only a terminal run tied to this exact generation can count in
                # the window. Historical monitor counters remain readable.
                start = row['promoted'] or row['created']
                if (expected_created is not None and timestamp(start)
                        and timestamp(recorded['started']) and timestamp(recorded['ended'])
                        and recorded['started'] >= start
                        and recorded['started'] <= recorded['ended'] <= time.time()):
                    previous = evidence.get('observation_window')
                    observation = strategy_window(previous, row, config, run['id'], recorded['ended'],
                                                  passed, attributable, shared)
                    if observation != previous:
                        evidence['observation_window'] = observation
                        db.execute("UPDATE candidates SET evidence=? WHERE id=? AND status='stable'",
                                   (encode(evidence), row['id']))
                if not passed and not attributable and not shared:
                    continue
                monitor = evidence.setdefault("monitor", {"passed": 0, "failed": 0})
                seen = monitor.setdefault("runs", [])
                if run["id"] in seen:
                    # Aggregate counts prove the attribution even when this run was
                    # already counted. Do not infer it from a truncated run list.
                    failed = monitor.get("failed")
                    shared_failed = monitor.get("shared_failed")
                    drift = evidence.get("drift")
                    if (type(failed) is int and type(shared_failed) is int
                            and failed > 0 and 0 < shared_failed <= failed):
                        attribution = "shared" if shared_failed == failed else "mixed"
                        monitor["attribution"] = attribution
                        if isinstance(drift, dict):
                            drift["attribution"] = attribution
                        db.execute("UPDATE candidates SET evidence=? WHERE id=? AND status='stable'",
                                   (encode(evidence), row["id"]))
                    # Only repair the last recorded attributable failure, and never undo
                    # a later deliberate restoration of a candidate already rolled back.
                    drift = evidence.get("drift")
                    checked = monitor.get("last_checked")
                    if (not passed and not shared and monitor.get("last_run") == run["id"]
                            and isinstance(checked, (int, float)) and isinstance(drift, dict)
                            and drift.get("reason") == "Attributable operational regression"):
                        events = db.execute("SELECT data FROM events WHERE project=? AND kind='rollback' AND created>=?",
                                            (project, checked)).fetchall()
                        already_rolled_back = False
                        for event in events:
                            try:
                                data = json.loads(event["data"] or "{}")
                            except (TypeError, ValueError):
                                continue
                            if isinstance(data, dict) and data.get("candidate") == row["id"]:
                                already_rolled_back = True
                                break
                        if not already_rolled_back:
                            self._rollback_in_transaction(db, row["id"], self._compat_for(config),
                                                          active.get(row["id"]))
                    continue
                sentinel = monitor["passed"] >= config["evolution"]["monitor_tasks"]
                # Continue observing attributable failures indefinitely. Successful
                # post-window runs are sampled deterministically to bound history.
                success_rate = 0.1
                if sentinel and passed and int(fingerprint(run["id"])[:8], 16) % 10:
                    continue
                seen.append(run["id"])
                del seen[:-512]
                monitor["phase"] = "sentinel" if sentinel else "initial"
                monitor["sampling"] = ("all_attributable_failures_and_one_in_ten_successes;"
                                       " recorded_pass_ratio_is_biased_low" if sentinel else "all")
                if sentinel:
                    monitor["success_sample_rate"] = success_rate
                monitor["passed" if passed else "failed"] += 1
                if not passed and shared:
                    monitor["shared_failed"] = monitor.get("shared_failed", 0) + 1
                # Attribution describes the cumulative failures, not just the latest run.
                shared_failed = monitor.get("shared_failed", 0)
                if shared_failed:
                    attribution = "shared" if shared_failed == monitor["failed"] else "mixed"
                elif monitor["failed"]:
                    attribution = "single"
                else:
                    attribution = "shared" if shared else "single"
                monitor["attribution"] = attribution
                if sentinel and passed:
                    monitor["sampled_passed"] = monitor.get("sampled_passed", 0) + 1
                monitor["last_run"] = run["id"]
                monitor["last_checked"] = time.time()
                # Sentinel keeps ~1/10 of successes but every failure, so the recorded
                # ratio is biased low; scale the sampled successes back up before
                # applying the 0.8 threshold. Initial-window successes were recorded
                # without sampling and keep weight 1.
                if sentinel:
                    sampled_passed = monitor.get("sampled_passed", 0)
                    estimated_passed = monitor["passed"] - sampled_passed + sampled_passed / success_rate
                    denominator = estimated_passed + monitor["failed"]
                    pass_ratio = estimated_passed / denominator if denominator else 1.0
                else:
                    total = monitor["passed"] + monitor["failed"]
                    pass_ratio = monitor["passed"] / total if total else 1.0
                if not passed or pass_ratio < 0.8:
                    if not passed:
                        reason = ("Shared operational regression; no automatic rollback" if shared
                                  else "Attributable operational regression")
                    else:
                        reason = "Observed pass ratio below 0.8"
                    drift = {"state": "watch", "phase": monitor["phase"], "reason": reason,
                             "passed": monitor["passed"], "failed": monitor["failed"],
                             "attribution": attribution}
                    if sentinel:
                        drift.update({"sampled": True, "success_sample_rate": success_rate,
                                      "sampled_passed": monitor.get("sampled_passed", 0),
                                      "unbiased_pass_ratio": round(pass_ratio, 4)})
                    evidence["drift"] = drift
                elif isinstance(evidence.get("drift"), dict) and monitor["failed"]:
                    # Preserve historical drift details while correcting its aggregate attribution.
                    evidence["drift"]["attribution"] = attribution
                db.execute("UPDATE candidates SET evidence=? WHERE id=? AND status='stable'", (encode(evidence), row["id"]))
                if not passed and not shared:
                    self._rollback_in_transaction(db, row["id"], self._compat_for(config),
                                                  active.get(row["id"]))

    @staticmethod
    def _compat_for(config):
        """配置不完整时（部分测试/降级调用）按未知兼容性处理，不阻断回滚。"""
        try:
            return compatibility(config)
        except (KeyError, TypeError):
            return None

    def _rollback_in_transaction(self, db, candidate, current=None, expected_created=None):
        row = db.execute("SELECT * FROM candidates WHERE id=?", (candidate,)).fetchone()
        if not row:
            raise ValueError("Candidate not found")
        if expected_created is not None and row["created"] != expected_created:
            # 候选已被新一代替换：这一代的失败证据不再适用于当前生效的策略。
            return
        if row["status"] == "rolled_back":
            return
        if row["status"] != "stable":
            raise ValueError("Only an active strategy can be rolled back")
        db.execute("UPDATE candidates SET status='rolled_back' WHERE id=?", (candidate,))
        restored = self.restore_parent(db, row["parent"], current, row["project"], row["kind"])
        sync_candidate(db, candidate, restored=restored["outcome"] == "restored")
        if restored["outcome"] in ("restored", "rollback_incompatible_parent"):
            sync_candidate(db, row["parent"])
        for skill in db.execute("SELECT id,evidence FROM skills WHERE project=? AND status='verified'", (row["project"],)).fetchall():
            try:
                skill_evidence = json.loads(skill["evidence"] or "{}")
            except (TypeError, ValueError):
                skill_evidence = {}
            if isinstance(skill_evidence, dict) and skill_evidence.get("candidate") == candidate:
                db.execute("UPDATE skills SET status='invalidated' WHERE id=?", (skill["id"],))
        db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
                   (row["project"], None, "rollback", self.ROLLBACK_MESSAGES[restored["outcome"]],
                    encode({"candidate": candidate, **restored}), time.time()))

    def restore_parent(self, db, parent, current, project, kind):
        """把被替换的父候选恢复为 stable；只有它能在 active_strategies 中生效时才恢复。

        可见性规则与 Runtime.active_strategies 一致：封存指纹存在时必须匹配当前配置，
        证据或内容无法解析的候选同样不可见。不匹配时保留候选并置为 ready，供用户改回
        配置后显式重新启用，而不是恢复一个静默失效的 stable。
        """
        if not parent:
            return {"outcome": "rollback_without_parent"}
        row = db.execute("SELECT content,evidence FROM candidates WHERE id=? AND project=? AND kind=? "
                         "AND status='superseded'", (parent, project, kind)).fetchone()
        if not row:
            return {"parent": parent, "outcome": "rollback_missing_parent"}
        evidence, content = decode_object(row["evidence"]), decode_object(row["content"])
        sealed = evidence.get("compatibility")
        detail = {"parent": parent, "parent_compatibility": sealed, "current_compatibility": current}
        if evidence.get("evidence_error") or content.get("evidence_error"):
            return {**detail, "outcome": "rollback_unreadable_parent"}
        if sealed and sealed != current:
            db.execute("UPDATE candidates SET status='ready' WHERE id=?", (parent,))
            return {**detail, "outcome": "rollback_incompatible_parent"}
        db.execute("UPDATE candidates SET status='stable' WHERE id=?", (parent,))
        return {**detail, "outcome": "restored"}

    def rollback(self, candidate, expected_created=None):
        # 恢复父候选前要按当前配置核对它的封存指纹；配置在事务外读取，避免持有
        # BEGIN IMMEDIATE 写事务时再从连接池借一条连接。
        row = self.store.one("SELECT project,parent FROM candidates WHERE id=?", (candidate,))
        if not row:
            raise ValueError("Candidate not found")
        current = compatibility(self.runtime.config(row["project"])) if row["parent"] else None
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._rollback_in_transaction(db, candidate, current, expected_created)


reproduce_bundle = Evolution.reproduce_bundle
verify_bundle = Evolution.verify_bundle

