"""Evidence-bound learning drafts and host-owned, non-executable guardrail specifications."""
import json
import re
import time

from .adapters import test_path
from .config import fingerprint
from .gitops import git
from .knowledge import _record, _scope, changed_paths, commit_validity, event
from .maintenance_evidence import full_sha, main_head
from .store import decode_object, encode, uid


# A seed is eligible only if this exact change is in the selected project's local history.
SEEDS = (
    ("fb1ac9947917b40f78a75d7b447069f08ce43bfc", "delivery",
     "按稳定评审 ID 去重，同一条评审的编辑不重复重排", "分别覆盖编辑和新评审 ID"),
    ("03a3963e72987993cacdf2230c21f9fb3d43d8d5", "delivery",
     "远端合并失败后退避，耗尽重试次数后终止", "验证连续失败的重试间隔和终态"),
    ("cc18a9f69ce9d1d0807217009503e2a6082fe8fb", "delivery",
     "关闭被替代 PR 前核验远端，保留已经合并的事实", "覆盖替代与远端合并交错的时序"),
    ("76f5b2f1c71eb8c5617484f97848b2ff75fb5568", "delivery",
     "复用合并后验证结果时核对基线和执行身份", "更换基线或执行身份必须重验"),
    ("d67f644c10d53eab330cb8af474eab09b95e87f3", "evolution",
     "配对实验中未完成的臂保留无结论状态", "覆盖两臂的超时、错误和缺失结论"),
)


def _draft(db, project, branch, sha, paths, category, rule, reason, gap, evidence):
    paths = _scope(paths, (), ())["paths"]
    if not full_sha(sha) or not branch or not paths:
        raise ValueError("A learning draft needs a version, branch and changed paths")
    identifier = fingerprint([project, branch, sha, category, paths, rule])
    now = time.time()
    db.execute("INSERT INTO learning_candidates(id,project,branch,category,commit_sha,paths_json,rule,reason,"
               "validation_gap,evidence_json,status,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,'pending',?,?) "
               "ON CONFLICT(id) DO NOTHING",
               (identifier, project, branch, category, sha, encode(paths), rule, reason, gap, encode(evidence), now, now))
    return identifier


def seed_history(store, project, branch="main"):
    repository = project["path"]
    head = main_head(project) if branch == "main" else git(
        repository, "--no-replace-objects", "rev-parse", "--verify", "refs/heads/" + branch + "^{commit}", local_only=True)
    drafts = []
    for sha, module, rule, gap in SEEDS:
        path = "adaptive_rsi/" + module + ".py"
        try:
            git(repository, "--no-replace-objects", "merge-base", "--is-ancestor", sha, head, local_only=True)
            parent, _, subject = git(repository, "--no-replace-objects", "show", "--no-notes", "--no-show-signature",
                                     "-s", "--format=%P%n%s", sha, local_only=True).partition("\n")
            paths = changed_paths(repository, parent.split()[0], sha)
        except (RuntimeError, ValueError, IndexError):
            continue
        if path in paths and any(test_path(p) for p in paths):
            with store.connect() as db:
                drafts.append(_draft(db, project["id"], branch, sha, [path], "correctness_fix", rule, subject, gap,
                                     {"source": "history", "head": head, "changed_paths": paths}))
    return drafts


def learn_retrospective(db, project, commits, rules, reviewed):
    """Shares the review cursor transaction. A path overlap or absent checks alone teach nothing."""
    for rule in rules:
        key = fingerprint(rule)
        if not db.execute("SELECT 1 FROM project_knowledge WHERE project=? AND legacy_rule_id=?", (project, key)).fetchone():
            _record(db, project, "maintenance_rule", rule["rule"], rule["reason"] + "\n" + rule["validation"],
                    branch="main", scope=_scope(rule["paths"], (), ()), legacy_rule_id=key,
                    validity=reviewed[key], provenance={"commit_sha": rule["sha"], "source": "retrospective",
                                                             "pr": rule["pr"]})
    for sha, commit in commits.items():
        for clue in commit["review_clues"]:
            if clue["kind"] != "explicit_revert" or not commit["paths"]:
                continue
            try:
                _draft(db, project, "main", sha, commit["paths"][:8], "correctness_fix",
                       "重新引入已撤销改动前，验证原撤销原因已消除", commit["subject"] or "Explicit revert",
                       "回放被撤销版本与修订版本的差异", clue)
            except ValueError:
                # A non-portable Git path is never a prompt anchor.
                continue


def _correction_pair(versions):
    initial, revised = versions.get("initial_candidate_sha"), versions.get("agent_revised_sha")
    external = versions.get("external_head_sha")
    return (revised or initial, external) if external else (initial, revised)


def classify_rework(versions, paths, *, reviews=(), retries=(), original_paths=(), final_paths=(), added_tests=()):
    """Classify a version-linked correction. Review bodies are evidence, never executable rules."""
    agent, corrected = _correction_pair(versions)
    chain = (versions.get("base_sha"), versions.get("initial_candidate_sha"), agent, corrected)
    if not all(full_sha(s) for s in chain) or corrected == agent or not paths:
        return "unclassified"
    heads = versions.get("external_heads") or []
    if not isinstance(heads, list) or (heads and (heads[-1] != corrected or not all(full_sha(h) for h in heads))):
        return "unclassified"
    if versions.get("post_merge_outcome") in ("regressed", "reverted"):
        return "unclassified"
    comments = [r["body"] for r in reviews if isinstance(r, dict) and r.get("state") == "CHANGES_REQUESTED"
                and r.get("head") == agent and isinstance(r.get("body"), str)
                and (not r.get("path") or r["path"] in paths)]
    body = "\n".join(comments).lower()
    if re.search(r"new requirement|requirements? changed|需求变更|新增需求", body):
        return "requirement_change"
    if re.search(r"nit:|formatting|naming|style only|命名|格式|风格", body):
        return "style_preference"
    if (versions.get("external_head_sha") and set(added_tests) == set(paths)
            and all(test_path(p) for p in paths)):
        return "verification_addition"
    if original_paths and not set(original_paths).intersection(paths):
        return "unrelated"
    if (set(final_paths) < set(original_paths) and set(paths) == set(original_paths) - set(final_paths)
            and re.search(r"out of scope|unrelated|remove|超出范围|无关|移除", body)):
        return "scope_shrink"
    retry_fixed = any(isinstance(r, dict) and r.get("failed_sha") == agent and r.get("passed_sha") == corrected
                      and r.get("check") for r in retries)
    if not retry_fixed and re.search(r"\b(no|not a|without) (bug|regression|crash)\b|没有错误|无回归", body):
        return "unclassified"
    if retry_fixed or re.search(r"\b(bug|incorrect|wrong|regression|crash|race condition)\b|错误|崩溃|回归|竞态|误判", body):
        return "correctness_fix"
    return "unclassified"


CORRECTIONS = {
    "correctness_fix": ("重放已确认的问题并核对修复后的行为", "原候选存在评审指出的问题或同一检查失败",
                        "补充能区分原候选与更正版本的回归断言"),
    "verification_addition": ("保留人工补充的验证用例", "外部接手后新增测试文件", "检查新增用例在原候选上的结果"),
    "scope_shrink": ("按评审要求排除任务范围外的改动", "外部接手后撤销了超范围的文件改动",
                     "增加允许改动的路径断言"),
}


def extract_rework(store, project, versions, *, branch, reviews=(), retries=(), run_id=None):
    """Read only local objects. A squash merge cannot be substituted for the missing corrective diff."""
    base = versions.get("base_sha")
    agent, corrected = _correction_pair(versions)
    if not all(full_sha(s) for s in (base, agent, corrected, versions.get("initial_candidate_sha"))) or agent == corrected:
        return None
    repo = project["path"]
    try:
        git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", base, agent, local_only=True)
        git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", agent, corrected, local_only=True)
        paths = changed_paths(repo, agent, corrected)
        if not 1 <= len(paths) <= 32:
            return None
        original, final = changed_paths(repo, base, agent), changed_paths(repo, base, corrected)
        added = git(repo, "--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv", "--diff-filter=A",
                    "--name-only", "-z", agent, corrected, "--", local_only=True).split("\0")
    except (ValueError, RuntimeError):
        return None
    category = classify_rework(versions, paths, reviews=reviews, retries=retries, original_paths=original,
                               final_paths=final, added_tests=[p for p in added if p and test_path(p)])
    if category not in CORRECTIONS:
        return None
    rule, reason, gap = CORRECTIONS[category]
    # Keep the specific observed symptom in the pending draft. Raw reviews remain untrusted evidence.
    matched = next((r["body"] for r in reviews if isinstance(r, dict) and r.get("head") == agent and
                    r.get("state") == "CHANGES_REQUESTED" and isinstance(r.get("body"), str) and
                    (not r.get("path") or r["path"] in paths)), None)
    if matched:
        reason += "\n" + matched[:500]
    elif retries:
        checks = sorted({r["check"] for r in retries if isinstance(r, dict) and isinstance(r.get("check"), str)
                         and r.get("failed_sha") == agent and r.get("passed_sha") == corrected})
        if checks:
            gap += "\n" + ", ".join(checks)[:500]
    # A reviewed correction stays branch-local until its changed files are visible on main.
    sha = corrected
    if branch == "main":
        merged = versions.get("merge_sha")
        if not full_sha(merged):
            return None
        try:
            git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", merged, main_head(project), local_only=True)
            if merged != corrected and commit_validity(repo, merged, paths) != commit_validity(repo, corrected, paths):
                return None
        except (RuntimeError, ValueError):
            return None
        sha = merged
    evidence = {"source": "rework", "versions": versions, "reviews": reviews, "retries": retries, "run_id": run_id}
    with store.connect() as db:
        return _draft(db, project["id"], branch, sha, paths, category, rule, reason, gap, evidence)


def learn_recent(store, project, max_items=12, *, run_ids=None, checkpoint=None):
    """Maintenance performs bounded, offline extraction without touching delivery or the review cursor."""
    from .delivery import pr_feedback_context

    if type(max_items) is not int or not 1 <= max_items <= 64:
        raise ValueError("Invalid learning batch")
    scope, ids = "", ()
    if run_ids is not None:
        ids = tuple(run_ids)
        if not ids or len(ids) > max_items:
            raise ValueError("Choose a bounded set of runs")
        scope = "AND id IN (" + ",".join("?" for _ in ids) + ") "
    rows = store.query("SELECT id,task,result FROM (SELECT id,task,state,result FROM runs WHERE project=? " + scope +
                       "ORDER BY started DESC LIMIT ?) WHERE state IN ('pr_open','unverified_merge','merged','superseded') "
                       "AND length(CAST(result AS BLOB))<=1048576 AND CASE WHEN json_valid(result) THEN "
                       "json_extract(result,'$.human_takeover')=1 OR "
                       "json_extract(result,'$.pr_versions.agent_revised_sha') IS NOT NULL END LIMIT ?",
                       (project["id"], *ids, max_items * 8, max_items))
    drafts = []
    for row in rows:
        if checkpoint:
            checkpoint()
        result = decode_object(row["result"])
        versions = result.get("pr_versions")
        if not isinstance(versions, dict):
            continue
        feedback = [r for r in pr_feedback_context(store, project["id"], row["task"]) if r.get("run") == row["id"]]
        reviews = [r for r in feedback if r.get("kind") == "review"]
        if isinstance(result.get("takeover_reviews"), list):
            reviews.extend(result["takeover_reviews"])
        _, corrected = _correction_pair(versions)
        checks = result.get("revision_checks")
        passed = checks.get("passed") if isinstance(checks, dict) and checks.get("head") == corrected else []
        if not isinstance(passed, list):
            passed = []
        retries = [{"failed_sha": r.get("head"), "passed_sha": corrected, "check": r["name"]}
                   for r in feedback if r.get("kind") == "ci" and r.get("state") == "FAILURE" and r.get("name")
                   and r["name"] in passed]
        target = store.setting("run-baseline:" + row["id"])
        matched = (result.get("includes_external_changes") if versions.get("external_head_sha")
                   else result.get("merged_verified_candidate"))
        landed = (result.get("merge_target_verified") is True and matched is True
                  and isinstance(target, dict) and target.get("branch") == "main" and result.get("remote_merged") is True
                  and result.get("merged_sha") == versions.get("merge_sha"))
        branch = "main" if landed else "pr/" + row["id"]
        identifier = extract_rework(store, project, versions, branch=branch, reviews=reviews, retries=retries, run_id=row["id"])
        if identifier:
            drafts.append(identifier)
    return drafts


def decide_candidate(store, project, identifier, *, reviewer, decision, supersedes=None, edits=None):
    if not isinstance(reviewer, str) or not reviewer.strip() or decision not in ("confirmed", "ignored"):
        raise ValueError("Explicit reviewer and decision required")
    if edits is not None and (decision != "confirmed" or not isinstance(edits, dict) or not edits
                              or set(edits) - {"rule", "reason", "validation_gap"}
                              or any(not isinstance(v, str) or not v.strip() or "\0" in v or len(v) > 1800
                                     for v in edits.values())):
        raise ValueError("Invalid draft edits")
    pending = store.one("SELECT c.*,p.path FROM learning_candidates c JOIN projects p ON c.project=p.id "
                        "WHERE c.id=? AND c.project=? AND c.status='pending'", (identifier, project))
    if not pending:
        raise ValueError("No pending candidate for this project")
    if decision == "confirmed":
        # Bind to what the reviewer can see now. Old seeds can have several subsequent edits.
        head = pending["commit_sha"]
        if pending["branch"] == "main":
            head = main_head(pending)
            git(pending["path"], "--no-replace-objects", "merge-base", "--is-ancestor",
                pending["commit_sha"], head, local_only=True)
        validity = commit_validity(pending["path"], head, json.loads(pending["paths_json"]))
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM learning_candidates WHERE id=? AND project=? AND status='pending'",
                         (identifier, project)).fetchone()
        if not row or row["updated"] != pending["updated"]:
            raise ValueError("No pending candidate for this project")
        knowledge_id = None
        if decision == "confirmed":
            evidence = json.loads(row["evidence_json"])
            kind = "verification_asset" if row["category"] == "verification_addition" else "maintenance_rule"
            reviewed = {**dict(row), **(edits or {})}
            knowledge_id = _record(db, project, kind, reviewed["rule"],
                                   reviewed["reason"] + "\n" + reviewed["validation_gap"],
                                   branch=row["branch"], scope=_scope(json.loads(row["paths_json"]), (), ()),
                                   provenance={"commit_sha": row["commit_sha"], "candidate": identifier,
                                               "edited_fields": sorted(edits or {}),
                                               "confirmed_by": reviewer, "run_id": evidence.get("run_id")},
                                   validity=validity, supersedes=supersedes)
        db.execute("UPDATE learning_candidates SET status=?,knowledge_id=?,decided_by=?,updated=? WHERE id=?",
                   (decision, knowledge_id, reviewer, time.time(), identifier))
        return knowledge_id


# These checks consume host observations only. No model-supplied expression, shell command,
# acceptance threshold or ability to turn a failing host check into a pass.
GUARDRAILS = ("conclusive_arms", "activation_parity", "human_takeover")


def violation(kind, sample):
    if not isinstance(sample, dict):
        raise ValueError("A structured observation is required")
    if kind == "conclusive_arms":
        decisions = sample["decisions"]
        if not isinstance(decisions, list) or len(decisions) != 2:
            raise ValueError("Two arm observations required")
        unknown = any(d not in ("pass", "fail") for d in decisions)
        return unknown and (sample["state"] != "insufficient_evidence" or bool(sample.get("interaction_only"))
                            or any(sample.get(k) for k in ("wins", "losses", "ties")))
    if kind == "activation_parity":
        if any(not isinstance(sample.get(k), (list, dict)) for k in ("experiment", "production")):
            raise ValueError("Both activation sets are required")
        return sample["experiment"] != sample["production"]
    if kind == "human_takeover":
        if type(sample.get("human_takeover")) is not bool or sample.get("action") not in ("observe", "deliver", "close", "merge"):
            raise ValueError("A takeover state and action are required")
        return bool(sample["human_takeover"] and (sample["action"] in ("deliver", "close", "merge") or
                    sample.get("includes_external_changes") and sample.get("merged_verified_candidate")))
    raise ValueError("Unknown host check")


def replay_guardrail(kind, mistakes, correct, exceptions):
    started = time.perf_counter()
    if kind not in GUARDRAILS or not all(isinstance(group, list) and group for group in (mistakes, correct, exceptions)):
        raise ValueError("Replay requires mistakes, correct implementations and legitimate exceptions")
    try:
        json.dumps([mistakes, correct, exceptions], allow_nan=False)
        catches, alarms, exempt = [sum(violation(kind, case) for case in group)
                                   for group in (mistakes, correct, exceptions)]
    except (KeyError, TypeError, RecursionError, ValueError) as exc:
        raise ValueError("Invalid historical replay") from exc
    return {"kind": kind, "mistakes": len(mistakes), "correct": len(correct), "exceptions": len(exceptions),
            "detected": catches, "false_positives": alarms + exempt, "exception_failures": exempt,
            "detection_rate": catches / len(mistakes), "false_positive_rate": (alarms + exempt) / (len(correct) + len(exceptions)),
            "elapsed_seconds": time.perf_counter() - started, "digest": fingerprint([kind, mistakes, correct, exceptions])}


def _verify_commits(repository, history):
    if not history:
        return
    if not all(full_sha(sha) for sha in history):
        raise ValueError("Historical mistakes require a full commit SHA")
    try:
        # Resolve the whole batch locally, without one subprocess per HTTP sample.
        commits = git(repository, "--no-replace-objects", "rev-list", "--no-walk", *sorted(history), "--",
                      local_only=True, timeout=10)
    except (OSError, RuntimeError) as exc:
        raise ValueError("Cannot verify the reviewed commit") from exc
    if set(commits.splitlines()) != history:
        raise ValueError("Cannot verify the reviewed commit")


class Guardrails:
    """Only the trusted host may install an identity verifier. No verifier means no enforcement."""
    def __init__(self, store, verify_human=None):
        self.store = store
        self.verify_human = verify_human

    @staticmethod
    def _lessons(db, project, knowledge_id, bound=None):
        source = db.execute("SELECT * FROM project_knowledge WHERE project=? AND id=? AND status='confirmed'",
                            (project, knowledge_id)).fetchone()
        if not source:
            raise ValueError("Confirmed knowledge required")
        peers = db.execute("SELECT id,provenance_json FROM project_knowledge k WHERE project=? AND branch=? "
                           "AND kind=? AND scope_json=? AND title=? AND content=? AND validity_json=? AND "
                           "(status='confirmed' OR (status='superseded' AND EXISTS (SELECT 1 FROM knowledge_events e "
                           "WHERE e.project=k.project AND e.knowledge_id=k.id AND e.kind='superseded' "
                           "AND json_extract(e.evidence_json,'$.duplicate_of')=?))) ORDER BY id",
                           (project, source["branch"], source["kind"], source["scope_json"], source["title"],
                            source["content"], source["validity_json"], knowledge_id)).fetchall()
        lessons = {}
        for row in peers:
            if bound is not None and row["id"] not in bound:
                continue
            origin = decode_object(row["provenance_json"])
            sha, run = origin.get("commit_sha"), origin.get("run_id")
            if sha:
                if not full_sha(sha):
                    raise ValueError("Invalid lesson commit")
                lessons[row["id"]] = ("commit", sha)
            elif run and db.execute("SELECT 1 FROM runs WHERE project=? AND id=?", (project, run)).fetchone():
                lessons[row["id"]] = ("run", run)
        if len(set(lessons.values())) < 2:
            raise ValueError("Repeated independent lessons required")
        return source["branch"], lessons

    def compile(self, project, knowledge_id, name, kind, *, proposed_by, tier="observe"):
        if (kind not in GUARDRAILS or tier not in ("observe", "advise", "enforce")
                or not isinstance(name, str) or not name.strip() or len(name) > 200 or "\0" in name
                or not isinstance(proposed_by, str) or not proposed_by.strip()):
            raise ValueError("Choose a named host check and proposer")
        with self.store.connect() as db:
            branch, lessons = self._lessons(db, project, knowledge_id)
            path = db.execute("SELECT path FROM projects WHERE id=?", (project,)).fetchone()[0]
        _verify_commits(path, {value for origin, value in lessons.values() if origin == "commit"})
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (branch, lessons) != self._lessons(db, project, knowledge_id):
                raise ValueError("Guardrail changed during review")
            identifier, now = uid(), time.time()
            spec = {"kind": kind, "version": 1, "branch": branch}
            evidence = {"lessons": list(lessons), "proposed_by": proposed_by.strip(), "requested_tier": tier}
            db.execute("INSERT INTO guardrail_assets(id,project,knowledge_id,name,kind,tier,spec_json,evidence_json,"
                       "status,created,updated) VALUES (?,?,?,?,?,'observe',?,?,'active',?,?)",
                       (identifier, project, knowledge_id, name, kind, encode(spec), encode(evidence), now, now))
            event(db, project, knowledge_id, "compiled_guardrail", {"asset": identifier, **spec, **evidence})
            return identifier

    def _asset(self, project, identifier):
        row = self.store.one("SELECT g.*,p.path,k.branch FROM guardrail_assets g JOIN projects p ON p.id=g.project "
                             "JOIN project_knowledge k ON k.id=g.knowledge_id WHERE g.id=? AND g.project=? "
                             "AND g.status='active' AND k.status='confirmed'", (identifier, project))
        if not row:
            raise ValueError("No active guardrail")
        return row

    def replay(self, project, identifier, mistakes, correct, exceptions):
        row = self._asset(project, identifier)
        if row["tier"] == "enforce":
            raise ValueError("Replay changes require a new review")
        report = replay_guardrail(row["kind"], mistakes, correct, exceptions)
        cases = [mistakes, correct, exceptions]
        if len(encode(cases).encode()) > 512000:
            raise ValueError("Replay evidence exceeds the asset budget")
        history = {case.get("commit_sha") for case in mistakes}
        _verify_commits(row["path"], history | {c["commit_sha"] for group in (correct, exceptions)
                                                for c in group if "commit_sha" in c})
        report.update(history=sorted(history), spec=fingerprint(row["spec_json"]), cases=cases)
        evidence = {**json.loads(row["evidence_json"]), "replay": report}
        with self.store.connect() as db:
            if not db.execute("UPDATE guardrail_assets SET evidence_json=?,updated=? WHERE id=? AND status='active' "
                              "AND updated=? AND tier=?", (encode(evidence), time.time(), identifier,
                                                          row["updated"], row["tier"])).rowcount:
                raise ValueError("Guardrail changed during replay")
            self.store.event("guardrail_replayed", "Guardrail replay completed", project,
                             data={"asset": identifier, **{k: v for k, v in report.items() if k != "cases"}}, db=db)
        return report

    def retire(self, project, identifier, reason, *, reviewer):
        if (not isinstance(reason, str) or not reason.strip() or len(reason) > 2000 or "\0" in reason
                or not isinstance(reviewer, str) or not reviewer.strip()):
            raise ValueError("A revocation reason is required")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT knowledge_id,tier,evidence_json FROM guardrail_assets "
                             "WHERE project=? AND id=? AND status='active'", (project, identifier)).fetchone()
            if not row:
                raise ValueError("No active guardrail")
            retirement = {"asset": identifier, "knowledge_id": row["knowledge_id"], "tier": row["tier"],
                          "reason": reason, "reviewer": reviewer, "at": time.time()}
            evidence = {**json.loads(row["evidence_json"]), "retirement": retirement}
            db.execute("UPDATE guardrail_assets SET status='retired',evidence_json=?,updated=? "
                       "WHERE project=? AND id=?", (encode(evidence), retirement["at"], project, identifier))
            self.store.event("guardrail_retired", "Guardrail retired", project, data=retirement, db=db)

    def promote(self, project, identifier, tier, *, receipt=None, source=None, replay_digest=None):
        row = self._asset(project, identifier)
        if (row["tier"], tier) not in (("observe", "advise"), ("advise", "enforce")):
            raise ValueError("Guardrail promotion must advance one tier")
        evidence = json.loads(row["evidence_json"])
        reviewer = None
        if tier == "enforce":
            report = evidence.get("replay", {})
            cases = report.get("cases") if isinstance(report, dict) else None
            if (row["false_positives"] or not isinstance(cases, list) or len(cases) != 3
                    or report.get("spec") != fingerprint(row["spec_json"])):
                raise ValueError("Clean, complete historical replay required")
            # Recompute from the bound cases. Edited summary counters cannot authorize enforcement.
            try:
                checked = replay_guardrail(row["kind"], *cases)
                history = {sample["commit_sha"] for sample in cases[0]}
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("Invalid historical replay") from exc
            if (not all(full_sha(sha) for sha in history) or report.get("history") != sorted(history)
                    or checked["detected"] != checked["mistakes"] or checked["false_positives"]
                    or any(report.get(key) != value for key, value in checked.items() if key != "elapsed_seconds")):
                raise ValueError("Clean, complete historical replay required")
            if replay_digest is not None and replay_digest != checked["digest"]:
                raise ValueError("A matching replay digest is required for enforcement")
            _verify_commits(row["path"], history)
            identity = self.verify_human(project, identifier, report["digest"], receipt) if (
                self.verify_human and receipt is not None) else None
            if isinstance(identity, dict) and identity.get("type") == "human":
                reviewer = identity.get("id")
            if (not isinstance(reviewer, str) or not reviewer.strip()
                    or reviewer.strip() == evidence["proposed_by"].strip()):
                raise ValueError("Independent human confirmation required")
            reviewer = reviewer.strip()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._lessons(db, project, row["knowledge_id"], evidence["lessons"])
            if not db.execute("UPDATE guardrail_assets SET tier=?,confirmed_by=?,updated=? WHERE project=? AND id=? "
                              "AND tier=? AND status='active' AND updated=?",
                              (tier, reviewer, time.time(), project, identifier, row["tier"], row["updated"])).rowcount:
                raise ValueError("Guardrail changed during review")
            event(db, project, row["knowledge_id"], "tier_changed",
                  {"asset": identifier, "tier": tier, "confirmed_by": reviewer, "source": source})

    def verify_candidate(self, project, branch, run_id, task_id, base, patch_hash, evaluation, strategies, skills):
        from .evaluator import guardrail_arms
        from .graph_engine import _takeover
        from .pipeline import experiment_skill_context

        # Reused evaluations may carry the previous round's observations.
        if "guardrails" in evaluation:
            evaluation = {key: value for key, value in evaluation.items() if key != "guardrails"}
        assets = self.store.query("SELECT g.id,g.kind FROM guardrail_assets g JOIN project_knowledge k "
                                  "ON k.id=g.knowledge_id AND k.project=g.project WHERE g.project=? "
                                  "AND g.status='active' AND k.status='confirmed' AND k.branch=? ORDER BY g.id",
                                  (project, branch))
        if not assets:
            return evaluation
        with self.store.connect() as db:
            takeover = _takeover(db, run_id)

        def activations(items):
            return [item.get("evidence", {}).get("candidate") for item in items]
        samples = {"conclusive_arms": guardrail_arms(evaluation),
                   "activation_parity": {"experiment": activations(experiment_skill_context(skills, strategies)),
                                         "production": activations(skills)},
                   "human_takeover": {"human_takeover": takeover, "action": "deliver"}}
        results = []
        for asset in assets:
            sample = {**samples[asset["kind"]], "commit_sha": base, "patch_hash": patch_hash}
            result = self.check(project, asset["id"], branch, sample, run_id=run_id, task_id=task_id,
                                production=True)
            results.append({"asset": asset["id"], "kind": asset["kind"], **result})
        evaluation = {**evaluation, "guardrails": results}
        if any(result["blocked"] for result in results):
            evaluation.update(decision="fail", reason="An enforced project guardrail blocked this candidate",
                              failure={"code": "guardrail", "action": "inspect_evidence"})
        return evaluation

    def check(self, project, identifier, branch, sample, *, run_id=None, task_id=None, production=False):
        row = self._asset(project, identifier)
        if branch != row["branch"]:
            raise ValueError("Wrong branch")
        hit = violation(row["kind"], sample)
        blocked = hit and row["tier"] == "enforce"
        if blocked:
            evidence = decode_object(row["evidence_json"])
            replay = evidence.get("replay") or {}
            if (not row["confirmed_by"] or row["confirmed_by"] == evidence.get("proposed_by") or
                    replay.get("spec") != fingerprint(row["spec_json"]) or not replay.get("digest")):
                raise ValueError("Enforcement lacks independent replay approval")
        result = {"blocked": blocked}
        if hit:
            proof = {"asset": identifier, "tier": row["tier"], "sample": sample}
            if production:
                proof.update(stage="verification", source="production", kind=row["kind"], branch=branch,
                             spec_hash=fingerprint(row["spec_json"]), confirmed_by=row["confirmed_by"],
                             replay_digest=decode_object(row["evidence_json"]).get("replay", {}).get("digest"))
            if production or row["tier"] != "observe":
                result["evidence"] = proof
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM guardrail_assets WHERE id=? AND status='active' AND updated=?",
                                  (identifier, row["updated"])).fetchone():
                    raise ValueError("Guardrail changed during evaluation")
                hit_seq = event(db, project, row["knowledge_id"], "guardrail_hit", proof, run_id=run_id,
                                task_id=task_id, commit_sha=sample.get("commit_sha"))
                if production and blocked and run_id:
                    event(db, project, row["knowledge_id"], "prevented_regression", {**proof, "hit_seq": hit_seq},
                          run_id=run_id, task_id=task_id, commit_sha=sample.get("commit_sha"))
        return result

    def adjudicate(self, project, hit_seq, *, confirmed, receipt):
        """Count an intervention once, only after human review of the specific stored observation."""
        hit = self.store.one("SELECT * FROM knowledge_events WHERE project=? AND seq=? AND kind='guardrail_hit'",
                             (project, hit_seq))
        if not hit or type(confirmed) is not bool or not self.verify_human or receipt is None:
            raise ValueError("A recorded observation and human review are required")
        proof = json.loads(hit["evidence_json"])
        asset = proof["asset"]
        digest = fingerprint([hit_seq, proof, confirmed])
        reviewer = self.verify_human(project, asset, digest, receipt)
        if not isinstance(reviewer, dict) or reviewer.get("type") != "human" or not reviewer.get("id"):
            raise ValueError("Human review required")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM knowledge_events WHERE project=? AND knowledge_id=? AND "
                          "(kind='guardrail_reviewed' OR (kind='prevented_regression' AND "
                          "coalesce(json_extract(evidence_json,'$.source'),'') <> 'production')) AND "
                          "json_extract(evidence_json,'$.hit_seq')=?", (project, hit["knowledge_id"], hit_seq)).fetchone():
                raise ValueError("Observation was already reviewed")
            prevented = confirmed and proof["tier"] == "enforce"
            db.execute("UPDATE guardrail_assets SET true_catches=true_catches+?,false_positives=false_positives+?,"
                       "updated=? WHERE id=? AND project=?", (confirmed, not confirmed, time.time(), asset, project))
            if prevented:
                db.execute("UPDATE project_knowledge SET proven_count=proven_count+1 WHERE id=?", (hit["knowledge_id"],))
            event(db, project, hit["knowledge_id"], "guardrail_reviewed",
                  {"asset": asset, "hit_seq": hit_seq, "confirmed": confirmed, "reviewer": reviewer["id"]},
                  task_id=hit["task_id"], run_id=hit["run_id"], commit_sha=hit["commit_sha"])
