import json
import html
import hashlib
import re
import time
from datetime import datetime
from pathlib import Path

from .adaptive_routing import observe_terminal
from .config import fingerprint, merge
from .delivery_approval import (APPROVAL_PREFIX, RUN_FIELDS, TASK_FIELDS, approval_version, authority,
                                setting, verification_contract)
from .gitops import git, origin_repository, snapshot
from .process import Cancelled, ProcessError, checked
from .store import encode, uid


class StaleCandidate(RuntimeError):
    pass


def _public_text(value, limit=4000):
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(value or "")).replace("\r", " ").replace("\n", " ").strip()
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("@", "＠")
    return text[:limit]


def _json_object(raw):
    """Parse a JSON field that may be missing, malformed, or a non-object value."""
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        value = None
    return value if isinstance(value, dict) else {}


def _dict_field(mapping, key):
    """Read a dict-valued field; historical rows may store any JSON type there."""
    value = mapping.get(key) if isinstance(mapping, dict) else None
    return value if isinstance(value, dict) else {}


def _check_counts(checks):
    """每组的通过数/总数；坏行忽略，已知组按固定顺序排在前面便于评审对照。"""
    groups = []
    for label, rows in (checks.items() if isinstance(checks, dict) else []):
        if not isinstance(rows, list):
            continue
        total = passed = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            total += 1
            if row.get("passed") is True:
                passed += 1
        if total:
            groups.append((label, passed, total))
    known = ["baseline", "candidate", "candidate_full", "acceptance_baseline", "acceptance_candidate"]
    return ([row for name in known for row in groups if row[0] == name] +
            [row for row in groups if row[0] not in known])


def _failure_count(checks):
    if isinstance(checks, list):
        rows = [row for row in checks if isinstance(row, dict)]
    elif isinstance(checks, dict):
        rows = [row for values in checks.values() if isinstance(values, list)
                for row in values if isinstance(row, dict)]
    else:
        rows = []
    return sum(1 for row in rows if row.get("passed") is not True)


def _short_hash(value):
    """验收契约与补丁哈希只公开前 12 位，且只保留字母数字。"""
    digits = re.sub(r"[^0-9a-zA-Z]", "", value)[:12] if isinstance(value, str) else ""
    return digits if len(digits) >= 6 else ""


PR_CHECK_GROUPS = 8


def pr_body(task, run, outcome):
    """Explain the delivered behavior and evidence without publishing private task text."""
    value = outcome.get("value")
    if not isinstance(value, dict):
        value = {}
    review = outcome.get("review")
    if not isinstance(review, dict):
        review = {}
    evaluation = outcome.get("evaluation")
    if not isinstance(evaluation, dict):
        evaluation = {}
    files = outcome.get("files")
    if not isinstance(files, list):
        files = []
    lines = ["## 解决的问题", "", _public_text(task["title"], 500), ""]
    if value.get("benefit"):
        lines += ["## 预期效果", "", _public_text(value["benefit"]), ""]
    lines += ["## 改动", "", _public_text(outcome.get("summary")) or "完成经过验证的改进。", ""]
    if files:
        visible = files[:50]
        file_lines = ["- <code>" + html.escape(path).replace("`", "&#96;").replace("\n", "&#10;").replace("\r", "&#13;") + "</code>" for path in visible]
        if len(files) > 50:
            file_lines.append(f"- <code>... 还有 {len(files) - 50} 个文件 ...</code>")
        lines += ["修改文件：", "", *file_lines, ""]
    evidence = []
    groups = _check_counts(evaluation.get("checks"))
    if groups:
        shown = groups[:PR_CHECK_GROUPS]
        line = "- 本地检查统计：" + "、".join(
            _public_text(label, 40) + " %d/%d" % (passed, total) for label, passed, total in shown)
        if len(groups) > len(shown):
            line += "（仅列前 %d 组）" % len(shown)
        evidence.append(line)
    failures = bounded_failures(evaluation)
    if failures:
        line = "- 失败检查：" + "；".join(
            " / ".join(part for part in (_public_text(row.get("group"), 80),
                                         _public_text(row.get("name"), 200)) if part)
            for row in failures)
        failed = _failure_count(evaluation.get("checks"))
        if failed > len(failures):
            line += "（已截断：共 %d 项失败，仅列前 %d 条）" % (failed, len(failures))
        evidence.append(line)
    acceptance_hash = _short_hash(evaluation.get("acceptance_hash"))
    if acceptance_hash:
        evidence.append("- 验收契约哈希：`" + acceptance_hash + "`")
    patch_hash = _short_hash(outcome.get("patch_hash"))
    if patch_hash:
        evidence.append("- 候选补丁哈希：`" + patch_hash + "`")
    if evaluation.get("decision") != "pass" and evaluation.get("reason"):
        evidence.append("- 未通过原因：" + _public_text(evaluation["reason"], 500))
    # 读者只有 PR 页面：本地证据不能混同远端 CI，且运行目录会在保留期后删除。
    evidence.append("- 本地固定检查与独立验收由本机执行，完整报告保存在本机状态目录（默认保留 30 天）；"
                    "GitHub CI 结果以 PR 检查页为准。")
    lines += ["## 验证", "",
              "- 原始回归与候选完整检查：" + ("通过" if evaluation.get("decision") == "pass" else "未通过"),
              "- 独立验收：" + ("通过" if _dict_field(evaluation, "improvement").get("decision") == "pass" else "见运行记录"),
              "- 独立代码评审：" + ("通过" if review.get("decision") == "pass" else "未通过"),
              *evidence,
              "", "## 运行信息", "",
              "- 运行：`" + run["id"] + "`",
              "- 基线：`" + run["base"] + "`"]
    if value.get("inaction"):
        lines += ["", "如果不做这次修改：" + _public_text(value["inaction"])]
    return "\n".join(lines) + "\n"


def github_git(root, *args, timeout=60):
    return git(root, "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", *args, timeout=timeout)


def baseline(runtime, project, config):
    repo = config["github"]["repository"]
    if not repo:
        return project["path"], git(project["path"], "rev-parse", "HEAD"), ""
    if repo.lower() != origin_repository(project["path"]).lower():
        raise RuntimeError("Baseline repository must match project origin")
    branch = config["delivery"]["base_branch"] or checked(
        ["gh", "repo", "view", repo, "--json", "defaultBranchRef", "--jq", ".defaultBranchRef.name"])
    # 基线锁按项目隔离：锁内的网络 fetch 不再让其他项目的基线刷新全局串行等待。
    with runtime.baseline_lock_for(project["id"]):
        cache = runtime.store.root / "remotes" / project["id"]
        if not cache.exists():
            checked(["git", "init", "--bare", "--quiet", str(cache)])
        # fetch 更新引用时锁文件在子目录（如 refs/heads/rsi-baseline.lock），
        # 顶层 *.lock 匹配不到；残留锁会让该项目每次 fetch 都 cannot lock ref。
        for lock in cache.glob("**/*.lock"):
            try:
                lock.unlink()
            except OSError:
                pass
        # 同一 tick 内的共享读数由调用方经 tick_baselines/shared 传入；本函数始终实时
        # fetch，保证 publish 密封判定与自动合并准入复核永不错过远端变更。
        github_git(cache, "fetch", "--quiet", "--no-tags", "https://github.com/" + repo + ".git",
            "+refs/heads/" + branch + ":refs/heads/rsi-baseline", timeout=180)
        sha = git(cache, "rev-parse", "refs/heads/rsi-baseline")
        # 基线身份只经返回值传播；旧版写入的 settings 键没有读取方，且每次 fetch
        # 覆写同一键，已停止写入并由维护清理存量行。
        return str(cache), sha, branch


# 精确读同时承载合并门禁、superseded 身份校验与反馈观测，comments/reviews 只在
# 单条读里取。曾用同一组字段做全仓库 gh pr list 批量索引，但本仓库 100 条查询
# 稳定 502/504（GraphQL 网关约 10 秒上限），且满页无法证明没有下一页；受跟踪
# PR 数量很小，逐条精确读（实测 PR #450 为 0.67 秒/9.7KB）比一次失败的批量读更可靠。
PR_FIELDS = ("url,state,headRefOid,headRefName,headRepository,headRepositoryOwner,baseRefOid,baseRefName,"
             "mergeable,mergeStateStatus,reviewDecision,statusCheckRollup,mergeCommit,mergedAt,isDraft,comments,reviews")


def pr_versions(outcome, policy, original=None):
    """Keep B0 and A0 immutable when the system advances its published head."""
    versions = _dict_field(outcome, "pr_versions")
    if not versions:
        initial = original if isinstance(original, dict) and original.get("head") and original.get("base") else policy
        versions = {"base_sha": initial["base"], "initial_candidate_sha": initial["head"],
                    "agent_revised_sha": None, "external_head_sha": None, "external_heads": [],
                    "merge_sha": None, "post_merge_outcome": None}
        outcome["pr_versions"] = versions
    if policy["head"] != versions.get("initial_candidate_sha"):
        versions["agent_revised_sha"] = policy["head"]
    return versions


def _observe_takeover(store, run, outcome, policy, pr, now, sealed_target):
    """Classify the final head independently of how many open snapshots we saw."""
    versions = pr_versions(outcome, policy)
    head = pr.get("headRefOid")
    external = isinstance(head, str) and bool(head) and head != policy["head"]
    state = pr.get("state")
    merged = state == "MERGED"
    target_matches = sealed_target and pr.get("baseRefName", policy["branch"]) == policy["branch"]
    if state in ("OPEN", "MERGED", "CLOSED"):
        outcome["remote_merged"] = merged
    if merged:
        oid = _dict_field(pr, "mergeCommit").get("oid")
        versions["merge_sha"] = oid if isinstance(oid, str) and oid else None
        outcome.update(merge_target_verified=bool(target_matches),
                       merged_initial_candidate=bool(target_matches and head == versions.get("initial_candidate_sha")),
                       merged_verified_candidate=bool(target_matches and head == policy["head"]),
                       includes_external_changes=external if head else None)
    if external or (head and head == versions.get("agent_revised_sha")):
        # A successful retry is meaningful only on the head that supplied the check.
        passed = [str(c.get("name") or c.get("context"))[:200] for c in pr.get("statusCheckRollup") or []
                  if isinstance(c, dict) and (c.get("name") or c.get("context"))
                  and (c.get("conclusion") or c.get("state")) == "SUCCESS"]
        if passed:
            outcome["revision_checks"] = {"head": head, "passed": passed[:32]}
        else:
            outcome.pop("revision_checks", None)
    if external:
        observed = head[:64]
        history = versions.get("external_heads")
        history = history if isinstance(history, list) else []
        if not history or history[-1] != observed:
            versions["external_heads"] = [*history[-31:], observed]
        versions["external_head_sha"] = observed
        outcome["human_takeover"] = True
        outcome["delivery_stale"] = stale_reason(pr, policy)
        # Takeovers bypass actionable PR feedback. Keep bounded, version-bound observations
        # for offline learning without generating a replan, close or merge intent.
        requests = [{"id": r.get("id"), "head": policy["head"], "state": r["state"], "body": r["body"][:800]}
                    for r in pr.get("reviews") or [] if isinstance(r, dict) and isinstance(r.get("body"), str)
                    and _dict_field(r, "commit").get("oid") == policy["head"] and _feedback_author(r)
                    and not _automated_feedback(r) and not _INLINE_SECRET.search(r["body"]) and _changes_requested(pr, r)]
        if requests:
            outcome["takeover_reviews"] = requests[-8:]
    if not outcome.get("human_takeover"):
        return False
    # A restored head stays read-only until closure. At merge time only the
    # actual final head determines whether the verified candidate landed.
    if merged and head == policy["head"]:
        return False
    _clear_ci_inconclusive(outcome)
    details = delivery_checks(pr)
    if details:
        outcome["delivery_checks"] = details
    else:
        outcome.pop("delivery_checks", None)
    outcome.update(delivery_status="human_takeover", close_pending=False)
    target = run["state"]
    task_state = None
    if merged:
        outcome["merged_by_local"] = False
        _record_github_merge_time(outcome, pr)
        if versions["merge_sha"] and head:
            outcome.update(merged_sha=versions["merge_sha"], merged_at=now, delivery_status="unverified_merge")
            target, task_state = "unverified_merge", "blocked"
        else:
            outcome["delivery_status"] = "merge_sha_pending"
    elif state == "CLOSED":
        outcome["delivery_status"] = "closed"
        target, task_state = "pr_closed", "pr_closed"
    encoded = encode(outcome)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        live = db.execute("SELECT state,result FROM runs WHERE id=?", (run["id"],)).fetchone()
        if not live or live["state"] != run["state"]:
            return True
        if live["result"] != encoded or target != run["state"]:
            db.execute("UPDATE runs SET state=?,result=? WHERE id=?", (target, encoded, run["id"]))
            observe_terminal(store, run["project"], run["id"], "rejected" if target == "pr_closed" else "takeover", db=db)
        db.execute("DELETE FROM settings WHERE key=?", ("merge-intent:" + run["id"],))
        if task_state or run["state"] == "superseded":
            # A prior automatic retry may already have queued the old task.
            # A newer attempt owns its state and is never rewritten here.
            db.execute("UPDATE tasks SET state=?,updated=? WHERE id=? AND state IN ('pr_open','queued') "
                       "AND NOT EXISTS (SELECT 1 FROM runs WHERE task=? AND (started>? OR (started=? AND id>?)))",
                       (task_state or "blocked", now, run["task"], run["task"],
                        run["started"], run["started"], run["id"]))
    store.remote_wait(run["id"], None, now)
    return True


def _record_github_merge_time(outcome, pr):
    value = pr.get("mergedAt")
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value):
        return
    try:
        outcome["github_merged_at"] = datetime.fromisoformat(value[:-1] + "+00:00").timestamp()
    except ValueError:
        pass


def pr_view(repo, url):
    try:
        return json.loads(checked(["gh", "pr", "view", url, "--repo", repo, "--json", PR_FIELDS]))
    except (ProcessError, OSError, ValueError):
        raise RuntimeError("GitHub PR snapshot unavailable") from None


def _pr_feedback_prefix(project, task):
    identity = encode([project, task]).encode("utf-8")
    return "pr-feedback:" + hashlib.sha256(identity).hexdigest() + ":"


BOT_LOGINS = {"github-actions", "dependabot", "renovate", "copilot-pull-request-reviewer",
              "copilot", "codex", "chatgpt-codex-connector"}


INLINE_REVIEW_LIMIT = 4
INLINE_PAGE_LIMIT = 3
INLINE_PAGE_SIZE = 20
INLINE_COMMENT_LIMIT = 12
INLINE_READ_SECONDS = 12
_INLINE_REVIEW_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on PullRequestReview {
      id url state author { __typename login } commit { oid }
      pullRequest { url state headRefOid reviewDecision }
    }
  }
}
"""
_INLINE_SECRET = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]+)\b"
    r"|(\b(?:bearer\s+|[\w-]{0,64}(?:api[_-]?key|token|password|secret)['\"]?\s*[=:]\s*['\"]?))[^\s,;]+"
    r"|https?://[^\s/]+@", re.I
)
_INLINE_RETRY = {"unavailable", "identity_mismatch"}
_INLINE_DEFERRED = _INLINE_RETRY | {"review_limit"}
_INLINE_NON_ACTIONABLE = _INLINE_DEFERRED | {"ineligible", "commit_mismatch"}
_INLINE_COMPLETE = {"complete", "filtered_or_limited", "ineligible", "commit_mismatch", "commit_unavailable"}


def _feedback_author(row):
    login = _dict_field(row, "author").get("login")
    return login.lower() if isinstance(login, str) else ""


def _automated_feedback(row):
    author = _dict_field(row, "author")
    login = _feedback_author(row)
    return (login.endswith("[bot]") or login in BOT_LOGINS or author.get("is_bot") is True or
            author.get("isBot") is True or author.get("__typename") not in (None, "User") or
            author.get("type") not in (None, "User") or "<!-- gh-aw-agentic-workflow:" in row["body"])


def _changes_requested(pr, row):
    if row.get("state") != "CHANGES_REQUESTED" or pr.get("reviewDecision") == "APPROVED":
        return False
    login, submitted = _feedback_author(row), row.get("submittedAt")
    return not (login and isinstance(submitted, str) and any(
        isinstance(other, dict) and other.get("state") == "APPROVED" and
        _feedback_author(other) == login and isinstance(other.get("submittedAt"), str) and
        other["submittedAt"] > submitted for other in pr.get("reviews") or []))


def _inline_comment(row, head, login, review_id, pr_api_url):
    body, path, comment_id = row.get("body"), row.get("path"), row.get("id")
    author = _dict_field(row, "user")
    if (author.get("type") != "User" or _feedback_author({"author": author}) != login or
            row.get("pull_request_url") != pr_api_url or row.get("pull_request_review_id") != review_id or
            row.get("original_commit_id") != head or not isinstance(body, str) or
            not isinstance(path, str) or not path or len(path) > 1024 or
            any(part in ("", ".", "..") for part in path.split("/")) or
            re.search(r"[\\\x00-\x1f\x7f]", path) or _INLINE_SECRET.search(path) or
            type(comment_id) is not int or not 0 < comment_id < 2**63 or
            _automated_feedback({"author": author, "body": body})):
        return None
    text = _INLINE_SECRET.sub(lambda match: (match[1] or "") + "[redacted]", body)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text).strip()
    if not text:
        return None
    item = {"id": comment_id, "path": path, "body": text[:2000]}
    for field in ("line", "original_line"):
        value = row.get(field)
        if type(value) is int and 0 < value <= 2**31 - 1:
            item[field] = value
    if len(text) > 2000:
        item["truncated"] = True
    return item


def _read_inline_review(review, url, head, deadline, cancel):
    """Resolve the review node to its REST ID and page the review-specific endpoint."""
    from .discovery import _github_response

    def read(args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("Inline review read budget exhausted")
        return checked(["gh", "api", "--hostname", "github.com", *args], timeout=min(4, remaining), cancel=cancel)

    login = _feedback_author(review)
    try:
        response = json.loads(read(["graphql", "-f", "query=" + _INLINE_REVIEW_QUERY, "-f", "id=" + review["id"]]))
        node = _dict_field(_dict_field(response, "data"), "node")
        if not isinstance(response, dict) or response.get("errors") or node.get("id") != review["id"]:
            return {"status": "unavailable"}
        review_url = node.get("url")
        match = re.fullmatch(re.escape(url) + r"#pullrequestreview-([1-9][0-9]{0,18})", review_url or "")
        if not match:
            return {"status": "identity_mismatch"}
        review_id = int(match[1])
        if review_id >= 2**63:
            return {"status": "identity_mismatch"}
        linked_pr = _dict_field(node, "pullRequest")
        if (linked_pr.get("url") != url or linked_pr.get("state") != "OPEN" or
                linked_pr.get("headRefOid") != head):
            return {"status": "identity_mismatch"}
        if (node.get("state") != "CHANGES_REQUESTED" or linked_pr.get("reviewDecision") == "APPROVED" or
                _dict_field(node, "author").get("__typename") != "User" or _feedback_author(node) != login):
            return {"status": "ineligible"}
        oid = _dict_field(node, "commit").get("oid")
        if oid != head:
            known_head = _dict_field(review, "commit").get("oid") == head
            if not isinstance(oid, str) or not re.fullmatch(r"[a-f0-9]{40}", oid):
                return {"status": "unavailable" if known_head else "commit_unavailable"}
            return {"status": "identity_mismatch" if known_head else "commit_mismatch"}
        owner, repository, _, number = url.split("/", 3)[3].split("/")
        pr_path = f"repos/{owner}/{repository}/pulls/{number}"
        endpoint = f"{pr_path}/reviews/{review_id}/comments"
        comments = {}
        omitted = False
        for page in range(1, INLINE_PAGE_LIMIT + 1):
            raw, headers, status = _github_response(read(["--include", "--method", "GET", endpoint,
                                                         "-f", "per_page=" + str(INLINE_PAGE_SIZE),
                                                         "-f", "page=" + str(page)]))
            rows = json.loads(raw)
            if status != 200 or not isinstance(rows, list) or len(rows) > INLINE_PAGE_SIZE:
                return {"status": "unavailable"}
            for row in rows:
                if not isinstance(row, dict):
                    return {"status": "unavailable"}
                item = _inline_comment(row, head, login, review_id, "https://api.github.com/" + pr_path)
                if item is None:
                    omitted = True
                elif item["id"] in comments or len(comments) < INLINE_COMMENT_LIMIT:
                    comments[item["id"]] = item
                else:
                    omitted = True
            has_next = re.search(r';\s*rel="next"', headers.get("link", ""), re.I)
            if not has_next:
                return {"status": "filtered_or_limited" if omitted else "complete",
                        "comments": list(comments.values())}
        return {"status": "filtered_or_limited", "comments": list(comments.values())}
    except (ProcessError, OSError, ValueError, TypeError):
        # CLI stderr, GraphQL errors and response fragments can contain credentials.
        return {"status": "unavailable"}


def _review_feedback_key(run, review_id):
    prefix = _pr_feedback_prefix(run["project"], run["task"])
    return prefix + hashlib.sha256(encode(["review", review_id]).encode("utf-8")).hexdigest()


def _inline_feedback_key(run, url, review_id):
    identity = encode(["inline", run["id"], url, review_id]).encode("utf-8")
    return _pr_feedback_prefix(run["project"], run["task"]) + hashlib.sha256(identity).hexdigest()


def _review_on_other_commit(row, head):
    oid = _dict_field(row, "commit").get("oid")
    return (isinstance(head, str) and isinstance(oid, str) and
            bool(re.fullmatch(r"[a-f0-9]{40}", oid)) and oid != head)


def _inline_review_evidence(store, run, pr, url, repo, head, cancel, now):
    if pr.get("state") != "OPEN" or pr.get("reviewDecision") == "APPROVED":
        return {}
    matched = (pr.get("url") == url and pr.get("headRefOid") == head and
               re.fullmatch(r"[a-f0-9]{40}", head) and
               re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) and
               re.fullmatch(r"https://github\.com/" + re.escape(repo) + r"/pull/[1-9][0-9]{0,18}", url, re.I))
    results, pending = {}, {}
    for row in reversed(pr.get("reviews") or []):
        if (not isinstance(row, dict) or not isinstance(row.get("body"), str) or
                _review_on_other_commit(row, head) or not _feedback_author(row) or
                _automated_feedback(row) or not _changes_requested(pr, row)):
            continue
        review_id = row.get("id")
        if (not isinstance(review_id, str) or not re.fullmatch(r"[A-Za-z0-9_+=/-]{1,128}", review_id) or
                review_id in results or review_id in pending):
            continue
        if store.setting("handled:" + _review_feedback_key(run, review_id)) is not None:
            continue
        known_head = _dict_field(row, "commit").get("oid") == head
        if not matched:
            status = "identity_mismatch" if known_head and pr.get("headRefOid") == head else "tracking_identity_unavailable"
            results[review_id] = {"status": status}
            continue
        key = _inline_feedback_key(run, url, review_id)
        saved = _dict_field(store.setting(key), "inline_review")
        status = saved.get("status")
        if (saved.get("head") == head and status in _INLINE_COMPLETE and
                not (known_head and status in {"commit_mismatch", "commit_unavailable"})):
            results[review_id] = saved
            continue
        # Retry the least recently attempted reviews first. Successful reads remain
        # available to the next round and no longer use the network budget.
        last_attempt = store.setting("inline-review-attempt:" + key)
        attempted_at = None
        if isinstance(last_attempt, dict) and last_attempt.get("head") == head:
            attempted_at = last_attempt.get("at")
        pending[review_id] = (row, attempted_at if type(attempted_at) in (int, float) else float("-inf"))
    deadline = time.monotonic() + INLINE_READ_SECONDS
    for index, (review_id, (row, _)) in enumerate(sorted(pending.items(), key=lambda item: item[1][1])):
        if index >= INLINE_REVIEW_LIMIT or time.monotonic() >= deadline:
            results[review_id] = {"status": "review_limit"}
            continue
        result = _read_inline_review(row, url, head, deadline, cancel)
        if result["status"] in _INLINE_RETRY:
            store.put_setting("inline-review-attempt:" + _inline_feedback_key(run, url, review_id),
                              {"head": head, "at": now})
        results[review_id] = {**result, "head": head} if result["status"] in _INLINE_COMPLETE else result
    return results


def record_pr_feedback(store, run, url, pr, actionable_ci=True, inline_reviews=None, review_head=None):
    """Append distinct observations without changing task state or run evidence."""
    observations = []
    inline_reviews = inline_reviews or {}
    for field, kind in (("comments", "comment"), ("reviews", "review")):
        for row in pr.get(field) or []:
            if not isinstance(row, dict) or not isinstance(row.get("body"), str) or _automated_feedback(row):
                continue
            author = row.get("author") or {}
            fallback = row.get("url") or encode([author, row.get("createdAt"), row.get("submittedAt"), row.get("commit")])
            item = {"kind": kind, "id": row.get("id") or fallback, "body": row["body"],
                    "state": row.get("state"), "url": row.get("url"),
                    "author": row.get("author"), "updated_at": row.get("updatedAt")}
            if kind == "review" and _dict_field(row, "commit").get("oid"):
                item["head"] = row["commit"]["oid"]
            actionable_review = (kind == "review" and _changes_requested(pr, row) and
                                 not _review_on_other_commit(row, review_head or pr.get("headRefOid")))
            if actionable_review and isinstance(item["id"], str) and item["id"] in inline_reviews:
                item["inline_review"] = inline_reviews[item["id"]]
                actionable_review = item["inline_review"]["status"] not in _INLINE_NON_ACTIONABLE
            observations.append((item, actionable_review))
    for row in pr.get("statusCheckRollup") or []:
        if not isinstance(row, dict) or (row.get("conclusion") or row.get("state")) not in CHECK_TERMINAL_STATES:
            continue
        if not (row.get("name") or row.get("context")):
            continue
        observations.append(({"kind": "ci", "name": row.get("name") or row.get("context"),
                              "state": row.get("conclusion") or row.get("state"),
                              "url": row.get("detailsUrl") or row.get("targetUrl"),
                              "head": pr.get("headRefOid")}, False))
    prefix = _pr_feedback_prefix(run["project"], run["task"])
    actionable = []
    # Keep enriched reviews inside the existing planning context window when other feedback is plentiful.
    observations.sort(key=lambda observation: "inline_review" in observation[0])
    for item, actionable_review in observations:
        # CI 身份按运行区分：同一个 PR 反复观测不会重排，新一轮尝试仍能重排一次。
        # 非 CI 身份用 GitHub 稳定键（review/comment id，退化到 url 或提交时间戳），
        # 不纳入 body/updated_at：评审者编辑同一条评审不产生新信号，
        # 只有新评审（新 id）或新失败检查才重排。
        if item["kind"] == "ci":
            identity_data = ["ci", run["id"], item["name"], item["state"]]
        else:
            identity_data = [item["kind"], item["id"]]
        identity = (_review_feedback_key(run, item["id"]) if item["kind"] == "review" else
                    prefix + hashlib.sha256(encode(identity_data).encode("utf-8")).hexdigest())
        item.update(run=run["id"], pr=url)
        payload = encode(item)
        if "inline_review" in item:
            # A retry updates the evidence for this review rather than leaving an obsolete gap in the prompt.
            key = _inline_feedback_key(run, url, item["id"])
            store.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key, payload))
        else:
            key = prefix + hashlib.sha256(payload.encode("utf-8")).hexdigest()
            store.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)", (key, payload))
        # 只有客观信号才重排：可归因的失败检查，或仍未被后续批准覆盖的修改请求。
        # 未决结论（取消/作废/启动失败）只作为后续规划的上下文，绝不触发重排与关 PR。
        # 普通评论（包括「LGTM」这类赞许）同样只作为上下文。
        if (item["kind"] == "ci" and actionable_ci and item["state"] in CHECK_FAILURE_STATES) or actionable_review:
            actionable.append(identity)
    return actionable


def pr_feedback_context(store, project, task):
    prefix = _pr_feedback_prefix(project, task)
    rows = store.query("SELECT value FROM settings WHERE key>=? AND key<? ORDER BY rowid DESC LIMIT 20", (prefix, prefix + "~"))
    result = []
    inline_text_remaining = 16000
    for row in rows:
        try:
            item = json.loads(row["value"])
        except (TypeError, ValueError):
            continue
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("body"), str) and len(item["body"]) > 4000:
            item["body"] = item["body"][:4000]
            item["truncated"] = True
        inline = _dict_field(item, "inline_review")
        if isinstance(inline.get("comments"), list):
            comments = []
            for comment in inline["comments"]:
                if (not isinstance(comment, dict) or not isinstance(comment.get("path"), str) or
                        not isinstance(comment.get("body"), str)):
                    inline["context_limited"] = True
                    continue
                cost = len(comment["path"]) + len(comment["body"])
                if cost > inline_text_remaining:
                    inline["context_limited"] = True
                    break
                inline_text_remaining -= cost
                comments.append(comment)
            inline["comments"] = comments
        result.append(item)
    return list(reversed(result))


_PROTECTION_CACHE = {}
_PROTECTION_CACHE_SECONDS = 300
_HTTP_STATUS = re.compile(r"\(HTTP (\d{3})\)")


def _protection_definitive(exc):
    """A 404 states that the branch has no classic protection; nothing else is an answer.

    Timeouts, 5xx, 403 and malformed payloads are failed reads. Caching them
    keeps the readiness page on a stale warning long after GitHub recovered.
    """
    status = _HTTP_STATUS.search(str(exc))
    return bool(status and status[1] == "404")


def merge_protection(config):
    """A bounded advisory read; GitHub still enforces the actual merge policy."""
    repo = config["github"]["repository"]
    branch = config["delivery"]["base_branch"]
    key = (repo, branch)
    cached = _PROTECTION_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < _PROTECTION_CACHE_SECONDS:
        return cached[1]
    result = {"state": "unknown", "strict_checks": None, "branch": branch,
              "merge_queue": None, "complete": False,
              "sources": {"classic": "unknown", "rulesets": "unknown"}}
    from urllib.parse import quote
    # 只有每个来源都给出确定答案（读到规则，或 404「未保护」）才缓存；
    # 传输层失败下一次必须重试，不能把一次抖动固定成 5 分钟的错误读数。
    cacheable = True
    try:
        if not branch:
            branch = json.loads(checked(["gh", "api", "repos/" + repo], timeout=10))["default_branch"]
        result["branch"] = branch
        strict_values = []
        try:
            policy = json.loads(checked(["gh", "api", "repos/" + repo + "/branches/" + quote(branch, safe="") +
                                         "/protection"], timeout=10))
            strict_values.append(bool((policy.get("required_status_checks") or {}).get("strict")))
            result["sources"]["classic"] = "observed"
        except Cancelled:
            raise
        except (ProcessError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            cacheable = cacheable and _protection_definitive(exc)
        try:
            # The effective branch rules endpoint includes inherited active rulesets.
            rules = json.loads(checked(["gh", "api", "repos/" + repo + "/rules/branches/" +
                                        quote(branch, safe=""), "--paginate", "--slurp"], timeout=10))
            if not isinstance(rules, list):
                raise ValueError("Invalid branch rules")
            rules = [rule for page in rules for rule in (page if isinstance(page, list) else [page])]
            if not all(isinstance(rule, dict) for rule in rules):
                raise ValueError("Invalid branch rule")
            result["sources"]["rulesets"] = "observed"
            result["merge_queue"] = any(rule.get("type") == "merge_queue" for rule in rules)
            strict_values.extend(bool((rule.get("parameters") or {}).get("strict_required_status_checks_policy"))
                                 for rule in rules if rule.get("type") == "required_status_checks")
        except Cancelled:
            raise
        except (ProcessError, OSError, ValueError, KeyError, TypeError, AttributeError):
            # A rules endpoint 404 does not establish that no rules apply.
            cacheable = False
        result["complete"] = all(value == "observed" for value in result["sources"].values())
        if any(strict_values):
            result.update(state="strict", strict_checks=True)
        elif result["complete"]:
            result.update(state="review_rules", strict_checks=False)
    except Cancelled:
        raise
    except (ProcessError, OSError, ValueError, KeyError, TypeError):
        cacheable = False
    if cacheable:
        if len(_PROTECTION_CACHE) >= 64:
            _PROTECTION_CACHE.clear()
        _PROTECTION_CACHE[key] = (time.monotonic(), result)
    return result


# 只有真正裁决了候选代码的检查结论才构成交付证据。`CANCELLED`/`STALE`/
# `STARTUP_FAILURE` 描述的是这次检查有没有跑起来（runner 回收、被新提交作废、
# 启动即失败），与候选对错无关：既不能据此关闭 PR 重排任务，也不能让 PR 永远
# 停在 ci_failed。两个使用点共用这份定义，避免再各自维护一份结论列表。
CHECK_FAILURE_STATES = frozenset({"FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED"})
CHECK_INCONCLUSIVE_STATES = frozenset({"CANCELLED", "STALE", "STARTUP_FAILURE"})
CHECK_TERMINAL_STATES = CHECK_FAILURE_STATES | CHECK_INCONCLUSIVE_STATES
# 只有未决结论连续这么多轮时记一次事件交人工重跑；不关闭 PR、不重排任务。
CI_INCONCLUSIVE_TICKS = 10
CHECK_DETAIL_LIMIT = 20


def delivery_checks(pr):
    """Bounded, failure-first check details that explain the persisted status.

    Green checks say nothing once `delivery_status` already reports waiting or
    failure, so they are omitted and a fully green PR leaves no detail. Both
    check-run (`name`/`conclusion`/`detailsUrl`) and status-context
    (`context`/`state`/`targetUrl`) shapes are normalized; the cap keeps a large
    matrix from growing run results without bound. Inconclusive conclusions
    (cancelled/stale/startup_failure) are not attributable failures but stay in
    the detail so the panel can name the check that never ran.
    """
    failed, pending = [], []
    for row in pr.get("statusCheckRollup") or []:
        if not isinstance(row, dict):
            continue
        name = row.get("name") or row.get("context")
        state = row.get("conclusion") or row.get("state") or row.get("status")
        if not name or state in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            continue
        item = {"name": str(name)[:200], "state": str(state or "UNKNOWN")[:40],
                "url": row.get("detailsUrl") or row.get("targetUrl")}
        (failed if state in CHECK_FAILURE_STATES else pending).append(item)
    return (failed + pending)[:CHECK_DETAIL_LIMIT]


def _clear_ci_inconclusive(outcome):
    outcome.pop("delivery_ci_inconclusive", None)
    # Historical counters were not tied to a head and cannot be resumed safely.
    outcome.pop("ci_inconclusive_ticks", None)
    outcome.pop("ci_inconclusive_reported", None)


def _observe_ci_inconclusive(outcome, pr, head, now, details):
    rows = [row for row in pr.get("statusCheckRollup") or [] if isinstance(row, dict)]
    blockers = {row.get("conclusion") or row.get("state") or row.get("status") for row in rows}
    blockers -= {"SUCCESS", "NEUTRAL", "SKIPPED"}
    if not blockers or not blockers <= CHECK_INCONCLUSIVE_STATES:
        _clear_ci_inconclusive(outcome)
        return False
    previous = _dict_field(outcome, "delivery_ci_inconclusive")
    if previous.get("head") != head:
        previous = {}
    _clear_ci_inconclusive(outcome)
    count = previous.get("observations")
    if type(count) is not int or not 0 < count <= CI_INCONCLUSIVE_TICKS:
        count = 0
    started = previous.get("started_at") if count else None
    if type(started) not in (int, float) or not 0 <= started < float("inf"):
        started, count = now, 0
    observations = min(count + 1, CI_INCONCLUSIVE_TICKS)
    outcome["delivery_ci_inconclusive"] = {
        "head": head, "started_at": started, "reasons": sorted(blockers), "checks": details,
        "observations": observations, "needs_attention": observations == CI_INCONCLUSIVE_TICKS,
    }
    return count < observations == CI_INCONCLUSIVE_TICKS


def merge_gate(pr, head, base):
    if pr["headRefOid"] != head:
        return "human_takeover" if pr["headRefOid"] else "waiting"
    if pr["baseRefOid"] != base:
        # 目标分支前进不等于候选失败：保留同一 PR，先更新分支再重跑检查。
        return "behind"
    checks = pr.get("statusCheckRollup") or []
    if not checks:
        return "waiting_ci"
    statuses = {check.get("conclusion") or check.get("state") or check.get("status") for check in checks}
    if statuses & CHECK_FAILURE_STATES:
        return "ci_failed"
    if statuses & CHECK_INCONCLUSIVE_STATES:
        # 未决结论不是候选证据：不合并也不判失败，留在 waiting_ci 等人工重跑。
        return "waiting_ci"
    if statuses - {"SUCCESS", "NEUTRAL", "SKIPPED"}:
        return "waiting_ci"
    if not any((c.get("conclusion") or c.get("state")) == "SUCCESS" for c in checks):
        # 全部检查终结于 SKIPPED/NEUTRAL（路径过滤、可选矩阵）且远端已裁决
        # mergeable=MERGEABLE + mergeStateStatus=CLEAN 时，以分支保护为准继续
        # 评审与合并判定；否则远端尚未给出可合结论，继续等待。保持「无 SUCCESS
        # 且远端未放行」停在 waiting_ci，避免无限等待后被判 stale 关闭重排。
        if pr.get("mergeable") != "MERGEABLE" or pr.get("mergeStateStatus") != "CLEAN":
            return "waiting_ci"
    if pr.get("reviewDecision") not in ["", "APPROVED", None]:
        return "waiting_review"
    if pr.get("isDraft") or pr.get("mergeable") != "MERGEABLE" or pr.get("mergeStateStatus") != "CLEAN":
        return "waiting"
    return "ready"


STALE_REF_LIMIT = 12
STALE_BRANCH_LIMIT = 120


def _short_identity(value, limit=STALE_REF_LIMIT):
    """Bounded identity fragment: full SHAs and long refs never enter run results."""
    if not isinstance(value, str) or not value:
        return None
    return value[:limit]


def stale_reason(pr, policy, configured_branch=None):
    """Explain which sealed identity invalidated the candidate.

    `merge_gate` already ranks a moved head above a moved base. A retargeted
    base branch replaces `baseRefOid` with another branch's tip, so it is
    classified before the base comparison: otherwise every retarget would look
    like an ordinary base advance and the operator would re-verify the wrong
    thing. Head/base/retarget need different remedies, so the audit record keeps
    them apart instead of collapsing everything into `stale`.
    """
    expected_branch = policy.get("branch")
    observed_branch = pr.get("baseRefName")
    retargeted = observed_branch not in (None, expected_branch)
    if not retargeted and configured_branch and configured_branch != expected_branch:
        retargeted = True
    if pr.get("headRefOid") != policy.get("head"):
        cause = "head"
    elif retargeted:
        cause = "retarget"
    else:
        cause = "base"
    reason = {
        "cause": cause,
        "expected_head": _short_identity(policy.get("head")),
        "observed_head": _short_identity(pr.get("headRefOid")),
        "expected_base": _short_identity(policy.get("base")),
        "observed_base": _short_identity(pr.get("baseRefOid")),
        "expected_branch": _short_identity(expected_branch, STALE_BRANCH_LIMIT),
        "observed_branch": _short_identity(observed_branch, STALE_BRANCH_LIMIT),
    }
    if configured_branch and configured_branch != expected_branch:
        # 配置层换目标时 PR 的 baseRefName 仍是旧分支，单独留下实际配置值。
        reason["configured_branch"] = _short_identity(configured_branch, STALE_BRANCH_LIMIT)
    return reason


def _record_superseded(store, run, outcome):
    """Audit one supersession: why it fired and whether the remote close landed."""
    reason = outcome.get("delivery_stale")
    cause = reason.get("cause") if isinstance(reason, dict) else None
    close = "abandoned" if outcome.get("close_abandoned") else outcome.get("close_status")
    if not close:
        close = "pending" if outcome.get("close_pending") else "unknown"
    store.event("delivery_superseded",
                "PR superseded: cause=%s pr=%s close=%s" % (cause or "unknown", outcome.get("pr"), close),
                run["project"], run["id"])


def baseline_change(source, previous, current):
    """Diagnose a changed baseline using objects already fetched; never alter refs."""
    result = {"previous": previous, "current": current, "relation": "unknown",
              "evidence_invalidated": previous != current,
              "recovery": "Preserve the candidate and local history; refresh the baseline and re-evaluate before publishing. Never force-push the upstream branch."}
    if previous == current:
        result["relation"] = "identical"
        return result
    try:
        ancestor = git(source, "merge-base", previous, current)
        result["relation"] = "advanced" if ancestor == previous else "rewritten" if ancestor == current else "diverged"
    except (RuntimeError, OSError):
        pass
    return result


REBASE_ATTEMPT_LIMIT = 12  # 本地准备失败的上限；不限制结果不确定的远端推送重试。


def _update_pr_identity(pr, repo, base_branch, head_branch, head):
    return (pr.get("state") == "OPEN" and pr.get("baseRefName") == base_branch and
            pr.get("headRefName") == head_branch and pr.get("headRefOid") == head and
            str(_dict_field(pr, "headRepository").get("nameWithOwner", "")).lower() == repo.lower() and
            str(_dict_field(pr, "headRepositoryOwner").get("login", "")).lower() == repo.split("/")[0].lower())


def _reconcile_branch_update(store, run, policy, repo, pr):
    key = "delivery-update:" + run["id"]
    intent = store.setting(key)
    if not isinstance(intent, dict):
        return policy, False
    branch = intent.get("head_branch")
    old = intent.get("old_policy")
    new = intent.get("new_policy")
    if (old != policy or not isinstance(new, dict) or not isinstance(branch, str) or
            new.get("repository") != repo or new.get("branch") != policy["branch"] or
            pr.get("state") not in ("OPEN", "MERGED", "CLOSED") or
            not _update_pr_identity({**pr, "state": "OPEN"}, repo, policy["branch"], branch, new.get("head"))):
        # An old or unexpected observation is ambiguous: preserve the journal and PR.
        return policy, True
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        live = db.execute("SELECT state FROM runs WHERE id=?", (run["id"],)).fetchone()
        rows = {row["key"]: _json_object(row["value"]) for row in db.execute(
            "SELECT key,value FROM settings WHERE key IN (?,?,?,?)",
            (key, "delivery:" + run["id"], "run-baseline:" + run["id"], "delivery-push:" + run["id"]))}
        push = rows.get("delivery-push:" + run["id"])
        if (not live or live["state"] != "pr_open" or rows.get(key) != intent or
                rows.get("delivery:" + run["id"]) != old or
                not isinstance(push, dict) or push.get("repository") != repo or
                push.get("branch") != branch or push.get("head") != policy["head"] or
                rows.get("run-baseline:" + run["id"]) !=
                {"repository": repo, "branch": policy["branch"], "sha": policy["base"]}):
            return policy, True
        db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", ("delivery:" + run["id"], encode(new)))
        db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", ("run-baseline:" + run["id"], encode(
            {"repository": repo, "branch": new["branch"], "sha": new["base"]})))
        db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", ("delivery-push:" + run["id"], encode(
            {**push, "head": new["head"], "base": new["base"]})))
        db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
                   (run["project"], run["id"], "delivery_update_reconciled", "Branch update reconciled",
                    encode({"old_policy": old, "new_policy": new, "head_branch": branch,
                            "pr_state": pr["state"], "push_attempts": intent.get("push_attempts", 0)}), time.time()))
        db.execute("DELETE FROM settings WHERE key=?", (key,))
    return new, False


def update_behind(runtime, project, run, outcome, policy, repo, now, pr, cancelled):
    """把前进的目标分支并入候选分支并重封，保留同一个 PR 而不是关闭重排。

    返回新的 gate：重封为 waiting_ci；暂不宜写远端为 waiting；工作区缺失、基线
    被改写、冲突或退避用尽为 stale，交回关闭重排路径。
    """
    store = runtime.store
    if store.one('SELECT 1 FROM settings WHERE key=?', ('delivery-generation:' + run['id'],)):
        # A new tree needs a new run's full evaluation and approval. The caller
        # admits this path only with auto-merge authority; reuse its bounded
        # stale/close/requeue flow rather than parking the published replay.
        if cancelled() or runtime.project(project['id'])['paused']:
            return 'waiting'
        live = runtime.config(project['id'])
        live_run = store.one('SELECT * FROM runs WHERE id=?', (run['id'],))
        if (not live_run or live_run['state'] != 'pr_open' or
                not _dict_field(_json_object(live_run['config']), 'delivery').get('auto_merge') or
                not live['delivery']['auto_merge'] or live['delivery']['mode'] != 'pr' or
                live['github']['repository'] != repo):
            return 'waiting'
        intent = store.setting('delivery-push:' + run['id'])
        if (not isinstance(intent, dict) or
                not _update_pr_identity(pr, repo, policy['branch'], intent.get('branch'), policy['head'])):
            outcome['delivery_update_blocked'] = 'Published generation PR identity differs'
            return 'waiting'
        # 密封首次已验证的目标；后续 tick 和关闭前不得重新绑定身份。
        outcome['generation_replan_target'] = {
            'policy': policy, 'intent': intent,
            'baseline': store.setting('run-baseline:' + run['id']),
            'generation': fingerprint(store.setting('delivery-generation:' + run['id'])),
            'candidate': fingerprint(store.setting('delivery-candidate:' + run['id'])),
            'base_branch': live['delivery']['base_branch'], 'pr': outcome.get('pr')}
        outcome['generation_replan'] = True
        outcome['delivery_stale'] = stale_reason(pr, policy, live['delivery']['base_branch'])
        store.event('delivery_generation_stale',
                    'Published generation baseline advanced; full reevaluation and approval required',
                    project['id'], run['id'])
        return 'stale'
    workspace = Path(store.root) / "runs" / run["id"] / "candidate"
    if not workspace.is_dir():
        if store.setting("delivery-update:" + run["id"]):
            return "waiting"  # A prior push may have succeeded; preserve the PR for reconciliation.
        store.event("delivery_rebase_unavailable", "Candidate workspace is missing", project["id"], run["id"])
        return "stale"
    push = store.setting("delivery-push:" + run["id"])
    head_branch = push.get("branch") if isinstance(push, dict) else None
    if (not isinstance(head_branch, str) or not head_branch or head_branch == policy["branch"] or
            push.get("repository") != repo or
            not _update_pr_identity(pr, repo, policy["branch"], head_branch, policy["head"])):
        return "waiting"
    intent_key = "delivery-update:" + run["id"]
    intent = store.setting(intent_key)
    if intent:
        if (not isinstance(intent, dict) or intent.get("old_policy") != policy or
                intent.get("head_branch") != head_branch):
            return "waiting"
        attempts = intent.get("push_attempts", 0)
        last = intent.get("push_retry_at")
        if not isinstance(attempts, int) or attempts < 0:
            return "waiting"
        if attempts and isinstance(last, (int, float)) and now - last < _write_retry_delay(attempts):
            return "waiting"
        if isinstance(intent.get("new_policy"), dict):
            if git(workspace, "rev-parse", "HEAD") != intent["new_policy"].get("head"):
                return "waiting"
            current = intent["new_policy"].get("base")
        else:
            current = intent.get("target_base")
            if not isinstance(current, str) or not current:
                return "waiting"
    else:
        attempts, last = outcome.get("rebase_attempts"), outcome.get("rebase_retry_at")
        if isinstance(attempts, int) and (attempts >= REBASE_ATTEMPT_LIMIT or (
                isinstance(last, (int, float)) and now - last < _write_retry_delay(attempts))):
            return "stale" if attempts >= REBASE_ATTEMPT_LIMIT else "waiting"
        if git(workspace, "rev-parse", "HEAD") != policy["head"] or git(workspace, "status", "--porcelain"):
            return "waiting"
        config = merge(runtime.config(project["id"]), {"delivery": {"base_branch": policy["branch"]}})
        source, current, branch = baseline(runtime, project, config)
        change = baseline_change(source, policy["base"], current)
        if branch != policy["branch"] or change["relation"] == "identical":
            return "waiting"
        if change["relation"] != "advanced":
            store.event("baseline_changed", "Remote baseline rewrite invalidates the candidate",
                        project["id"], run["id"], change)
            return "stale"
        attempts = (attempts if isinstance(attempts, int) else 0) + 1
        outcome.update(rebase_attempts=attempts, rebase_retry_at=now)
        store.execute("UPDATE runs SET result=? WHERE id=? AND state='pr_open'", (encode(outcome), run["id"]))
        try:
            github_git(workspace, "fetch", "--quiet", "--no-tags", "https://github.com/" + repo + ".git",
                       "+refs/heads/" + policy["branch"] + ":refs/remotes/origin/" + policy["branch"], timeout=180)
            if git(workspace, "rev-parse", "refs/remotes/origin/" + policy["branch"]) != current:
                return "waiting"
        except Exception as exc:
            store.event("delivery_rebase_conflict", str(exc), project["id"], run["id"], change)
            return "waiting"
        intent = {"head_branch": head_branch, "old_policy": policy, "target_base": current}
        # Record the operation before changing the candidate checkout.
        store.put_setting(intent_key, intent)

    if not isinstance(intent.get("new_policy"), dict):
        head = git(workspace, "rev-parse", "HEAD")
        merge_head = workspace / ".git" / "MERGE_HEAD"
        # A partially completed merge may contain user edits. Leave it intact.
        if git(workspace, "status", "--porcelain") or merge_head.exists():
            return "waiting"
        if head == policy["head"]:
            try:
                github_git(workspace, "-c", "user.name=Adaptive RSI", "-c", "user.email=adaptive-rsi@localhost",
                           "merge", "--no-edit", current, timeout=180)
            except Exception as exc:
                conflicted = merge_head.exists()
                try:
                    git(workspace, "merge", "--abort")
                except Exception:
                    pass
                if conflicted:
                    store.execute("DELETE FROM settings WHERE key=?", (intent_key,))
                store.event("delivery_rebase_conflict", str(exc), project["id"], run["id"])
                return "stale" if conflicted else "waiting"
            head = git(workspace, "rev-parse", "HEAD")
        else:
            # Verify both the parents and independently reconstructed tree; never
            # adopt an unrelated local commit merely because a journal exists.
            try:
                if head == current:
                    if git(workspace, "merge-base", policy["head"], current) != policy["head"]:
                        return "waiting"
                else:
                    parents = git(workspace, "show", "-s", "--format=%P", head).split()
                    tree = git(workspace, "merge-tree", "--write-tree", policy["head"], current).splitlines()[0]
                    if parents != [policy["head"], current] or git(workspace, "rev-parse", head + "^{tree}") != tree:
                        return "waiting"
            except (RuntimeError, OSError, IndexError):
                return "waiting"
        intent = {"head_branch": head_branch, "old_policy": policy,
                  "new_policy": {"head": head, "base": current, "branch": policy["branch"], "repository": repo}}
        store.put_setting(intent_key, intent)

    # Fetch/merge can take minutes. Re-read the PR and all local authority immediately
    # before the write, with configuration changes excluded until the push returns.
    with runtime.dispatch_lock:
        live_project = runtime.project(project["id"])
        live_config = runtime.config(project["id"])
        live_branch = live_config["delivery"]["base_branch"] or checked(
            ["gh", "repo", "view", repo, "--json", "defaultBranchRef", "--jq", ".defaultBranchRef.name"])
        live_run = store.one("SELECT * FROM runs WHERE id=? AND project=?", (run["id"], project["id"]))
        task = store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))
        newer = store.one("SELECT 1 FROM runs WHERE task=? AND (started>? OR (started=? AND id>?))",
                          (run["task"], run["started"], run["started"], run["id"]))
        fresh = pr_view(repo, outcome["pr"])
        if (fresh.get("headRefOid") not in (policy["head"], intent["new_policy"]["head"]) and
                _observe_takeover(store, run, outcome, policy, fresh, now, True)):
            return "human_takeover"
        if (not live_run or live_run["state"] != "pr_open" or not task or task["state"] != "pr_open" or newer or
                _json_object(live_run["result"]).get("pr") != outcome["pr"] or
                not _dict_field(_json_object(live_run["config"]), "delivery").get("auto_merge") or
                live_config["delivery"]["mode"] != "pr" or not live_config["delivery"]["auto_merge"] or
                live_config["github"]["repository"] != repo or
                live_branch != policy["branch"] or
                live_project["paused"] or cancelled() or
                origin_repository(live_project["path"]).lower() != repo.lower() or
                store.setting("delivery:" + run["id"]) != policy or
                store.setting("run-baseline:" + run["id"]) !=
                {"repository": repo, "branch": policy["branch"], "sha": policy["base"]} or
                store.setting("delivery-push:" + run["id"]) != push or
                store.setting(intent_key) != intent or
                git(workspace, "rev-parse", "HEAD") != intent["new_policy"]["head"] or
                git(workspace, "status", "--porcelain") or
                not _update_pr_identity(fresh, repo, policy["branch"], head_branch, policy["head"]) or
                not fresh.get("baseRefOid")):
            return "waiting"
        # A lease is allowed only for a verified fast-forward, never a history rewrite.
        if git(workspace, "merge-base", policy["head"], intent["new_policy"]["head"]) != policy["head"]:
            return "waiting"
        intent = {**intent, "push_attempts": intent.get("push_attempts", 0) + 1, "push_retry_at": now}
        store.put_setting(intent_key, intent)
        try:
            github_git(workspace, "push", "--force-with-lease=refs/heads/" + head_branch + ":" + policy["head"],
                       "https://github.com/" + repo + ".git",
                       intent["new_policy"]["head"] + ":refs/heads/" + head_branch, timeout=180)
        except Exception as exc:
            store.event("delivery_update_push_error", str(exc), project["id"], run["id"],
                        {"head_branch": head_branch, "old_head": policy["head"],
                         "new_head": intent["new_policy"]["head"], "attempt": intent["push_attempts"]})
            return "waiting"
    # Do not assume a successful process exit or an exception reveals remote state.
    fresh = pr_view(repo, outcome["pr"])
    updated, pending = _reconcile_branch_update(store, run, policy, repo, fresh)
    if pending:
        if (fresh.get("headRefOid") not in (policy["head"], intent["new_policy"]["head"]) and
                _observe_takeover(store, run, outcome, policy, fresh, now, True)):
            return "human_takeover"
        return "waiting"
    pr_versions(outcome, updated)
    outcome.pop("delivery_update_blocked", None)
    outcome.pop("rebase_attempts", None)
    outcome.pop("rebase_retry_at", None)
    return "waiting_ci"


def pushed_branch_journal(repo, store):
    """Local delivery-push journal: branch -> recorded head SHAs for this repo."""
    if store is None:
        return {}
    rows = []
    if hasattr(store, "query"):
        rows = [(row["key"], row["value"]) for row in
                store.query("SELECT key, value FROM settings WHERE key LIKE 'delivery-push:%'")]
    elif isinstance(store, dict):
        rows = list(store.items())
    journal = {}
    for _key, raw in rows:
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        if not isinstance(value, dict) or not value.get("branch"):
            continue
        if value.get("repository") and str(value["repository"]).lower() != repo.lower():
            continue
        journal.setdefault(value["branch"], set()).add(value.get("head"))
    return journal


PAGE_SIZE = 100
PAGE_LIMIT = 10


def _cleanup_inventory(api, repo, endpoint):
    """Bounded read of one inventory; an unread page never yields partial truth.

    A short page ends the inventory. Reaching PAGE_LIMIT full pages reports the
    inventory as truncated instead of pretending the first page is all there is.
    """
    rows = []
    for page in range(1, PAGE_LIMIT + 1):
        try:
            batch = api(repo, "%s&page=%d" % (endpoint, page))
        except (RuntimeError, OSError):
            return rows, True
        if not isinstance(batch, list):
            raise ValueError("Invalid branch cleanup response")
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            return rows, False
    return rows, True


def branch_cleanup_preview(repo, recovery_refs=None, store=None):
    """Read-only, bounded preview. Omitted pages and unknown ownership stay protected.

    Callers must supply all retained recovery branch names or commit SHAs. No
    deletion endpoint is provided; candidates must be rechecked before deletion.
    A pushed branch with no PR at all is reported as `pushed_no_pr` when the local
    delivery journal still records that push, so an interrupted publish stays
    distinguishable from a branch of unknown origin. `truncated` separates a
    clipped inventory from a repository that genuinely fits in the page limit.
    """
    from .release import api
    branches, branches_truncated = _cleanup_inventory(api, repo,
                                                      "branches?per_page=%d" % PAGE_SIZE)
    prs, prs_truncated = _cleanup_inventory(api, repo,
                                            "pulls?state=all&per_page=%d" % PAGE_SIZE)
    truncated = branches_truncated or prs_truncated
    complete = not truncated
    candidates, protected = [], []
    recovery = set(recovery_refs or ())
    pushed = pushed_branch_journal(repo, store)
    for branch in branches:
        if not isinstance(branch, dict):
            continue
        name = branch.get("name")
        commit = branch.get("commit")
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(name, str):
            continue
        matching = [pr for pr in prs if isinstance(pr, dict) and _dict_field(pr, "head").get("ref") == name]
        reason = None
        if not re.fullmatch(r"(?:feat|fix)/rsi-[A-Za-z0-9._-]+", name):
            reason = "not_managed"
        elif recovery_refs is None:
            reason = "recovery_inventory_unknown"
        elif branch.get("protected") or name in recovery or sha in recovery:
            reason = "protected_or_recovery"
        elif not complete:
            reason = "incomplete_inventory"
        elif any(str(pr.get("state", "")).lower() == "open" for pr in matching):
            reason = "open_pr"
        elif not matching or not any(str(pr.get("state", "")).lower() == "closed" and
                                     sha is not None and _dict_field(pr, "head").get("sha") == sha and
                                     str(_dict_field(_dict_field(pr, "head"), "repo").get("full_name") or "").lower() == repo.lower()
                                     for pr in matching):
            if not matching and any(head is not None and head == sha for head in pushed.get(name, ())):
                reason = "pushed_no_pr"
            else:
                reason = "unverified_ownership"
        if reason:
            protected.append({"branch": name, "reason": reason})
        else:
            candidates.append(name)
    return {"candidates": candidates, "protected": protected, "complete": complete,
            "truncated": truncated, "deletion_performed": False, "checked_at": time.time()}


def failure_attribution(merged, head, result):
    """A failing later mainline is not evidence that the delivered candidate failed."""
    checks = result.get("checks") if isinstance(result, dict) else None
    if not isinstance(checks, dict):
        checks = {}
    # A reused evaluation is bounded: its rows may be truncated, so the verdict
    # computed from every baseline row before bounding wins over the kept rows.
    baseline_passed = result.get("baseline_passed") if isinstance(result, dict) else None
    if not isinstance(baseline_passed, bool):
        baseline_checks = [check for label, rows in checks.items() if label in ("baseline", "acceptance_baseline")
                           and isinstance(rows, list) for check in rows if isinstance(check, dict)]
        baseline_passed = bool(baseline_checks) and all(check.get("passed") is True for check in baseline_checks)
    scope = "subsequent_mainline" if head != merged and baseline_passed else "unknown"
    return {"merged_sha": merged, "observed_head": head,
            "scope": scope,
            "merge_baseline_passed": baseline_passed, "candidate_regression_proven": False,
            "disclaimer": "later-mainline 失败不记候选回归" if scope == "subsequent_mainline" else ""}


def publish(runtime, project, task, run, workspace, config):
    store = runtime.store
    approval = store.one("SELECT id,evidence FROM tasks WHERE project=? AND source='system_publish' AND body=? AND state='planning'",
                         (project["id"], run["id"]))
    if _json_object(dict(run).get("result")).get("human_takeover"):
        raise RuntimeError("External changes require a new verified candidate")
    if not approval or run["state"] != "awaiting_approval":
        raise RuntimeError("Publishing requires explicit approval or persisted project policy")
    try:
        authorization = json.loads(approval["evidence"] or "[]")
    except (TypeError, ValueError):
        authorization = []
    if (not isinstance(authorization, list) or len(authorization) != 1 or
            not isinstance(authorization[0], dict)):
        raise RuntimeError("Publishing authorization is malformed")
    run_fields = RUN_FIELDS
    task_fields = TASK_FIELDS
    with store.connect() as db:
        grant_receipt = setting(db, APPROVAL_PREFIX + run["id"])
    if task["id"] != run["task"] or task["project"] != project["id"] or run["project"] != project["id"]:
        raise RuntimeError("Publishing source identity does not match the approved run")

    def authorize_write():
        from .graph_engine import ExecutionGraph
        ExecutionGraph(store, run["id"], project["id"]).ensure_writable()
        live = runtime.config(project["id"])
        job = store.one("SELECT * FROM runs WHERE task=? AND ended IS NULL", (approval["id"],))
        pending = store.one("SELECT * FROM tasks WHERE id=?", (approval["id"],))
        source = store.one("SELECT * FROM tasks WHERE id=?", (task["id"],))
        original = store.one("SELECT * FROM runs WHERE id=? AND project=?", (run["id"], project["id"]))
        if not original or original["state"] != "awaiting_approval":
            raise Cancelled("Approved candidate was superseded; publishing stopped")
        if any(original[key] != run[key] for key in run_fields):
            raise Cancelled("Approved run evidence changed; publishing stopped")
        if (not pending or pending["project"] != project["id"] or
                pending["source"] != "system_publish" or pending["body"] != run["id"] or
                pending["evidence"] != approval["evidence"]):
            raise Cancelled("Publishing authorization identity changed; publishing stopped")
        if not source or source["state"] != "awaiting_approval" or any(source[key] != task[key] for key in task_fields):
            raise Cancelled("Source task identity changed; publishing stopped")
        if (runtime.stop.is_set() or runtime.project(project["id"])["paused"] or
                not pending or pending["state"] != "planning" or (job and runtime.is_cancelled(job))):
            raise Cancelled("Publishing cancelled or project paused")
        grant = authorization[0] if authorization else None
        authorized_by = authority(grant)
        if not authorized_by or (grant.get('version_bound') and grant_receipt is None):
            raise RuntimeError("Publishing authorization is missing")
        with store.connect() as db:
            db.execute("BEGIN")
            if setting(db, APPROVAL_PREFIX + run["id"]) != grant_receipt:
                raise RuntimeError("Candidate approval changed; approve again before publishing")
            if grant_receipt is not None:
                approved = grant_receipt.get("version")
                if (not isinstance(approved, dict) or grant_receipt.get("job") != pending["id"] or
                        grant_receipt.get("action") != "publish_pr" or
                        grant_receipt.get("authorization") not in ("project_policy", "per_candidate")):
                    raise RuntimeError("Candidate version or verification changed; approve again before publishing")
                if (approved.get("repository") != live["github"]["repository"] or
                        approved.get("branch") != live["delivery"]["base_branch"]):
                    raise StaleCandidate("Delivery target changed before publishing")
                if verification_contract(_json_object(original['config'])) != verification_contract(live):
                    raise StaleCandidate('Verification settings changed; re-evaluate before approving')
                generation = setting(db, "delivery-generation:" + run["id"])
                current = approval_version(original, source, generation, setting(db, "run-baseline:" + run["id"]), live)
                if current is None or current != approved:
                    raise RuntimeError("Candidate version or verification changed; approve again before publishing")
                authorized_by = grant_receipt["authorization"]
                if generation and authorized_by != "per_candidate":
                    raise RuntimeError("Replay requires explicit approval of the new candidate before publishing")
        if authorized_by == "project_policy":
            try:
                run_config = json.loads(run["config"] or "{}")
            except (TypeError, ValueError):
                run_config = {}
            if not isinstance(run_config, dict):
                run_config = {}
            run_delivery = run_config.get("delivery")
            if not isinstance(run_delivery, dict):
                run_delivery = {}
            if run_delivery.get("mode") != "pr" or live["delivery"]["mode"] != "pr":
                raise RuntimeError("Automatic PR authorization was revoked")
        if (live["github"]["repository"] != config["github"]["repository"] or
                live["delivery"]["base_branch"] != config["delivery"]["base_branch"]):
            raise StaleCandidate("Delivery target changed before publishing")
    authorize_write()
    if task["source"] == "issue" and not runtime.issue_still_open(project, task, config):
        raise StaleCandidate("Issue closed before delivery; synchronize before retrying")
    try:
        outcome = json.loads(run["result"] or "{}")
    except (TypeError, ValueError):
        outcome = {}
    if not isinstance(outcome, dict):
        outcome = {}
    evaluation = outcome.get("evaluation")
    if not isinstance(evaluation, dict):
        evaluation = {}
    review = outcome.get("review")
    if not isinstance(review, dict):
        review = {}
    if evaluation.get("decision") != "pass" or review.get("decision") != "pass":
        raise RuntimeError("Delivery gates did not pass")
    repo = config["github"]["repository"]
    if not repo or repo.lower() != origin_repository(project["path"]).lower():
        raise RuntimeError("PR repository must match project origin")
    generation_row = store.one("SELECT value FROM settings WHERE key=?", ("delivery-generation:" + run["id"],))
    if generation_row:
        from .delivery_generation import publish_generation
        if grant_receipt is None:
            raise RuntimeError('Replay requires explicit approval of the new candidate before publishing')
        return publish_generation(runtime, project, task, run, config, approval['id'], authorize_write)
    source, current, base_branch = baseline(runtime, project, config)
    authorize_write()
    identity = store.setting("run-baseline:" + run["id"])
    expected = {"repository": repo, "branch": base_branch, "sha": run["base"]}
    if identity != expected:
        raise StaleCandidate("Remote baseline changed; retry and re-evaluate before publishing")
    prefix = "fix" if task["source"] in ["issue", "rollback", "inspection"] else "feat"
    safe_id = re.sub(r"[^a-zA-Z0-9._-]", "-", run["id"])
    branch = prefix + "/rsi-" + safe_id
    # push 是唯一没有回执的远端写：崩溃可发生在 push 成功之后、PR 创建之前，
    # 远端会留下没有 PR 的记录。推之前先落盘交付意图，重试与清理预览才能凭本地
    # 记录判断该分支属于哪次交付，而不是只靠「分支名确定性 + 重新观察远端」。
    # Read the raw row: Store.setting deliberately treats corrupt JSON as absent.
    push_row = store.one("SELECT value FROM settings WHERE key=?", ("delivery-push:" + run["id"],))
    pushed_intent = None
    if push_row:
        try:
            pushed_intent = json.loads(push_row["value"])
        except (TypeError, ValueError):
            pass
        if not isinstance(pushed_intent, dict) or not pushed_intent:
            raise RuntimeError("Delivery push journal is malformed; reconcile it before retrying")
    if pushed_intent and pushed_intent.get("branch") != branch:
        raise RuntimeError("Delivery push journal records a different branch; reconcile it before retrying")

    def evaluated_tree():
        # Only the staged, evaluated delta may become a delivery commit. A
        # passing verdict alone does not bind a mutable worktree to evidence.
        if (git(workspace, "diff", "--no-ext-diff", "--no-textconv") or
                git(workspace, "ls-files", "--others", "--exclude-standard", "-z")):
            raise RuntimeError("Candidate has unstaged or untracked changes; delivery refused")
        patch = git(workspace, "diff", run["base"], "--binary", "--no-ext-diff", "--no-textconv")
        if not patch or fingerprint(patch) != outcome.get("patch_hash"):
            raise RuntimeError("Candidate changed after evaluation; delivery refused")
        return git(workspace, "write-tree")

    tree = evaluated_tree()
    if git(workspace, "branch", "--show-current") != branch:
        # 重试可复用同一候选提交上的分支，不能覆盖已有分支指向的其他提交。
        existing_head = git(workspace, "branch", "--list", branch, "--format=%(objectname)")
        if existing_head:
            if existing_head != git(workspace, "rev-parse", "HEAD"):
                raise RuntimeError("Existing delivery branch differs from evaluated candidate")
            git(workspace, "checkout", branch)
        else:
            git(workspace, "checkout", "-b", branch)
    title = re.sub(r"[\r\n\0]+", " ", task["title"]).strip()
    if git(workspace, "diff", "--cached", "--name-only"):
        git(workspace, "-c", "user.name=Adaptive RSI", "-c", "user.email=adaptive-rsi@localhost",
            "commit", "-m", "完成任务：" + title)
    sha = git(workspace, "rev-parse", "HEAD")
    candidate_identity = {"branch": branch, "head": sha, "tree": tree,
                          "base": run["base"], "repository": repo,
                          "evidence": fingerprint({key: run[key] for key in run_fields})}
    # Keep the version-1 journal readable across upgrades. Approval fields are
    # an audit snapshot of that attempt, not immutable candidate identity:
    # a failed policy publication may be explicitly reapproved by the user.
    binding = {"version": 1, **candidate_identity, "approval": approval["id"],
               "authorization": fingerprint(authorization)}

    def matches_binding(saved, push=False):
        required = binding.keys()
        return (isinstance(saved, dict) and required <= saved.keys() and
                saved.keys() <= required | ({"created"} if push else set()) and
                type(saved.get("version")) is int and saved["version"] == 1 and
                isinstance(saved.get("approval"), str) and bool(saved["approval"]) and
                isinstance(saved.get("authorization"), str) and
                re.fullmatch(r"[0-9a-f]{64}", saved["authorization"]) is not None and
                all(saved.get(key) == value for key, value in candidate_identity.items()))

    def verify_candidate():
        authorize_write()
        if (git(workspace, "rev-parse", "HEAD") != sha or
                git(workspace, "rev-parse", sha + "^{tree}") != tree or
                git(workspace, "diff", "HEAD", "--no-ext-diff", "--no-textconv") or
                evaluated_tree() != tree):
            raise RuntimeError("Delivery commit differs from evaluated candidate")

    verify_candidate()
    if pushed_intent is not None:
        # Only the original unversioned schema may omit the new binding fields.
        # Rebuild those fields from freshly verified evidence, never from HEAD alone.
        legacy_keys = {"branch", "head", "base", "repository"}
        legacy = (legacy_keys <= pushed_intent.keys() and
                  pushed_intent.keys() <= legacy_keys | {"created"})
        if pushed_intent.get("head") != sha:
            raise RuntimeError("Delivery push journal records a different candidate head; reconcile it before retrying")
        if ((legacy and any(pushed_intent.get(key) != binding[key] for key in legacy_keys)) or
                (not legacy and not matches_binding(pushed_intent, push=True))):
            raise RuntimeError("Delivery push journal identity differs; reconcile it before retrying")
    # This receipt survives a push/PR failure and a new Runtime instance. Never
    # replace it with a newly observed HEAD on retry, even for an identical tree.
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT value FROM settings WHERE key=?", ("delivery-candidate:" + run["id"],)).fetchone()
        if prior and not matches_binding(_json_object(prior["value"])):
            raise RuntimeError("Delivery candidate identity changed; reconcile it before retrying")
        if not prior:
            db.execute("INSERT INTO settings(key,value) VALUES (?,?)", ("delivery-candidate:" + run["id"], encode(binding)))
    existing = json.loads(checked(["gh", "pr", "list", "--repo", repo, "--state", "all", "--head", branch,
                                   "--limit", "1", "--json", "url"]))
    if existing:
        url = existing[0]["url"]
        existing_pr = pr_view(repo, url)
        if existing_pr["headRefOid"] != sha or existing_pr.get("baseRefName") != identity["branch"]:
            raise RuntimeError("Existing PR head or target differs from evaluated candidate")
        if existing_pr.get("state") == "CLOSED":
            raise RuntimeError("Existing PR is closed without merging; explicitly reopen it before retrying delivery")
        # Recover an observed remote fact before any later cancellation can discard it.
        # This path performs no remote write, so fresh publishing authorization is unnecessary.
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            original = db.execute("SELECT state,result FROM runs WHERE id=?", (run["id"],)).fetchone()
            try:
                receipt = json.loads(original["result"] or "{}")
            except (TypeError, ValueError):
                receipt = {}
            if not isinstance(receipt, dict):
                receipt = {}
            receipt["pr"] = url
            pr_versions(receipt, binding)
            state = "superseded" if original["state"] == "superseded" else "pr_open"
            if state == "superseded":
                receipt.update(replanned=True, close_pending=True)
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", ("delivery:" + run["id"], encode(
                {"head": sha, "base": run["base"], "branch": base_branch, "repository": repo})))
            db.execute("UPDATE runs SET state=?,result=? WHERE id=?", (state, encode(receipt), run["id"]))
            if state == "pr_open":
                db.execute("UPDATE tasks SET state='pr_open',updated=? WHERE id=? AND state='awaiting_approval'",
                           (time.time(), task["id"]))
    else:
        if current != run["base"]:
            change = baseline_change(source, run["base"], current)
            store.event("baseline_changed", "Remote baseline evidence invalidated", project["id"], run["id"], change)
            if change['relation'] == 'advanced' and pushed_intent is None:
                from .delivery_generation import GenerationError, prepare_publication
                from .delivery_replay_checks import ReplayRefused
                authorize_write()
                try:
                    prepare_publication(runtime, project, run, approval['id'], workspace, source, current, config)
                except (GenerationError, ReplayRefused) as exc:
                    raise StaleCandidate('Remote baseline changed; replay refused: ' + str(exc)) from exc
                raise RuntimeError('Replay prepared on a new baseline; approve the new candidate before publishing')
            if pushed_intent is not None:
                raise RuntimeError('Baseline changed with an unresolved push journal; reconcile before retrying')
            raise StaleCandidate("Remote baseline changed (" + change["relation"] + "); " + change["recovery"])
        git(workspace, "remote", "set-url", "origin", "https://github.com/" + repo + ".git")
        verify_candidate()
        pushed_intent = {**(pushed_intent if pushed_intent is not None else {"created": time.time()}), **binding}
        # 意图先于远端写落地：进程在 push 后消失时，重试仍能看到同一分支、同一
        # 提交的既有意图；重复 push 指向同一引用，不会产生第二个远端分支。
        store.put_setting("delivery-push:" + run["id"], pushed_intent)
        github_git(workspace, "push", "origin", sha + ":refs/heads/" + branch)
        body = Path(workspace).parent / "pr-body.md"
        body.write_text(pr_body(task, run, outcome), encoding="utf-8")
        verify_candidate()
        url = checked(["gh", "pr", "create", "--repo", repo, "--head", branch, "--base", base_branch,
                       "--title", "完成任务：" + task["title"], "--body-file", str(body)])
    store.put_setting("delivery:" + run["id"], {"head": sha, "base": run["base"], "branch": base_branch,
                                               "repository": repo})
    store.event("pr", "PR created", project["id"], run["id"], {"url": url, "head": sha})
    return url


def monitoring_due(outcome, config, now, polled=None):
    from .storage_tools import pending_investigation
    feedback_record = outcome.get("feedback")
    if not isinstance(feedback_record, dict):
        feedback_record = {}
    if pending_investigation(feedback_record) is not None:
        return True
    if outcome.get("monitoring_completed"):
        return False
    # 已用尽尝试次数：只再进一次以收敛终态，绝不重做快照与固定检查。
    if _feedback_exhausted(outcome):
        return True
    # 合并后验证抛异常后同样要退避：异常可能持续数小时（sandbox、磁盘、评估器），
    # 每个调度周期立刻重做快照与全量检查会把故障放大成资源占用与事件刷写。
    if not _feedback_retry_due(outcome, now):
        return False
    if polled is None:
        polled = outcome.get("feedback_polled_at", feedback_record.get("checked_at", 0))
    return (now - outcome.get("merged_at", now) > config["limits"]["retention_days"] * 86400 or
            now - polled >= config["delivery"]["feedback_minutes"] * 60)


def _last_poll(store, run, outcome):
    """上次反馈轮询时间。心跳写入 settings，避免仅为一个时间戳重写整行 runs.result。"""
    record = outcome.get("feedback")
    if not isinstance(record, dict):
        record = {}
    return max(store.setting("feedback-polled:" + run["id"], 0) or 0,
               outcome.get("feedback_polled_at", 0) or 0,
               record.get("checked_at", 0) or 0)


def _persist_result(store, run, outcome, ci_attention=False, *, merge_regressed=False):
    """仅在编码结果真正变化时写 runs.result；无新证据的 tick 不得整行重写。"""
    encoded = encode(outcome)
    previous = run.get("result") or "{}"
    if encoded == previous:
        return False
    if ci_attention:
        observation = outcome["delivery_ci_inconclusive"]
        with store.connect() as db:
            changed = db.execute("UPDATE runs SET result=? WHERE id=? AND state='pr_open' AND result=?",
                                 (encoded, run["id"], previous)).rowcount
            if not changed:
                return False
            db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
                       (run["project"], run["id"], "delivery_ci_inconclusive",
                        "CI checks need manual review for %s: %s" % (observation["head"],
                                                                      ", ".join(observation["reasons"])),
                        encode(observation), time.time()))
    elif merge_regressed:
        from .knowledge import record_memory_feedback
        with store.connect() as db:
            db.execute("UPDATE runs SET result=? WHERE id=?", (encoded, run["id"]))
            record_memory_feedback(db, run["project"], run["id"], "regressed")
    else:
        store.execute("UPDATE runs SET result=? WHERE id=?", (encoded, run["id"]))
    run["result"] = encoded  # 同一 tick 后续调用不再重复写入相同内容。
    return True


def _update_pr_task(store, run, state, now):
    # Tracking may finish after the user requeued or revised this task.
    store.execute("UPDATE tasks SET state=?,updated=? WHERE id=? AND state='pr_open' "
                  "AND NOT EXISTS (SELECT 1 FROM runs WHERE task=? AND "
                  "(started>? OR (started=? AND id>?)))",
                  (state, now, run["task"], run["task"], run["started"], run["started"], run["id"]))


def _supersede_pr(store, run, outcome, task_state, now, feedback_keys=None):
    """Detach tracking from the task and persist close intent before remote writes."""
    _clear_ci_inconclusive(outcome)
    outcome.update(replanned=True, close_pending=True)
    if outcome.get('generation_replan'):
        # 关闭被拒绝、响应丢失或退避期间，禁止调度同一任务再次交付。
        outcome['generation_replan_task_state'] = task_state
        task_state = 'blocked'
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if feedback_keys is not None:
            eligible = db.execute("SELECT 1 FROM tasks WHERE id=? AND state='pr_open' AND NOT EXISTS "
                                  "(SELECT 1 FROM runs WHERE task=? AND (started>? OR (started=? AND id>?)))",
                                  (run["task"], run["task"], run["started"], run["started"], run["id"])).fetchone()
            unseen = [key for key in feedback_keys if not db.execute(
                "SELECT 1 FROM settings WHERE key=?", ("handled:" + key,)).fetchone()]
            if not eligible or not unseen:
                return False
        changed = db.execute("UPDATE runs SET state='superseded',result=? WHERE id=? AND state='pr_open'",
                             (encode(outcome), run["id"])).rowcount
        if changed:
            db.execute("UPDATE tasks SET state=?,available=0,updated=? WHERE id=? AND state='pr_open' "
                       "AND NOT EXISTS (SELECT 1 FROM runs WHERE task=? AND "
                       "(started>? OR (started=? AND id>?)))",
                       (task_state, now, run["task"], run["task"], run["started"], run["started"], run["id"]))
            # 转为关闭流程：此前记录的自动合并意图随之作废，同事务内清理。
            db.execute("DELETE FROM settings WHERE key=?", ("merge-intent:" + run["id"],))
            if feedback_keys:
                observe_terminal(store, run["project"], run["id"], "rework", db=db)
            for key in feedback_keys or []:
                db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)", ("handled:" + key, encode(now)))
    return bool(changed)


# 关闭失败的退避与上限：交付凭据失效、仓库写权限变更或策略拒绝关闭都会长期
# 存在，每个调度周期重发一次失败远端写只会刷写事件、遮蔽同项目其它真实错误。
# 首次失败 5 分钟后重试，逐次翻倍到 1 小时封顶；24 次后（约 1 天）落终态交人工。
CLOSE_ATTEMPT_LIMIT = 24
CLOSE_RETRY_INITIAL = 300
CLOSE_RETRY_MAX = 3600

# 关闭意图只在未放弃时参与轮询；终态行退出查询，不再触碰远端。
_CLOSE_PENDING = ("(r.state='superseded' AND json_valid(r.result) "
                  "AND ((json_extract(r.result,'$.close_pending')=1 "
                  "AND coalesce(json_extract(r.result,'$.close_abandoned'),'')='') "
                  "OR (json_extract(r.result,'$.human_takeover')=1 AND "
                  "json_extract(r.result,'$.delivery_status') IN ('human_takeover','merge_sha_pending'))))")


def _write_retry_delay(attempts):
    return min(CLOSE_RETRY_MAX, CLOSE_RETRY_INITIAL * 2 ** max(0, min(attempts, 8) - 1))

def _retry_delay(initial, cap, attempts):
    """远端写共用的指数退避窗口：首次等待 initial，逐次翻倍，cap 封顶。"""
    return min(cap, initial * 2 ** max(0, min(attempts, 8) - 1))


def _close_retry_delay(attempts):
    return _retry_delay(CLOSE_RETRY_INITIAL, CLOSE_RETRY_MAX, attempts)


def _close_retry_due(outcome, now):
    last = outcome.get("close_retry_at")
    attempts = outcome.get("close_attempts")
    if not isinstance(last, (int, float)) or not isinstance(attempts, int):
        return True
    return now - last >= _write_retry_delay(attempts)


def _release_generation_replan(store, run, outcome, now):
    state = outcome.get('generation_replan_task_state')
    if outcome.get('generation_replan') and state in ('queued', 'blocked'):
        store.execute("UPDATE tasks SET state=?,available=0,updated=? WHERE id=? AND state='blocked' "
                      "AND NOT EXISTS (SELECT 1 FROM runs WHERE task=? AND "
                      "(started>? OR (started=? AND id>?)))",
                      (state, now, run['task'], run['task'], run['started'], run['started'], run['id']))


def _close_superseded_pr(store, run, outcome, repo, pr, cancelled, now, generation_admitted=None):
    """Observe a superseded PR and record a merge instead of discarding it.

    Returns True when the run was advanced to merged, so the caller still runs
    post-merge feedback and release advancement for code that already landed.
    """
    # A failed/lost response leaves the intent durable. Always observe remote state
    # before retrying, including manual closes and merges while the worker was down.
    # Some callers refresh the PR after detaching the task. Recheck that
    # snapshot as well so a push during the replan cannot trigger a close.
    policy = store.setting("delivery:" + run["id"])
    if not isinstance(policy, dict) or not all(policy.get(key) for key in ("head", "branch", "base")):
        return False
    if pr.get("headRefOid") and pr["headRefOid"] != policy["head"]:
        sealed = store.setting("run-baseline:" + run["id"]) == {
            "repository": repo, "branch": policy["branch"], "sha": policy["base"]}
        if _observe_takeover(store, {**run, "state": "superseded"}, outcome, policy, pr, now, sealed):
            return False
    if outcome.get('generation_replan') and (
            not generation_admitted or not generation_admitted(pr)):
        return
    if pr["state"] == "MERGED" and not outcome.get("remote_merged"):
        # A new merge may have appeared between the gate and the close read.
        sealed = outcome.get("generation_replan") or store.setting("run-baseline:" + run["id"]) == {
            "repository": repo, "branch": policy["branch"], "sha": policy["base"]}
        _observe_takeover(store, {**run, "state": "superseded"}, outcome, policy, pr, now, sealed)
    if pr["state"] == "OPEN":
        if cancelled():
            return
        attempts = outcome.get("close_attempts")
        attempts = (attempts if isinstance(attempts, int) else 0) + 1
        # 尝试先落盘再发起远端写：响应丢失或进程中断同样要退避，否则下一轮
        # tick 会立刻重发同一次失败写入。
        outcome["close_attempts"] = attempts
        outcome["close_retry_at"] = now
        store.execute("UPDATE runs SET result=? WHERE id=? AND state='superseded'", (encode(outcome), run["id"]))
        try:
            checked(["gh", "pr", "close", outcome["pr"], "--repo", repo])
        except Cancelled:
            raise
        except Exception as exc:
            if attempts < CLOSE_ATTEMPT_LIMIT:
                raise
            # 尝试次数用尽：退出关闭候选并只记一条终止事件交人工；失败原因随
            # 事件保留，不再向上抛出重复的 delivery_error。
            outcome["close_abandoned"] = "close failed after %s attempts: %s" % (attempts, exc)
            outcome["close_pending"] = False
            store.execute("UPDATE runs SET result=? WHERE id=? AND state='superseded'", (encode(outcome), run["id"]))
            store.event("delivery_close_abandoned",
                        "Superseded PR close abandoned after %s attempts: %s" % (attempts, exc),
                        run["project"], run["id"])
            store.remote_wait(run["id"], None, time.time())
            return
        _release_generation_replan(store, run, outcome, now)
        outcome["close_status"] = "close_submitted"
        outcome["close_pending"] = False
        store.execute("UPDATE runs SET result=? WHERE id=? AND state='superseded'", (encode(outcome), run["id"]))
        store.remote_wait(run["id"], None, time.time())
        return False
    outcome["close_status"] = pr["state"].lower()
    if pr["state"] == "MERGED":
        # 反馈重排/用户重排与人工合并并发时，代码已经进入主线。此前这里只写
        # close_status=merged，丢掉 merged_sha：run 永远退出监控，既没有合并后
        # 验证与发布资格，任务还会以 queued 重新实现同一改动。
        previous = outcome.get("delivery_status")
        merge_commit = pr.get("mergeCommit")
        oid = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
        if isinstance(oid, str) and oid:
            outcome["merged_sha"] = oid
            outcome["merged_at"] = now
            _record_github_merge_time(outcome, pr)
            outcome["delivery_status"] = "merged"
            outcome["close_pending"] = False
            state = "merged"
        else:
            # 合并事实已确认但拿不到 mergeCommit.oid：保留关闭意图让下一 tick
            # 复查补齐，绝不落成「已合并但 merged_sha 永远为空」的终态。
            outcome["delivery_status"] = "merge_sha_pending"
            outcome["close_pending"] = True
            state = "superseded"
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # 任务可能已被用户或反馈主动重排：置 blocked 保留重排意图，同时阻止
            # 下一轮把已合入的改动再实现一遍。存在更新的 run 时只记事件，绝不
            # 改写新 run 持有的任务状态。
            db.execute("UPDATE tasks SET state='blocked',updated=? WHERE id=? "
                       "AND state IN ('queued','pr_open','blocked','obsolete') "
                       "AND NOT EXISTS (SELECT 1 FROM runs WHERE task=? AND "
                       "(started>? OR (started=? AND id>?)))",
                       (now, run["task"], run["task"], run["started"], run["started"], run["id"]))
            changed = db.execute("UPDATE runs SET state=?,result=? WHERE id=? AND state='superseded'",
                                 (state, encode(outcome), run["id"])).rowcount
            if changed and state == "merged":
                observe_terminal(store, run["project"], run["id"], "merged", db=db)
        if previous not in ("merged", "merge_sha_pending"):
            store.event("delivery_merged_after_supersede",
                        "Superseded PR was already merged; merge evidence recorded",
                        run["project"], run["id"])
        store.remote_wait(run["id"], None, time.time())
        if state == "merged":
            run["state"] = "merged"
        return state == "merged"
    _release_generation_replan(store, run, outcome, now)
    outcome["close_pending"] = False
    store.execute("UPDATE runs SET result=? WHERE id=? AND state='superseded'", (encode(outcome), run["id"]))
    store.remote_wait(run["id"], None, time.time())
    return False


# 合并写失败的退避与上限：分支保护、仓库禁用 squash、合并队列策略都会持续拒绝，
# 每个调度周期重发一次 `gh pr merge` 只会刷写事件并触发 GitHub 二次限流，界面还一直
# 显示「可以合并」。首次失败 5 分钟后重试，逐次翻倍到 1 小时封顶；8 次后落终态交人工。
MERGE_ATTEMPT_LIMIT = 8
MERGE_RETRY_INITIAL = 300
MERGE_RETRY_MAX = 3600


def _merge_intent(value, head):
    """只采信与当前密封 head 一致的意图；换 head 后的旧计数不阻塞新的合并写。"""
    return value if isinstance(value, dict) and value.get("head") == head else {}


def _merge_attempts(intent):
    attempts = intent.get("attempts")
    return attempts if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 0 else 0


def _merge_retry_due(intent, now):
    attempts = _merge_attempts(intent)
    last = intent.get("retry_at", intent.get("at"))
    if not attempts or not isinstance(last, (int, float)):
        return True
    return now - last >= _retry_delay(MERGE_RETRY_INITIAL, MERGE_RETRY_MAX, attempts)


def _merge_exhausted(intent):
    return _merge_attempts(intent) >= MERGE_ATTEMPT_LIMIT


def _abandon_merge(store, run, outcome, key, intent, reason):
    """合并被持续拒绝：落可见终态并只记一条事件，此后不再发起远端写。

    幂等：终态落盘后后续 tick 只刷新 status/明细，不重复写事件。意图键保留，
    直到观测到 MERGED 被消费或人工重置，便于核对最后一次拒因。
    """
    attempts = _merge_attempts(intent)
    outcome["delivery_status"] = "waiting"
    details = [item for item in outcome.get("delivery_checks") or [] if item.get("name") != "merge"]
    outcome["delivery_checks"] = details + [{"name": "merge", "state": "BLOCKED", "url": None}]
    if intent.get("abandoned"):
        return
    store.put_setting(key, {**intent, "abandoned": reason})
    store.event("merge_abandoned", "Merge abandoned after %s attempts: %s" % (attempts, reason),
                run["project"], run["id"])


# 对账放弃后该运行永久退出恢复候选：退避只限频，尝试次数上限才让无果的
# 恢复收敛，也让 maintenance 的清理豁免同步放开 delivery-push 等键。
_RECOVERY_CANDIDATE = ("(r.state='superseded' AND CASE WHEN json_valid(r.result) "
    "THEN coalesce(json_extract(r.result,'$.pr'),'') ELSE 'x' END='' "
    "AND CASE WHEN json_valid(r.result) "
    "THEN coalesce(json_extract(r.result,'$.delivery_recovery_abandoned'),0) ELSE 0 END=0 "
    "AND EXISTS (SELECT 1 FROM settings s WHERE s.key='delivery-push:'||r.id))")

# 900s 退避下约 3 天仍查不到回执的推送视为已被人工处置，不再每小时追问远端。
RECOVERY_ATTEMPT_LIMIT = 72


def _recovery_due(outcome, now):
    last = outcome.get('delivery_recovery_at')
    if not isinstance(last, (int, float)):
        return True
    wait = outcome.get('delivery_recovery_retry')
    return now - last >= (wait if isinstance(wait, (int, float)) and wait > 0 else 3600)


def _block_recovery(store, run, now, reason):
    """Back off while preserving evidence until preconditions can be repaired."""
    detail = 'recovery preconditions unavailable: ' + reason
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT state,result FROM runs WHERE id=?', (run['id'],)).fetchone()
        if not row or row['state'] != 'superseded':
            return
        outcome = parsed_result(row)
        if outcome.get('pr') or outcome.get('delivery_recovery_abandoned'):
            return
        changed = outcome.get('delivery_recovery_blocked') != detail
        outcome['delivery_recovery_blocked'] = detail
        outcome['delivery_recovery_at'] = now
        outcome['delivery_recovery_retry'] = 3600
        db.execute("UPDATE runs SET result=? WHERE id=? AND state='superseded'", (encode(outcome), run['id']))
    if changed:
        store.event('recovery_blocked', 'Superseded delivery reconciliation blocked: ' + detail,
                    run['project'], run['id'])


def _stamp_recovery(store, run_id, now, wait):
    """Record the attempt before any remote read so failures also back off."""
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT state,result FROM runs WHERE id=?', (run_id,)).fetchone()
        if not row or row['state'] != 'superseded':
            return
        outcome = parsed_result(row)
        if outcome.get('pr') or outcome.get('delivery_recovery_abandoned'):
            return
        outcome.pop('delivery_recovery_blocked', None)
        attempts = outcome.get('delivery_recovery_attempts', 0)
        attempts = attempts if isinstance(attempts, int) and attempts >= 0 else 0
        abandoned = attempts >= RECOVERY_ATTEMPT_LIMIT
        if abandoned:
            # The previous attempt may have failed to read GitHub; do not claim
            # that a matching PR was absent. Allow the last attempt to run first.
            outcome['delivery_recovery_abandoned'] = 'exhausted %s attempts; matching PR not confirmed' % RECOVERY_ATTEMPT_LIMIT
        else:
            outcome['delivery_recovery_at'] = now
            outcome['delivery_recovery_retry'] = wait
            outcome['delivery_recovery_attempts'] = attempts + 1
        db.execute("UPDATE runs SET result=? WHERE id=? AND state='superseded'", (encode(outcome), run_id))
        return outcome, abandoned


def _recover_superseded_receipt(runtime, project, run, config, now):
    """Observe a journaled publication without relying on its workspace."""
    store = runtime.store
    intent_key = 'delivery-push:' + run['id']
    intent = store.setting(intent_key)
    if not isinstance(intent, dict):
        row = store.one('SELECT value FROM settings WHERE key=?', (intent_key,))
        if row is not None:
            # 损坏的意图暂时匹配不到回执；保留日志并退避，允许修复后恢复。
            _block_recovery(store, run, now, 'push journal unreadable')
        return
    identity = store.setting('run-baseline:' + run['id'])
    task = store.one('SELECT source FROM tasks WHERE id=? AND project=?', (run['task'], run['project']))
    repo = config['github']['repository']
    if not isinstance(identity, dict):
        _block_recovery(store, run, now, 'missing baseline identity')
        return
    if not task:
        _block_recovery(store, run, now, 'missing task row')
        return
    if not isinstance(repo, str):
        _block_recovery(store, run, now, 'missing repository')
        return
    prefix = 'fix' if task['source'] in ['issue', 'rollback', 'inspection'] else 'feat'
    branch = prefix + '/rsi-' + re.sub(r'[^a-zA-Z0-9._-]', '-', run['id'])
    head = intent.get('head')
    base_branch = identity.get('branch')
    published_base = run['base']
    generation_snapshot = None
    if intent.get('version') == 2:
        # Compare raw values so malformed receipts are never treated as absent.
        snapshot_keys = ['delivery-generation:', 'delivery-candidate:', 'run-baseline:',
                         'delivery-generation-pr:', 'delivery:']
        def recovery_snapshot(db):
            values = [db.execute('SELECT value FROM settings WHERE key=?',
                                (key + run['id'],)).fetchone() for key in snapshot_keys]
            approval = db.execute('SELECT * FROM tasks WHERE id=?', (intent.get('approval'),)).fetchone()
            project_row = db.execute('SELECT * FROM projects WHERE id=?', (project['id'],)).fetchone()
            task_row = db.execute('SELECT * FROM tasks WHERE id=?', (run['task'],)).fetchone()
            global_config = db.execute("SELECT value FROM settings WHERE key='config'").fetchone()
            return ([None if value is None else value['value'] for value in values],
                    dict(approval) if approval else None, dict(project_row) if project_row else None,
                    dict(task_row) if task_row else None, global_config['value'] if global_config else None)
        with store.connect() as db:
            generation_snapshot = recovery_snapshot(db)
        from .delivery_generation import journal_policy, GenerationError
        try:
            generation_policy = journal_policy(store, run, intent)
        except GenerationError as exc:
            _block_recovery(store, run, now, str(exc))
            return
        published_base = generation_policy['base']
    if (not isinstance(head, str) or not re.fullmatch(r'[0-9a-fA-F]{40}', head) or
            not isinstance(base_branch, str) or not base_branch or
            intent.get('branch') != branch or intent.get('repository') != repo or
            intent.get('base') != published_base or identity != {
                'repository': repo, 'branch': base_branch, 'sha': run['base']}):
        _block_recovery(store, run, now, 'push journal does not match the run baseline')
        return
    if repo.lower() != origin_repository(project['path']).lower():
        _block_recovery(store, run, now, 'repository mismatch')
        return
    # 前置条件齐全后才计次：先落盘再远端读，失败的查询同样按退避重试。
    stamped = _stamp_recovery(store, run['id'], now, 900)
    if stamped is None:
        return
    outcome, abandoned = stamped
    if abandoned:
        store.event('recovery_abandoned',
                    'Superseded delivery reconciliation stopped: ' + outcome['delivery_recovery_abandoned'],
                    project['id'], run['id'])
        return
    records = json.loads(checked(['gh', 'pr', 'list', '--repo', repo, '--state', 'all',
        '--head', branch, '--limit', '100', '--json',
        'url,state,headRefOid,headRefName,headRepository,headRepositoryOwner,baseRefName,mergeCommit,mergedAt']))
    if not isinstance(records, list) or len(records) >= 100:
        raise ValueError('Incomplete PR recovery response')
    matches = []
    for pr in records:
        if not isinstance(pr, dict):
            raise ValueError('Invalid PR recovery response')
        url = pr.get('url')
        if (isinstance(url, str) and re.fullmatch(r'https://github\.com/' + re.escape(repo) + r'/pull/[1-9][0-9]*', url, re.I)
                and pr.get('headRefName') == branch and pr.get('headRefOid') == head
                and str(_dict_field(pr, 'headRepository').get('nameWithOwner', '')).lower() == repo.lower()
                and isinstance(pr.get('headRepositoryOwner'), dict)
                and str(pr['headRepositoryOwner'].get('login', '')).lower() == repo.split('/')[0].lower()
                and pr.get('baseRefName') == base_branch and pr.get('state') in ('OPEN', 'CLOSED', 'MERGED')):
            matches.append(pr)
    if len(matches) > 1:
        raise ValueError('Ambiguous PR recovery response')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM runs WHERE id=?', (run['id'],)).fetchone()
        saved_intent = db.execute('SELECT value FROM settings WHERE key=?', ('delivery-push:' + run['id'],)).fetchone()
        if not row or row['state'] != 'superseded' or not saved_intent or json.loads(saved_intent['value']) != intent:
            return
        outcome = json.loads(row['result'] or '{}')
        if not isinstance(outcome, dict) or outcome.get('pr'):
            return
        outcome['delivery_recovery_at'] = now
        outcome['delivery_recovery_retry'] = 3600
        state = 'superseded'
        if matches:
            if generation_snapshot is not None:
                from .delivery_generation import journal_policy_db, record_verified_merge, _setting
                try:
                    if (recovery_snapshot(db) != generation_snapshot or
                            any(row[key] != run[key] for key in ('base', 'config', 'task', 'project', 'path', 'started')) or
                            journal_policy_db(db, dict(row), intent) != generation_policy or
                            row['result'] != encode(stamped[0])):
                        return
                    pr = matches[0]
                    if pr['state'] == 'MERGED' and not re.fullmatch(
                            r'[0-9a-f]{40,64}', _dict_field(pr, 'mergeCommit').get('oid', '')):
                        return
                    receipt_key = 'delivery-generation-pr:' + run['id']
                    raw_receipt = db.execute('SELECT value FROM settings WHERE key=?', (receipt_key,)).fetchone()
                    receipt = _setting(db, receipt_key) if raw_receipt else None
                    generation = intent['generation']
                    if raw_receipt and (not isinstance(receipt, dict) or
                            receipt.get('generation') != generation or receipt.get('url') != pr['url'] or
                            'error' in receipt or 'verified_merge' in receipt or
                            ('observation' in receipt and (not isinstance(receipt['observation'], dict) or
                             receipt['observation'].get('state') not in ('OPEN', 'CLOSED', 'MERGED') or
                             receipt['observation'].get('url') != pr['url'] or
                             not _update_pr_identity({**receipt['observation'], 'state': 'OPEN'}, repo,
                                                     base_branch, branch, head)))):
                        return
                    db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',
                               (receipt_key, encode({**(receipt or {}), 'generation': generation,
                                                     'url': pr['url'], 'observation': pr})))
                    if pr['state'] == 'MERGED' and not record_verified_merge(db, run, generation_policy, pr):
                        db.rollback()
                        return
                    outcome['delivery_generation'] = generation
                except (GenerationError, TypeError, ValueError, KeyError, AttributeError):
                    db.rollback()
                    return
            outcome['delivery_recovery_checked'] = True
            pr = matches[0]
            outcome.update(pr=pr['url'], replanned=True, close_pending=pr['state'] == 'OPEN')
            original = setting(db, "delivery-candidate:" + run["id"])
            versions = pr_versions(outcome, {"head": head, "base": published_base}, original)
            outcome["remote_merged"] = pr["state"] == "MERGED"
            if pr['state'] != 'OPEN':
                outcome['close_status'] = pr['state'].lower()
            if pr['state'] == 'MERGED':
                # 创建成功却被撤销的候选其实已经合入：记下合并事实，避免同一改动
                # 被重新实现。仍带反馈/过时原因的候选保留重排意图。
                previous_status = outcome.get('delivery_status')
                merge_commit = pr.get('mergeCommit')
                oid = merge_commit.get('oid') if isinstance(merge_commit, dict) else None
                outcome.update(delivery_status='merged', merged_at=now, close_pending=False, remote_merged=True,
                               merge_target_verified=True, merged_verified_candidate=True, includes_external_changes=False,
                               merged_initial_candidate=head == versions["initial_candidate_sha"])
                versions["merge_sha"] = oid if isinstance(oid, str) and oid else None
                if isinstance(oid, str) and oid:
                    outcome['merged_sha'] = oid
                    _record_github_merge_time(outcome, pr)
                    # 合并提交已经落在主线上：与正常合并路径一致把运行推进到 merged，
                    # 让 tick 的 feedback()/advance() 接手合并后重验与发布推进。
                    # 停在 superseded 会退出后续扫描，同一段代码从此没有验证回执
                    # 和发布资格。oid 缺失时仍保留 superseded（无 sha 无法验证）。
                    state = 'merged'
                if previous_status not in ('stale', 'feedback_replan'):
                    if generation_snapshot is not None and state == 'merged':
                        # Lost publication leaves the original task awaiting approval.
                        # Do not overwrite a newer run's task ownership.
                        db.execute("UPDATE tasks SET state='merged',updated=? WHERE id=? AND state='awaiting_approval' "
                                   "AND NOT EXISTS (SELECT 1 FROM runs WHERE task=? AND "
                                   "(started>? OR (started=? AND id>?)))",
                                   (now, run['task'], run['task'], run['started'], run['started'], run['id']))
                    db.execute("UPDATE tasks SET state='merged',updated=? WHERE id=? AND state IN ('queued','blocked','obsolete') "
                               "AND NOT EXISTS (SELECT 1 FROM runs WHERE task=? AND state='awaiting_approval')",
                               (now, run['task'], run['task']))
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('delivery:' + run['id'], encode(
                {'head': head, 'base': published_base, 'branch': base_branch, 'repository': repo})))
        changed = db.execute("UPDATE runs SET state=?,result=? WHERE id=? AND state='superseded'",
                             (state, encode(outcome), run["id"])).rowcount
        if changed and state == "merged":
            observe_terminal(store, run["project"], run["id"], "merged", db=db)


def schedule(runtime, now=None):
    now = now or time.time()
    store = runtime.store
    if now - store.setting("delivery-scan", 0) < 60:
        return
    store.put_setting("delivery-scan", now)
    projects = set()
    from .release import pending
    for run in store.query("SELECT r.* FROM runs r JOIN projects p ON p.id=r.project "
                           "WHERE p.paused=0 AND (r.state IN ('pr_open','merged') OR " +
                           _CLOSE_PENDING + " OR " + _RECOVERY_CANDIDATE + ")"):
        with runtime.scheduler_scope("delivery_run", run["project"], run["id"]):
            outcome = parsed_result(run)
            if run['state'] == 'superseded' and not outcome.get('pr') and not _recovery_due(outcome, now):
                continue
            if "restore_invalidation" in outcome:
                # Keep scanning other runs: the scheduler scope records this run's
                # error once and clears it when the row becomes readable again.
                raise ValueError("Delivery run result is not valid JSON")
            if (run["state"] in ["pr_open", "superseded"] or pending(runtime, run) or
                    monitoring_due(outcome, runtime.config(run["project"]), now,
                                   _last_poll(store, run, outcome))):
                projects.add(run["project"])
    for project_id in projects:
        with runtime.scheduler_scope("delivery_project", project_id):
            if now - store.setting("delivery-scheduled:" + project_id, 0) < 60:
                continue
            key = "system:delivery"
            task = store.one("SELECT id,state FROM tasks WHERE project=? AND fingerprint=?", (project_id, key))
            from .storage_tools import DELIVERY_ACTIVE
            if task and task["state"] in DELIVERY_ACTIVE:
                continue
            if task:
                store.execute("UPDATE tasks SET state='queued',available=0,updated=? WHERE id=?", (now, task["id"]))
            else:
                store.add_task(project_id, "system_delivery", key, "PR tracking and post-merge verification", priority=110)
            store.put_setting("delivery-scheduled:" + project_id, now)


def _finish_merge(runtime, project, run, outcome, config, now, active_run, tracking_cancelled, shared=None):
    """Run post-merge feedback and release advancement for a recorded merge."""
    store = runtime.store
    active = store.one("SELECT * FROM runs WHERE id=?", (active_run,)) if active_run else None
    feedback(runtime, project, run, outcome, config, now,
             (lambda: runtime.is_cancelled(active)) if active else None,
             shared=shared)
    from .release import advance
    from .telemetry import merge_attribution
    if isinstance(outcome.get("pr_versions"), dict):
        outcome["pr_versions"]["post_merge_outcome"] = merge_attribution(outcome)["postmerge_state"]
    outcome["automation"] = advance(runtime, project, run, outcome, tracking_cancelled)
    _persist_result(store, run, outcome)


def tick(runtime, now=None, project_id=None, active_run=None):
    now = now or time.time()
    store = runtime.store
    # 入口处归一化：调用方约定传运行 id 字符串；若误传 run 字典则取其 id，
    # 其余真值非字符串转为字符串，空值保持 falsy，后续一律使用归一后的值参与查询。
    if isinstance(active_run, dict):
        active_run = active_run.get("id")
    if active_run and not isinstance(active_run, str):
        active_run = str(active_run)
    tick_key = "delivery-tick" + (":" + project_id if project_id else "")
    if now - store.setting(tick_key, 0) < 60:
        return
    store.put_setting(tick_key, now)

    def tracking_cancelled():
        if runtime.stop.is_set():
            return True
        if not active_run:
            return False
        current = store.one("SELECT * FROM runs WHERE id=?", (active_run,))
        return not current or runtime.is_cancelled(current)

    def generation_replan_cancelled(run, outcome, pr=None):
        if not outcome.get('generation_replan'):
            return False
        try:
            from .delivery_generation import journal_policy
            target = outcome['generation_replan_target']
            sealed = target['policy']
            repo = sealed['repository']
            # Git 在任何 SQLite 写事务之外执行，不复用 tick 的 origin 缓存。
            live_project = runtime.project(run['project'])
            live_origin = origin_repository(live_project['path'])
            live = runtime.config(run['project'])
            live_run = store.one('SELECT * FROM runs WHERE id=?', (run['id'],))
            intent = store.setting('delivery-push:' + run['id'])
            identity = store.setting('run-baseline:' + run['id'])
            valid = (live_run and live_run['state'] in ('pr_open', 'superseded') and
                     live['github']['repository'] == repo and live_origin.lower() == repo.lower() and
                     live['delivery']['base_branch'] == target['base_branch'] and
                     (not live['delivery']['base_branch'] or live['delivery']['base_branch'] == sealed['branch']) and
                     store.setting('delivery:' + run['id']) == sealed and
                     identity == target['baseline'] ==
                     {'repository': repo, 'branch': sealed['branch'], 'sha': live_run['base']} and
                     intent == target['intent'] and journal_policy(store, live_run, intent) == sealed and
                     fingerprint(store.setting('delivery-generation:' + run['id'])) == target['generation'] and
                     fingerprint(store.setting('delivery-candidate:' + run['id'])) == target['candidate'] and
                     outcome.get('pr') == target['pr'] == _json_object(live_run['result']).get('pr') and
                     isinstance(target['pr'], str) and
                     re.fullmatch(r'https://github\.com/' + re.escape(repo) + r'/pull/[1-9][0-9]*', target['pr'], re.I))
            if pr is None or pr.get('state') == 'OPEN':
                valid = (valid and not tracking_cancelled() and not live_project['paused'] and
                         _dict_field(_json_object(live_run['config']), 'delivery').get('auto_merge') and
                         live['delivery']['auto_merge'] and live['delivery']['mode'] == 'pr')
            if pr is not None:
                valid = (valid and pr.get('state') in ('OPEN', 'CLOSED', 'MERGED') and
                         pr.get('url') == target['pr'] and
                         _update_pr_identity({**pr, 'state': 'OPEN'}, repo, sealed['branch'],
                                             intent['branch'], sealed['head']))
            if valid:
                if pr is not None:
                    outcome.pop('close_blocked_at', None)
                    outcome.pop('close_blocked_reason', None)
                return False
            reason = 'Generation replan target, PR identity or authority changed; close withheld'
        except Exception as exc:
            reason = 'Generation replan admission unavailable; close withheld: ' + str(exc)[:300]
        outcome['close_blocked_at'] = now
        outcome['close_blocked_reason'] = reason
        # 同时收住旧版本已入队但关闭未完成的 generation 重排；新 run
        # 已取得任务时仅保留证据，不能改写它持有的任务状态。
        store.execute("UPDATE tasks SET state='blocked',updated=? WHERE id=? "
                      "AND state IN ('queued','pr_open') "
                      "AND EXISTS (SELECT 1 FROM runs WHERE id=? AND state='superseded') "
                      "AND NOT EXISTS (SELECT 1 FROM runs WHERE task=? AND "
                      "(started>? OR (started=? AND id>?)))",
                      (now, run['task'], run['id'], run['task'], run['started'], run['started'], run['id']))
        _persist_result(store, run, outcome)
        store.event('delivery_close_blocked', reason, run['project'], run['id'])
        return True

    # 同一 tick 内多个就绪 PR / 到期监控共享同一份基线读数：首个调用触发一次
    # 真实 fetch，其余直接复用。publish 不在此路径；合并准入/监控的密封目标
    # 仍逐 run 对共享值复核 sha/branch，字典随 tick 结束丢弃，不读跨 tick 陈旧值。
    # 键按 (项目, 目标分支) 隔离：同项目不同目标分支的 fetch 结果绝不互用，
    # 否则 main 的监控读数会让面向 release 的就绪 run 被静默跳过。
    tick_baselines = {}
    origins = {}
    from .release import pending

    runs = store.query("SELECT r.* FROM runs r WHERE (r.state IN ('pr_open','merged') OR " +
                       _CLOSE_PENDING + " OR " + _RECOVERY_CANDIDATE + ")" +
                       (" AND r.project=?" if project_id else "") + " ORDER BY r.started",
                       (project_id,) if project_id else ())
    # 每个受跟踪 PR 精确读一次，同一份读数供合并门禁、superseded 身份校验与反馈
    # 观测共用。批量 gh pr list 在 PR 较多的仓库会超出 GraphQL 网关时限（稳定
    # 502/504），失败后仍要逐条补读并留下误导性事件，因此不再预读整页。

    def origin(path):
        # tick 内 origin 远端不会变化：同项目多个 run 共用首次探测结果。
        if path not in origins:
            origins[path] = origin_repository(path)
        return origins[path]

    for run in runs:
        if tracking_cancelled():
            return
        project = runtime.project(run["project"])
        if project["paused"] or store.one("SELECT 1 FROM runs WHERE project=? AND ended IS NULL AND id<>?", (project["id"], active_run or "")):
            continue
        try:
            config = runtime.config(project["id"])
            outcome = parsed_result(run)
            if run['state'] == 'superseded' and not outcome.get('pr'):
                if _recovery_due(outcome, now):
                    _recover_superseded_receipt(runtime, project, run, config, now)
                continue
            if (run["state"] == "merged" and outcome.get("monitoring_completed") and
                    not monitoring_due(outcome, config, now, _last_poll(store, run, outcome)) and
                    not pending(runtime, run)):
                # 监控已结束且没有发布/部署待办的合并运行不再逐轮重付策略读取、
                # origin 探测与 feedback/advance 调用；新出现的调查或自动化待办
                # 会让本行回到完整跟踪路径。
                continue
            repo = config["github"]["repository"]
            policy = store.setting("delivery:" + run["id"])
            if (not policy or not isinstance(policy, dict) or not repo or
                    repo.lower() != origin(project["path"]).lower()):
                continue
            if not all(isinstance(policy.get(key), str) for key in ("branch", "base", "head")):
                # 交付策略损坏时无法安全判断远端状态；跳过本轮而非终止整个追踪循环。
                store.event("delivery_policy_invalid", "Stored delivery policy is missing required fields; tracking skipped",
                            project["id"], run["id"])
                continue
            identity = store.setting("run-baseline:" + run["id"])
            sealed_target = identity == {"repository": repo, "branch": policy["branch"], "sha": policy["base"]}
            generation_row = store.one('SELECT 1 FROM settings WHERE key=?', ('delivery-generation:' + run['id'],))
            if generation_row:
                from .delivery_generation import journal_policy, GenerationError
                try:
                    # The historical baseline seals the original SHA; the v2 journal
                    # seals the replay parent. Both must still name today's repo.
                    sealed_target = (identity == {'repository': repo, 'branch': policy['branch'], 'sha': run['base']} and
                                     policy.get('repository') == repo and
                                     journal_policy(store, run, store.setting('delivery-push:' + run['id'])) == policy)
                except GenerationError as exc:
                    store.event('delivery_policy_invalid', str(exc), project['id'], run['id'])
                    continue
            if generation_row and not sealed_target:
                continue
            pr_url = outcome.get("pr")
            if run["state"] in ["pr_open", "superseded"] and not isinstance(pr_url, str):
                # result 中 pr 字段缺失或类型错误，后续 merge/close 判断无从谈起。
                continue
            if run["state"] == "superseded":
                blocked_at = outcome.get("close_blocked_at")
                if isinstance(blocked_at, (int, float)) and now - blocked_at < 3600:
                    # 身份校验失配是可人工修复的状态：退避后再看，不要每个调度
                    # 周期都查询同一个无法关闭的 PR。
                    continue
                if not _close_retry_due(outcome, now):
                    # close 写失败同样退避：权限/凭据失效往往持续数小时，不能
                    # 每轮都重发失败远端写并刷写 delivery_error。
                    continue
            pr = None
            if run["state"] in ["pr_open", "superseded"]:
                # 失败由外层记 delivery_error，只影响本 run，不波及其它跟踪项。
                pr = pr_view(repo, pr_url)
            if run["state"] in ["pr_open", "superseded"] and pr is None:
                continue
            if pr is not None:
                # First reconcile a journaled push. Feedback, retries and close
                # intents must never act on an externally updated head.
                if not outcome.get("pr_versions"):
                    pr_versions(outcome, policy, store.setting("delivery-candidate:" + run["id"]))
                update_intent = store.setting("delivery-update:" + run["id"])
                if run["state"] == "pr_open" and isinstance(update_intent, dict):
                    policy, pending_update = _reconcile_branch_update(store, run, policy, repo, pr)
                    if not pending_update:
                        outcome.pop("delivery_update_blocked", None)
                    identity = store.setting("run-baseline:" + run["id"])
                    sealed_target = identity == {"repository": repo, "branch": policy["branch"], "sha": policy["base"]}
                    if (pending_update and pr.get("state") == "OPEN" and
                            pr.get("headRefOid") in (policy["head"], _dict_field(update_intent, "new_policy").get("head"))
                            and not _update_pr_identity(pr, repo, policy["branch"], update_intent.get("head_branch"),
                                                        policy["head"])):
                        _clear_ci_inconclusive(outcome)
                        outcome["delivery_status"] = "waiting"
                        _persist_result(store, run, outcome)
                        continue
                if _observe_takeover(store, run, outcome, policy, pr, now, sealed_target):
                    continue
            feedback_keys = []
            inline_pending = False
            if run["state"] == "pr_open":
                task = store.one("SELECT state FROM tasks WHERE id=?", (run["task"],))
                newer = store.one("SELECT 1 FROM runs WHERE task=? AND "
                                  "(started>? OR (started=? AND id>?))",
                                  (run["task"], run["started"], run["started"], run["id"]))
                try:
                    inline_reviews = {}
                    if task and task["state"] == "pr_open" and not newer and not tracking_cancelled():
                        inline_reviews = _inline_review_evidence(store, run, pr, pr_url, repo, policy["head"],
                                                                 tracking_cancelled, now)
                        inline_pending = any(item["status"] in _INLINE_DEFERRED for item in inline_reviews.values())
                    # Checks on a behind branch will be rerun after updating it.
                    feedback_keys = record_pr_feedback(store, run, pr_url, pr,
                        actionable_ci=not (pr.get("headRefOid") == policy["head"] and
                                           pr.get("baseRefOid") is not None and
                                           pr["baseRefOid"] != policy["base"]), inline_reviews=inline_reviews,
                        review_head=policy["head"])
                except Cancelled:
                    raise
                except Exception:
                    # A partial evidence write must not allow an automated close or merge.
                    inline_pending = bool(pr.get("reviews"))
                    store.event("pr_feedback_error", "PR feedback could not be recorded", project["id"], run["id"])
                if not task or task["state"] != "pr_open" or newer:
                    # Also recover older databases where a requeue preceded a failed close.
                    if _supersede_pr(store, run, outcome, task["state"] if task else "blocked", now):
                        run["state"] = "superseded"
            if run["state"] == "superseded":
                recovery_intent = store.setting('delivery-push:' + run['id'])
                if outcome.get('delivery_recovery_checked') and (
                        not sealed_target or pr.get('headRefOid') != policy['head'] or
                        pr.get('baseRefName') != policy['branch'] or
                        not isinstance(recovery_intent, dict) or pr.get('headRefName') != recovery_intent.get('branch') or
                        str(_dict_field(pr, 'headRepository').get('nameWithOwner', '')).lower() != repo.lower() or
                        not isinstance(pr.get('headRepositoryOwner'), dict) or
                        str(pr['headRepositoryOwner'].get('login', '')).lower() != repo.split('/')[0].lower()):
                    outcome['close_blocked_at'] = now
                    outcome['close_blocked_reason'] = 'recovered PR identity does not match the sealed target'
                    store.execute("UPDATE runs SET result=? WHERE id=? AND state='superseded'",
                                  (encode(outcome), run['id']))
                    store.event('delivery_close_blocked', outcome['close_blocked_reason'],
                                project['id'], run['id'])
                    continue
                if pr.get('state') == 'OPEN' and generation_replan_cancelled(run, outcome):
                    continue
                if _close_superseded_pr(store, run, outcome, repo, pr,
                                        lambda: tracking_cancelled() or runtime.project(project['id'])['paused'] or
                                        generation_replan_cancelled(run, outcome), now,
                                        generation_admitted=lambda observed: not generation_replan_cancelled(run, outcome, observed)):
                    _finish_merge(runtime, project, run, outcome, config, now,
                                  active_run, tracking_cancelled, tick_baselines)
                continue
            if run["state"] == "pr_open":
                gate = merge_gate(pr, policy["head"], policy["base"])
                if pr.get("baseRefName", policy["branch"]) != policy["branch"] or (
                        config["delivery"]["base_branch"] and config["delivery"]["base_branch"] != policy["branch"]):
                    gate = "stale"
                if gate == "behind" and not sealed_target:
                    # 密封身份都对不上时不是「基线前进」，仍按原路径重排。
                    gate = "stale"
                if gate == "stale":
                    # 落库判定依据而不只是结论：head 被推、主线前进、目标被改指
                    # 三种成因的补救动作不同，只留一个 stale 会诱使人重做候选。
                    outcome["delivery_stale"] = stale_reason(pr, policy, config["delivery"]["base_branch"])
                # 与状态同点落库：读方不必跳 GitHub 就能分辨哪条检查在排队、哪条失败。
                # 全绿或无可展示项时清掉上一 tick 的明细，避免状态前进后面板仍显示旧失败。
                # behind 的检查属于旧 head，更新分支后必然重跑，故不落库。
                details = delivery_checks(pr) if gate != "behind" else []
                if gate == "stale" and not feedback_keys and not any(
                        item["state"] in CHECK_FAILURE_STATES for item in details):
                    details = []
                if details:
                    outcome["delivery_checks"] = details
                else:
                    outcome.pop("delivery_checks", None)
                ci_attention = False
                if pr["state"] != "OPEN" or gate != "waiting_ci":
                    _clear_ci_inconclusive(outcome)
                if pr["state"] == "MERGED":
                    # 崩溃对账：意图在 gh pr merge 之前落盘，与终态落库原子消费，
                    # 区分「本进程发起的合并」与「人工合并」；缺失或损坏时回落 pr_view。
                    if (not sealed_target or pr["headRefOid"] != policy["head"] or
                            pr.get("baseRefName", policy["branch"]) != policy["branch"]):
                        target_state = "unverified_merge"
                        outcome["delivery_status"] = "unverified_merge"
                    else:
                        merge_commit = pr.get("mergeCommit")
                        if not isinstance(merge_commit, dict):
                            merge_commit = {}
                        merged_oid = merge_commit.get("oid")
                        if isinstance(merged_oid, str) and merged_oid:
                            target_state = "merged"
                            outcome["merged_sha"] = merged_oid
                            outcome["merged_at"] = now
                            _record_github_merge_time(outcome, pr)
                            outcome["delivery_status"] = "merged"
                        else:
                            # mergeCommit oid 缺失（merge-queue/GC）时保持 pr_open 重试，
                            # 避免永久 merged 但 merged_sha 永远为空、反馈循环无法验证。
                            target_state = "pr_open"
                            outcome["delivery_status"] = "merge_sha_pending"
                    intent_key = "merge-intent:" + run["id"]
                    with store.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        row = db.execute("SELECT value FROM settings WHERE key=?", (intent_key,)).fetchone()
                        intent = None
                        if row:
                            db.execute("DELETE FROM settings WHERE key=?", (intent_key,))
                            try:
                                intent = json.loads(row["value"])
                            except Exception:
                                intent = None
                        outcome["merged_by_local"] = isinstance(intent, dict) and intent.get("head") == policy["head"]  # type: ignore
                        if target_state == 'merged' and generation_row:
                            from .delivery_generation import record_verified_merge
                            record_verified_merge(db, run, policy, pr)
                        db.execute("UPDATE runs SET state=?,result=? WHERE id=?", (target_state, encode(outcome), run["id"]))
                        if target_state == "merged":
                            observe_terminal(store, project["id"], run["id"], "merged", db=db)
                    run["state"] = target_state
                    if target_state == "unverified_merge":
                        _update_pr_task(store, run, "blocked", now)
                    elif target_state == "merged":
                        _update_pr_task(store, run, "merged", now)
                        task = store.one("SELECT source,evidence FROM tasks WHERE id=?", (run["task"],))
                        if task and task["source"] == "rollback":
                            try:
                                task_evidence = json.loads(task["evidence"] or "[]")
                            except (TypeError, ValueError):
                                task_evidence = []
                            if not isinstance(task_evidence, list):
                                task_evidence = []
                            first_evidence = task_evidence[0] if task_evidence else None
                            original_id = first_evidence.get("run") if isinstance(first_evidence, dict) else None
                            if original_id:
                                original = store.one("SELECT result,task FROM runs WHERE id=? AND project=?", (original_id, project["id"]))
                                if original:
                                    try:
                                        result = json.loads(original["result"] or "{}")
                                    except (TypeError, ValueError):
                                        result = {}
                                    if not isinstance(result, dict):
                                        result = {}
                                    result["reverted_by"] = run["id"]
                                    if isinstance(result.get("pr_versions"), dict):
                                        result["pr_versions"]["post_merge_outcome"] = "reverted"
                                    prior_feedback = result.get("feedback")
                                    if not isinstance(prior_feedback, dict):
                                        prior_feedback = {}
                                    result["feedback"] = {**prior_feedback, "state": "reverted"}
                                    with store.connect() as db:
                                        db.execute("UPDATE runs SET state='reverted',result=? WHERE id=?", (encode(result), original_id))
                                        db.execute("UPDATE tasks SET state='reverted',updated=? WHERE id=?", (now, original["task"]))
                                        observe_terminal(store, project["id"], original_id, "reverted", db=db)
                elif pr["state"] == "CLOSED":
                    outcome["delivery_status"] = "closed"
                    with store.connect() as db:
                        db.execute("UPDATE runs SET state='pr_closed' WHERE id=?", (run["id"],))
                        observe_terminal(store, project["id"], run["id"], "rejected", db=db)
                    _update_pr_task(store, run, "pr_closed", now)
                else:
                    if feedback_keys and not inline_pending and not tracking_cancelled():
                        task = store.one("SELECT attempts FROM tasks WHERE id=?", (run["task"],))
                        state = "queued" if task and (task["attempts"] or 0) <= config["limits"]["retries"] else "blocked"
                        previous = dict(outcome)
                        outcome["delivery_status"] = "feedback_replan"
                        if _supersede_pr(store, run, outcome, state, now, feedback_keys):
                            try:
                                if _close_superseded_pr(store, run, outcome, repo, pr,
                                                        lambda: tracking_cancelled() or runtime.project(project["id"])["paused"], now):
                                    _finish_merge(runtime, project, run, outcome, config, now,
                                                  active_run, tracking_cancelled, tick_baselines)
                            finally:
                                # 基线同时前进时同样要留下成因，否则反馈重排的日志
                                # 会丢掉“为什么这个候选已经不能合并”。
                                if gate == "stale":
                                    _record_superseded(store, run, outcome)
                            continue
                        outcome = previous
                    if inline_pending and gate in {"stale", "behind", "ready", "ci_failed"}:
                        # Keep the reviewed commit available while evidence is incomplete.
                        gate = "waiting_review"
                    outcome["delivery_status"] = gate
                    if gate == "waiting_ci" and pr["state"] == "OPEN":
                        ci_attention = _observe_ci_inconclusive(outcome, pr, policy["head"], now, details)
                    # 同时要求运行时及当前项目授权，撤销授权立即阻止合并。
                    try:
                        run_config = json.loads(run["config"] or "{}")
                    except (TypeError, ValueError):
                        run_config = {}
                    authorized = _dict_field(run_config, "delivery").get("auto_merge") and config["delivery"]["auto_merge"]
                    authorized = authorized and sealed_target
                    if gate == "behind" and authorized and not tracking_cancelled():
                        # 基线前进：先更新同一 PR 的分支再重跑检查，不再关闭重排整轮。
                        gate = update_behind(runtime, project, run, outcome, policy, repo, now, pr, tracking_cancelled)
                        if gate == "human_takeover":
                            continue
                    outcome["delivery_status"] = "waiting" if gate == "behind" else gate
                    intent_key = "merge-intent:" + run["id"]
                    intent = _merge_intent(store.setting(intent_key), policy["head"])
                    # 退避期内（或已达上限）不进入准入复核：既不 fetch/探测远端，也不重发
                    # `gh pr merge`，更不重复写事件；到期后沿用同一意图计数再试。
                    if gate == "ready" and authorized and _merge_exhausted(intent):
                        _abandon_merge(store, run, outcome, intent_key, intent,
                                       intent.get("last_error") or "remote merge rejected")
                    if (gate == "ready" and authorized and not _merge_exhausted(intent) and
                            _merge_retry_due(intent, now) and not runtime.project(project["id"])["paused"]):
                        # 同一 tick 内的就绪 run 共享一次真实 fetch：首个准入复核
                        # （或更早的监控观测）留下的本轮读数按目标分支复用，密封判定
                        # 仍逐 run 对共享值复核 sha/branch，不读跨 tick 陈旧值。
                        # 缓存键含目标分支：main 的监控读数不得顶替 release 的准入复核。
                        cached_base = tick_baselines.get((project["id"], policy["branch"]))
                        if cached_base:
                            _, remote, branch = cached_base
                        else:
                            # 与 feedback() 一致：缓存里没有该目标分支的读数时按密封
                            # 分支重新 fetch，不能拿 main 的监控读数跳过 release 的准入。
                            pinned_policy = merge(config, {"delivery": {"base_branch": policy["branch"]}})
                            source, remote, branch = baseline(runtime, project, pinned_policy)
                            tick_baselines[(project["id"], branch)] = (source, remote, branch)
                        if remote == policy["base"] and branch == policy["branch"]:
                            task = store.one("SELECT * FROM tasks WHERE id=?", (run["task"],))
                            if task and task["source"] == "issue":
                                try:
                                    issue_current = runtime.issue_still_open(project, task, config)
                                except StaleCandidate as exc:
                                    issue_current = False
                                    outcome["issue_stale_reason"] = str(exc)
                                if not issue_current:
                                    if tracking_cancelled():
                                        return
                                    if not outcome.get("issue_stale_reason"):
                                        outcome["issue_stale_reason"] = "Issue is closed or no longer matches configured labels"
                                    outcome["delivery_status"] = "issue_changed"
                                    # Issue sync will refresh evidence and requeue this task if it is still eligible.
                                    if _supersede_pr(store, run, outcome, "blocked", now):
                                        if _close_superseded_pr(store, run, outcome, repo,
                                                                pr_view(repo, outcome["pr"]), tracking_cancelled, now):
                                            _finish_merge(runtime, project, run, outcome, config, now,
                                                          active_run, tracking_cancelled, tick_baselines)
                                    continue
                        # Fetch and Issue checks can outlive a settings change. Re-read the complete
                        # local authorization under the same lock used by configuration writes.
                        merge_admitted = False
                        with runtime.dispatch_lock:
                            live_project = runtime.project(project["id"])
                            live_config = runtime.config(project["id"])
                            live_run = store.one("SELECT * FROM runs WHERE id=? AND project=?",
                                                 (run["id"], project["id"]))
                            live_policy = store.setting("delivery:" + run["id"])
                            live_identity = store.setting("run-baseline:" + run["id"])
                            live_sealed = live_identity == {"repository": repo, "branch": policy["branch"], "sha": policy["base"]}
                            if generation_row:
                                from .delivery_generation import journal_policy, GenerationError
                                try:
                                    live_sealed = (bool(live_run) and live_identity == {'repository': live_config['github']['repository'],
                                                                   'branch': policy['branch'], 'sha': live_run['base']} and
                                                   policy.get('repository') == live_config['github']['repository'] and
                                                   journal_policy(store, live_run, store.setting('delivery-push:' + run['id'])) == policy)
                                except GenerationError:
                                    live_sealed = False
                            if (remote == policy["base"] and branch == policy["branch"] and
                                    live_run and live_run["state"] == "pr_open" and
                                    _dict_field(_json_object(live_run["config"]), "delivery").get("auto_merge") and
                                    _json_object(live_run["result"]).get("pr") == outcome["pr"] and
                                    live_config["delivery"]["mode"] == "pr" and
                                    live_config["delivery"]["auto_merge"] and
                                    live_config["github"]["repository"] == repo and
                                    live_config["delivery"]["base_branch"] == config["delivery"]["base_branch"] and
                                    (not live_config["delivery"]["base_branch"] or
                                     live_config["delivery"]["base_branch"] == policy["branch"]) and
                                    # 合并准入复核必须实时探测 origin：fetch 期间远端可能被改指向
                                    # 别的仓库，复用 tick 开头的读数会放行一次本该拒绝的合并。
                                    repo.lower() == origin_repository(live_project["path"]).lower() and
                                    live_policy == policy and live_identity == identity and
                                    live_sealed and
                                    not live_project["paused"] and not tracking_cancelled()):
                                merge_admitted = True
                                # 与关闭写同序：先在意图里落盘 attempts+1 再发请求，响应丢失或
                                # 进程中断同样计入退避，下一 tick 不会立刻重发同一次失败写入。
                                prior = _merge_intent(store.setting(intent_key), policy["head"])
                                store.put_setting(intent_key, {
                                    "head": policy["head"], "at": now,
                                    "attempts": _merge_attempts(prior) + 1, "retry_at": now})
                        if merge_admitted:
                            intent = _merge_intent(store.setting(intent_key), policy["head"])
                            attempts = _merge_attempts(intent)
                            try:
                                checked(["gh", "pr", "merge", outcome["pr"], "--repo", repo, "--squash",
                                         "--match-head-commit", policy["head"]])
                            except ProcessError as exc:
                                # 提交失败时保留意图：远端可能已生效（响应丢失），
                                # 由下一轮对账凭意图与 pr_view 澄清；明确的拒绝按退避
                                # 重试，达到上限后落终态交人工，不再每 tick 重发远端写。
                                reason = str(exc)[:500]
                                if attempts >= MERGE_ATTEMPT_LIMIT:
                                    _abandon_merge(store, run, outcome, intent_key, intent, reason)
                                else:
                                    store.put_setting(intent_key, {**intent, "last_error": reason})
                                    store.event("merge_intent_retry", reason, project["id"], run["id"])
                            else:
                                outcome["delivery_status"] = "merge_submitted"
                    elif gate == "stale" and not outcome.get("replanned"):
                        if generation_replan_cancelled(run, outcome):
                            outcome['delivery_status'] = 'waiting'
                            _persist_result(store, run, outcome)
                            continue
                        if tracking_cancelled():
                            return
                        task = store.one("SELECT attempts FROM tasks WHERE id=?", (run["task"],))
                        state = "queued" if (task["attempts"] or 0) <= config["limits"]["retries"] else "blocked"
                        if _supersede_pr(store, run, outcome, state, now):
                            try:
                                if _close_superseded_pr(store, run, outcome, repo,
                                                        pr_view(repo, outcome["pr"]),
                                                        lambda: tracking_cancelled() or runtime.project(project['id'])['paused'] or
                                                        generation_replan_cancelled(run, outcome), now,
                                                        generation_admitted=lambda observed:
                                                        not generation_replan_cancelled(run, outcome, observed)):
                                    _finish_merge(runtime, project, run, outcome, config, now,
                                                  active_run, tracking_cancelled, tick_baselines)
                            finally:
                                _record_superseded(store, run, outcome)
                        continue
                status = outcome.get("delivery_status")
                store.remote_wait(run["id"], status if status in ["waiting_ci", "waiting_review", "waiting", "merge_submitted"] else None, now)
                if not _persist_result(store, run, outcome, ci_attention=ci_attention) and ci_attention:
                    continue
            if run["state"] == "merged" and outcome.get("merged_sha"):
                _finish_merge(runtime, project, run, outcome, config, now,
                              active_run, tracking_cancelled, tick_baselines)
            _persist_result(store, run, outcome)
        except Cancelled:
            # 暂停项目/取消 run 是正常控制流：交给运行器把本次 run 收尾为
            # interrupted，不能落进错误事件流污染真实失败信号。
            raise
        except Exception as exc:
            store.event("delivery_error", str(exc), project["id"], run["id"])


def committed_changes(source, start, end):
    """Diff two committed SHAs; clean snapshots have no working-tree delta to read."""
    if start == end:
        return []
    return [name for name in git(
        source, "diff", "--name-only", "-z", start, end, "--").split("\0") if name]


POSTMERGE_EVAL_PREFIX = "postmerge-eval:"
POSTMERGE_EVAL_KEEP = 8
POSTMERGE_EVAL_ROWS = 40
POSTMERGE_EVAL_TEXT = 800


def postmerge_evaluation_key(project, stage, head, checks, changed, acceptance, config, baseline=None,
                             execution=None, seeds=None):
    """Inputs that make two post-merge evaluations of one tree interchangeable.

    `baseline` is the merged tree whose harness the evaluator freezes into the
    candidate: two merges that reach the same head can still disagree when
    that frozen harness differs, so the baseline identity must be part of the
    key. `changed` decides how far the harness is frozen, so empty, known and
    unavailable diffs never share a result. `seeds` is the digest of the
    frozen dependencies the evaluator restores into every tree; naming their
    paths does not prove two runs hold the same bytes. Host validation
    controls live in `validation` and can turn an otherwise passing run into
    insufficient evidence, so they are keyed as well. The merge commit's own
    check and the later mainline candidate are separate stages because they
    evaluate different trees; a different sealed acceptance contract,
    execution environment or resolved backend identity can also decide
    differently.
    """
    return hashlib.sha256(json.dumps(
        {"project": project, "stage": stage, "head": head, "baseline": baseline, "checks": checks,
         "changed": changed,
         "acceptance": [acceptance.get("hash"), acceptance.get("change_kind")] if acceptance else None,
         "environment": config.get("environment"), "sandbox": config.get("sandbox"),
         "validation": config.get("validation"), "seeds": seeds,
         "execution": execution},
        sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def postmerge_execution_identity(runtime, config):
    """Resolve the evaluator's immutable execution identity, or None if unpinnable.

    Persisted reuse crosses ticks, so a mutable Docker tag or an unidentified
    host toolchain cannot prove the checks would run against the same harness;
    callers must stay within one tick when this returns None.
    """
    try:
        identity = runtime.evaluator.execution_identity(config)
    except Exception:
        # Any resolution failure means there is no trustworthy identity.
        return None
    return identity if isinstance(identity, dict) and identity else None


def postmerge_seed_identity(runtime, run, config):
    """Digest of the frozen seeds this run restores, or None when it is unknown.

    `environment.seed_paths` only names paths; two runs of one project can
    freeze different bytes there and still look identical. The run records the
    digest of its frozen copy when it prepares the environment, so reuse must
    key on that record. An empty string means the project seeds nothing;
    ``None`` means the digest cannot be established and no key may be built.
    """
    environment = config.get("environment")
    seed_paths = environment.get("seed_paths") if isinstance(environment, dict) else None
    if not seed_paths:
        return ""
    try:
        row = runtime.store.one("SELECT data FROM events WHERE run=? AND kind='environment' "
                                "ORDER BY created DESC LIMIT 1", (run["id"],))
        recorded = json.loads(row["data"] or "{}") if row else {}
    except (TypeError, ValueError):
        return None
    digest = recorded.get("sha256") if isinstance(recorded, dict) else None
    return "sha256:" + digest if isinstance(digest, str) and digest else None


def bounded_evaluation(result, now):
    """Reusable evidence: the decision plus bounded check rows, never whole logs."""
    checks = result.get("checks")
    groups = list(checks.items()) if isinstance(checks, dict) else []
    # Attribution reads the whole baseline, so its verdict is derived before
    # truncation: a failure past the row budget must not read back as a pass.
    baseline = [row for label, values in groups if label in ("baseline", "acceptance_baseline")
                and isinstance(values, list) for row in values if isinstance(row, dict)]
    baseline_passed = bool(baseline) and all(row.get("passed") is True for row in baseline)
    # Failing rows are admitted first so the bounded evidence still carries the
    # excerpts a reused investigation reports; passing rows fill what is left.
    entries = [(label, row) for label, values in groups if isinstance(values, list)
               for row in values if isinstance(row, dict)]
    entries.sort(key=lambda entry: entry[1].get("passed") is True)
    rows = {str(label)[:40]: [] for label, _ in groups}
    for label, row in entries[:POSTMERGE_EVAL_ROWS]:
        rows[str(label)[:40]].append({key: (str(row.get(key) or "")[-POSTMERGE_EVAL_TEXT:]
                                            if key in ("stdout", "stderr") else row.get(key)) for key in
                                      ("name", "argv", "cwd", "passed", "exit_code", "error", "stdout", "stderr")
                                      if key in row})
    summary = {"decision": result.get("decision"), "reason": result.get("reason"), "checks": rows,
               "baseline_passed": baseline_passed, "at": now}
    summary.update({key: result[key] for key in (
        "acceptance_hash", "criteria", "coverage", "improvement", "contract", "test_identity_verification",
        "harness_hash", "candidate_full_reused", "execution_environment", "changed_files_available")
        if key in result})
    return summary


def postmerge_reusable(runtime, project, key, head, shared, persisted=True):
    """This tick's shared cache first, then the project's persisted bounded result.

    `persisted=False` keeps reuse inside one tick, where the host and its
    images cannot have been re-resolved between two runs.
    """
    if not key:
        return None, None
    slot = ("postmerge-eval", project["id"], key)
    cached = shared.get(slot) if isinstance(shared, dict) else None
    if cached:
        return cached.get("run"), cached.get("result")
    if not persisted:
        return None, None
    stored = runtime.store.setting(POSTMERGE_EVAL_PREFIX + project["id"] + ":" + key)
    if (isinstance(stored, dict) and stored.get("key") == key and stored.get("head") == head and
            isinstance(stored.get("evaluation"), dict) and
            stored["evaluation"].get("decision") in {"pass", "fail"}):
        return stored.get("run"), stored["evaluation"]
    return None, None


def cache_postmerge_evaluation(runtime, project, key, head, run, result, origin, shared, now, persisted=True):
    """Share a conclusive evaluation within this tick and persist its bounded form."""
    if not key or not isinstance(result, dict) or result.get("decision") not in {"pass", "fail"}:
        return
    if isinstance(shared, dict):
        # Keep the run that actually executed the checks so a later hit still traces to it.
        shared[("postmerge-eval", project["id"], key)] = {"run": origin or run["id"], "result": result}
    if persisted:
        remember_postmerge_evaluation(runtime, project, key, head, run, result, origin, now)


def remember_postmerge_evaluation(runtime, project, key, head, run, result, origin, now):
    """Persist one bounded result; only conclusive decisions, newest KEEP per project."""
    prefix = POSTMERGE_EVAL_PREFIX + project["id"] + ":"
    runtime.store.put_setting(prefix + key, {"key": key, "head": head, "run": origin or run["id"], "at": now,
                                             "evaluation": bounded_evaluation(result, now)})
    entries = []
    for row in runtime.store.query("SELECT key,value FROM settings WHERE key LIKE ?", (prefix + "%",)):
        if row["key"].startswith(prefix):
            try:
                stamp = json.loads(row["value"]).get("at")
            except (TypeError, ValueError, AttributeError):
                stamp = None
            entries.append((stamp if isinstance(stamp, (int, float)) else 0, row["key"]))
    for _, stale in sorted(entries)[:-POSTMERGE_EVAL_KEEP]:
        runtime.store.execute("DELETE FROM settings WHERE key=?", (stale,))


def parsed_result(run):
    """Decode a run result without letting one malformed historical row abort a scan."""
    raw = run["result"]
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        value = None
    if isinstance(value, dict):
        return value
    return {"restore_invalidation": {"original_result": raw, "reason": "malformed_historical_result"}}


def bounded_failures(evaluation):
    """至多 5 条失败检查，name 截 200 字符、输出截尾部 1200 字符（沿用调查任务的既有裁法）。"""
    checks = evaluation.get("checks") if isinstance(evaluation, dict) else None
    if isinstance(checks, list):
        # 复用的既有摘要保持结构，但仍逐条裁剪，避免历史行把无界数据带回来。
        return [{"group": str(row.get("group", ""))[:200], "name": str(row.get("name", ""))[:200],
                 "output": str(row.get("output", ""))[:1200]} for row in checks[:5] if isinstance(row, dict)]
    if not isinstance(checks, dict):
        return []
    failures = []
    for label, rows in checks.items():
        if not isinstance(rows, list):
            continue
        for check in rows:
            if isinstance(check, dict) and not check.get("passed"):
                failures.append({"group": str(label)[:200], "name": str(check.get("name", ""))[:200],
                                 "output": (str(check.get("stderr", "")) + str(check.get("stdout", "")))[-1200:]})
                if len(failures) == 5:
                    return failures
    return failures


def inline_evaluation(result, report=""):
    """runs.result 只保留有界摘要；完整报告留在 evaluator 已写好的 report.json。"""
    bounded = {"decision": result.get("decision") if isinstance(result, dict) else None,
               "checks": bounded_failures(result)}
    reason = result.get("reason") if isinstance(result, dict) else None
    if isinstance(reason, str) and reason:
        # 提前拒绝（无检查、变更证据不可用）没有失败行，结论理由必须留在行内。
        bounded["reason"] = reason[:2000]
    if isinstance(result, dict) and isinstance(result.get("changed_files_available"), bool):
        bounded["changed_files_available"] = result["changed_files_available"]
    previous = result.get("report") if isinstance(result, dict) else None
    path = previous if isinstance(previous, str) and previous else report
    if path:
        bounded["report"] = path
    return bounded


def bounded_record(record):
    """历史行内联的完整评估裁成有界摘要，避免在 previous 链里再复制一份。"""
    if not isinstance(record, dict):
        return {}
    bounded = dict(record)
    evaluation = bounded.get("evaluation")
    if isinstance(evaluation, dict) and isinstance(evaluation.get("checks"), dict):
        bounded["evaluation"] = inline_evaluation(evaluation)
    investigation = bounded.get("investigation_report")
    if isinstance(investigation, dict):
        bounded["investigation_report"] = bounded_record(investigation)
    return bounded


def artifact_evaluation(runtime, run, record):
    """读取摘要指向的完整评估报告；工件缺失时返回 None，由调用方退回有界摘要。"""
    from .storage_tools import run_artifact_path
    evaluation = record.get("evaluation") if isinstance(record, dict) else None
    relative = None
    if isinstance(evaluation, dict) and isinstance(evaluation.get("report"), str):
        relative = evaluation["report"]
    elif isinstance(record, dict) and isinstance(record.get("report"), str):
        relative = record["report"]
    if not relative:
        return None
    try:
        value = json.loads(run_artifact_path(runtime.store, run, relative).read_text(encoding="utf-8"))
    except (ValueError, OSError, RuntimeError, TypeError):
        return None
    return value if isinstance(value, dict) else None


# 合并后验证抛异常时的退避与上限：sandbox、磁盘、git 或评估器故障会持续存在，
# 每个调度周期重做一次快照（git init + depth-1 fetch + checkout）与整份固定检查
# 只会挤占新任务的资源并刷满 events。首次失败 5 分钟后重试，逐次翻倍到 1 小时
# 封顶；24 次后收敛为 insufficient_evidence 并交人工，不再占用验证资源。
FEEDBACK_ATTEMPT_LIMIT = 24
FEEDBACK_RETRY_INITIAL = 300
FEEDBACK_RETRY_MAX = 3600


def _feedback_retry_delay(attempts):
    return _retry_delay(FEEDBACK_RETRY_INITIAL, FEEDBACK_RETRY_MAX, attempts)


def _feedback_attempts(outcome):
    attempts = outcome.get("feedback_attempts")
    return attempts if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 0 else 0


def _feedback_retry_due(outcome, now):
    """异常后的重试按尝试次数退避；成功与工件缺失路径会清零计数。"""
    attempts = _feedback_attempts(outcome)
    last = outcome.get("feedback_attempt_at")
    if not attempts or not isinstance(last, (int, float)):
        return True
    return now - last >= _feedback_retry_delay(attempts)


def _feedback_exhausted(outcome):
    return _feedback_attempts(outcome) >= FEEDBACK_ATTEMPT_LIMIT


def _clear_feedback_attempt(outcome):
    """已得出结果的轮询不再退避；下一次到期按常规反馈周期执行。"""
    outcome.pop("feedback_attempts", None)
    outcome.pop("feedback_attempt_at", None)


def _record_feedback_attempt(runtime, run, outcome, now):
    """进入快照与固定检查之前落盘尝试，进程在验证中途消失也计入退避。"""
    outcome["feedback_attempts"] = _feedback_attempts(outcome) + 1
    outcome["feedback_attempt_at"] = now
    _persist_result(runtime.store, run, outcome)


def _abandon_feedback(runtime, project, run, outcome, now):
    """收敛持续失败的合并后验证，只写一条终态事件并停止重试。"""
    reason = ("Post-merge verification failed %s consecutive attempts without completing; snapshot or "
              "fixed-check execution keeps raising. Restore the sandbox, git and artifact state, then "
              "run fresh verification before release/deploy." % _feedback_attempts(outcome))
    previous = outcome.get("feedback")
    if not isinstance(previous, dict):
        previous = {}
    outcome["feedback"] = {"state": "insufficient_evidence", "reason": reason, "checked_at": now,
                           "previous": previous}
    # 终态：保留期与调度不再认为该运行仍在监控，证据保留在 previous 层。
    outcome["monitoring_completed"] = True
    _persist_result(runtime.store, run, outcome)
    runtime.store.event("postmerge_verification_abandoned", reason, project["id"], run["id"])


def feedback(runtime, project, run, outcome, config, now, cancel=None, shared=None):
    if not monitoring_due(outcome, config, now, _last_poll(runtime.store, run, outcome)):
        return
    from .storage_tools import pending_investigation
    if pending_investigation(outcome.get("feedback", {})) is not None:
        investigate(runtime, project, run, outcome)
        if not monitoring_due(outcome, config, now, _last_poll(runtime.store, run, outcome)):
            return
    # Expiration ends monitoring even when its local artifacts were not restored.
    # Pending investigations above must finish (or remain retryable) before completion.
    if now - outcome.get("merged_at", now) > config["limits"]["retention_days"] * 86400:
        outcome["monitoring_completed"] = True
        _persist_result(runtime.store, run, outcome)
        return
    # 尝试次数用尽：只收敛终态，不再进入快照与固定检查。
    if _feedback_exhausted(outcome):
        _abandon_feedback(runtime, project, run, outcome, now)
        return
    from .storage_tools import MISSING_ARTIFACTS, run_artifact_path, unavailable_feedback
    if now - _last_poll(runtime.store, run, outcome) < config["delivery"]["feedback_minutes"] * 60:
        return
    try:
        saved = json.loads(run["config"] or "{}")
    except (TypeError, ValueError):
        saved = {}
    if not isinstance(saved, dict):
        saved = {}

    def missing_artifacts():
        previous = bounded_record(outcome.get("feedback"))
        outcome["feedback_polled_at"] = now
        # 工件缺失是已分类的结果，按既有轮询周期处理，不占用异常退避的重试预算。
        _clear_feedback_attempt(outcome)
        if previous.get("state") != "insufficient_evidence" or previous.get("reason") != MISSING_ARTIFACTS:
            outcome["feedback"] = unavailable_feedback(previous)
            _persist_result(runtime.store, run, outcome)
            runtime.store.event("postmerge", MISSING_ARTIFACTS, project["id"], run["id"])
        else:
            # 同一结论仍要推进轮询时间戳，避免每个 tick 重新扫描工件。
            _persist_result(runtime.store, run, outcome)

    try:
        output_name = "feedback/" + str(time.time_ns()) + "-" + uid()
        directory = run_artifact_path(runtime.store, run, output_name)

        def output_path(name):
            target = run_artifact_path(runtime.store, run, output_name + "/" + name)
            if target != directory / name:
                raise ValueError(MISSING_ARTIFACTS)
            return target

        # Check actual destinations, including Git metadata and the evaluator report,
        # before any fetch or write. An old output tree must never be reused.
        for name in ("baseline", "baseline/.git/config", "current", "current/.git/config",
                     "evaluation", "evaluation/report.json"):
            output_path(name)
        if directory.exists():
            raise ValueError(MISSING_ARTIFACTS)
        if not run_artifact_path(runtime.store, run).is_dir():
            raise ValueError(MISSING_ARTIFACTS)
        acceptance_path = run_artifact_path(runtime.store, run, "acceptance.json")
        acceptance = json.loads(acceptance_path.read_text()) if acceptance_path.exists() else None
        if acceptance_path.exists():
            from .agent import SCHEMAS, object_schema, validate_output
            if not isinstance(acceptance, dict):
                raise ValueError(MISSING_ARTIFACTS)
            validate_output({key: acceptance.get(key) for key in ("hash", "criteria", "checks", "spec")},
                            object_schema({"hash": {"type": "string"},
                                           "criteria": {"type": "array", "items": {"type": "string"}},
                                           "checks": {"type": "array", "items": object_schema({
                                               "name": {"type": "string"}, "argv": {"type": "array", "items": {"type": "string"}},
                                               "cwd": {"type": "string"}})}, "spec": SCHEMAS["acceptance"]}))
        outcome_evaluation = outcome.get("evaluation")
        if not isinstance(outcome_evaluation, dict):
            outcome_evaluation = {}
        expected_acceptance = outcome_evaluation.get("acceptance_hash")
        if expected_acceptance and (not acceptance or acceptance.get("hash") != expected_acceptance):
            raise ValueError(MISSING_ARTIFACTS)
        seeds = run_artifact_path(runtime.store, run, "dependencies")
        saved_environment = saved.get("environment") if isinstance(saved.get("environment"), dict) else {}
        seed_paths = saved_environment.get("seed_paths")
        if not isinstance(seed_paths, list):
            seed_paths = []
        for relative in seed_paths:
            if not run_artifact_path(runtime.store, run, "dependencies/" + relative).is_dir():
                raise ValueError(MISSING_ARTIFACTS)
    except (ValueError, OSError, RuntimeError):
        missing_artifacts()
        return
    previous = outcome.get("feedback", {})
    if not isinstance(previous, dict):
        previous = {}
    merged_sha = outcome["merged_sha"]
    merge_record = previous.get("merge")
    # Every receipt needs an independent record for the commit release publishes,
    # including historical receipts that already recorded a later mainline head.
    # 'insufficient_evidence' is never settled: a check executable or artifact that
    # was unavailable at the first poll is usually transient, so the next due poll
    # re-evaluates the merge commit instead of freezing the run out of release.
    merge_current = (isinstance(merge_record, dict) and merge_record.get("sha") == merged_sha and
                     merge_record.get("state") in {"verified", "regressed"})
    if now - _last_poll(runtime.store, run, outcome) < config["delivery"]["feedback_minutes"] * 60:
        return
    try:
        identity = runtime.store.setting("run-baseline:" + run["id"])
        if not isinstance(identity, dict) or not identity.get("repository") or not identity.get("branch"):
            raise RuntimeError("Post-merge verification requires a sealed repository and target branch")
        pinned = merge(saved, {"github": {"repository": identity["repository"]},
                                "delivery": {"base_branch": identity["branch"]}})
        cached = shared.get((project["id"], identity["branch"])) if isinstance(shared, dict) else None
        if cached:
            source, head, branch = cached
        else:
            # 本轮首个监控观测触发一次真实 fetch，结果按目标分支供同 tick 其余监控
            # 复用；该读数只用于观测，密封目标仍以 run-baseline 身份键为准。
            source, head, branch = baseline(runtime, project, pinned)
            if isinstance(shared, dict):
                shared[(project["id"], branch)] = (source, head, branch)
        if branch != identity["branch"]:
            raise RuntimeError("Post-merge verification target differs from sealed delivery")
    except Exception:
        # 取远端或基线身份失败同样计入退避，避免每个调度周期重试一次网络 fetch。
        _record_feedback_attempt(runtime, run, outcome, now)
        raise
    if previous.get("head") == head and merge_current:
        # 只有心跳变化：写独立 settings 键，不重写整行 runs.result；
        # 若异常退避计数仍在，清除计数属于状态变化，需要落盘并推进轮询时间。
        if _feedback_attempts(outcome):
            outcome["feedback_polled_at"] = now
            _clear_feedback_attempt(outcome)
            _persist_result(runtime.store, run, outcome)
        else:
            runtime.store.put_setting("feedback-polled:" + run["id"], now)
        return
    # 先落盘再进入快照与固定检查：进程在验证中途消失也计入退避，
    # 避免每个调度周期重做整份验证。
    _record_feedback_attempt(runtime, run, outcome, now)
    try:
        # Fetching can take time; recheck destinations before exclusively creating output.
        for name in ("baseline", "baseline/.git/config", "current", "current/.git/config",
                     "evaluation", "evaluation/report.json",
                     "merge", "merge/baseline", "merge/baseline/.git/config",
                     "merge/current", "merge/current/.git/config",
                     "merge/evaluation", "merge/evaluation/report.json"):
            output_path(name)
        directory.parent.mkdir(exist_ok=True)
        directory.mkdir(mode=0o700)  # Exclusive: refuse collisions instead of overwriting evidence.
    except (ValueError, OSError, RuntimeError):
        missing_artifacts()
        return
    from .adapters import detect
    if acceptance:
        acceptance["change_kind"] = "preservation"
    checks = saved.get("checks")
    if not isinstance(checks, list):
        checks = None
    effective = pinned
    output_path("evaluation/report.json")
    # Post-merge verifications run the project's own fixed checks on committed
    # trees, so the baseline stage is safe to cache across polls and runs when
    # the host offers a cross-run execution identity (Docker). Non-Docker hosts
    # get a None identity and retain today's always-execute behavior.
    cache_scope = project["id"]
    cache_base = merged_sha
    reused = previous.get("evaluation") if previous.get("head") == head and isinstance(
        previous.get("evaluation"), dict) else None
    merge_result = None
    merge_origin = None
    key = None
    origin = None
    # Persisted reuse needs a resolved execution identity (Docker image ID plus
    # evaluator build); otherwise only same-tick sharing is trustworthy.
    execution_identity = postmerge_execution_identity(runtime, effective)
    persisted = execution_identity is not None
    # `None` means the run cannot prove which dependency bytes it restores.
    seed_identity = postmerge_seed_identity(runtime, run, effective)
    if not merge_current:
        if (head == merged_sha and reused is not None and
                reused.get("decision") in {"pass", "fail"}):
            # The existing receipt already evaluated this exact tree conclusively.
            merge_result = reused
        else:
            # Re-run the merge commit's own fixed checks. An earlier
            # 'insufficient_evidence' decision is deliberately not reused, so a
            # transient failure can be cleared by the next due poll. The same
            # commit has no diff and identical checks, so another run observing
            # it can share the conclusion instead of repeating the whole run.
            merge_key = (postmerge_evaluation_key(project["id"], "merge", merged_sha, checks, [], acceptance,
                                                  effective, baseline=merged_sha, execution=execution_identity,
                                                  seeds=seed_identity)
                         if checks and seed_identity is not None else None)
            merge_origin, merge_result = postmerge_reusable(runtime, project, merge_key, merged_sha, shared,
                                                            persisted=persisted)
            if merge_result is None:
                merge_root = "merge/" if head != merged_sha else ""
                merge_baseline = snapshot(source, output_path(merge_root + "baseline"), merged_sha)
                merge_candidate = snapshot(source, output_path(merge_root + "current"), merged_sha)
                if not checks:
                    checks = detect(merge_baseline)["checks"]
                if not merge_key and checks and seed_identity is not None:
                    merge_key = postmerge_evaluation_key(project["id"], "merge", merged_sha, checks, [],
                                                         acceptance, effective, baseline=merged_sha,
                                                         execution=execution_identity, seeds=seed_identity)
                merge_result = runtime.evaluator.evaluate(
                    merge_baseline, merge_candidate, checks, output_path(merge_root + "evaluation"),
                    effective, cancel=cancel, acceptance=acceptance, seeds=seeds, changed_files=[],
                    cache_scope=cache_scope, cache_base=cache_base)
                cache_postmerge_evaluation(runtime, project, merge_key, merged_sha, run, merge_result,
                                           None, shared, now, persisted=persisted)
        merge_record = {"sha": merged_sha,
                        "state": {"pass": "verified", "fail": "regressed"}.get(
                            merge_result["decision"], "insufficient_evidence"),
                        "checked_at": now, "decision": merge_result.get("decision")}
    if head == merged_sha:
        if merge_result is not None:
            result = merge_result
            origin = merge_origin
        else:
            baseline_tree = snapshot(source, output_path("baseline"), merged_sha)
            current_tree = snapshot(source, output_path("current"), head)
            if not checks:
                checks = detect(baseline_tree)["checks"]
            result = runtime.evaluator.evaluate(baseline_tree, current_tree, checks, output_path("evaluation"),
                                                effective, cancel=cancel, acceptance=acceptance, seeds=seeds,
                                                changed_files=[], cache_scope=cache_scope, cache_base=cache_base)
    elif reused is not None:
        result = reused
    else:
        # A clean snapshot has no working-tree diff, so compare the two committed SHAs
        # explicitly; otherwise changed tests/harness in the later mainline are hidden.
        try:
            committed = committed_changes(source, merged_sha, head)
        except (RuntimeError, OSError, ValueError):
            # Unreadable or non-repository history cannot prove which files changed.
            # Fall back to the evaluator's own diff instead of claiming an empty set,
            # which would let frozen regression evidence be reused.
            committed = None
        # 多个 merged run 观测同一主线 head：固定检查跑在同一棵 current 树上，但
        # harness 是各自的 baseline（merged_sha）冻结进候选的，所以只有 baseline、
        # 检查、变更路径集（决定 harness 冻结范围）、验收契约与可解析的执行环境完全
        # 一致时结论才可以复用；diff 不可用（None）的证据绝不共享。
        key = (postmerge_evaluation_key(project["id"], "main", head, checks, committed, acceptance, effective,
                                        baseline=merged_sha, execution=execution_identity, seeds=seed_identity)
               if checks and committed is not None and seed_identity is not None else None)
        origin, result = postmerge_reusable(runtime, project, key, head, shared, persisted=persisted)
        if result is None:
            baseline_tree = snapshot(source, output_path("baseline"), merged_sha)
            current_tree = snapshot(source, output_path("current"), head)
            if not checks:
                checks = detect(baseline_tree)["checks"]
            if not key and checks and committed is not None and seed_identity is not None:
                key = postmerge_evaluation_key(project["id"], "main", head, checks, committed, acceptance,
                                               effective, baseline=merged_sha, execution=execution_identity,
                                               seeds=seed_identity)
            result = runtime.evaluator.evaluate(baseline_tree, current_tree, checks, output_path("evaluation"),
                                                effective, cancel=cancel, acceptance=acceptance, seeds=seeds,
                                                changed_files=committed, cache_scope=cache_scope, cache_base=cache_base)
            cache_postmerge_evaluation(runtime, project, key, head, run, result, None, shared, now,
                                       persisted=persisted)
    outcome["feedback_polled_at"] = now
    # 本轮验证已给出结论（含 insufficient_evidence）：退出异常退避，
    # 下一次到期轮询重新走常规反馈周期。
    _clear_feedback_attempt(outcome)
    state = {"pass": "verified", "fail": "regressed"}.get(result["decision"], "insufficient_evidence")
    # 完整报告已由 evaluator 写进 run 工件；本 run 复用既有结论时没有新报告，
    # 不能伪造指向本 run 的链接。行内只保留 decision 与有界失败摘要。
    report_path = "" if origin is not None or result is reused else output_name + "/evaluation/report.json"
    attribution = (previous["attribution"] if result is reused and isinstance(previous.get("attribution"), dict)
                   else failure_attribution(merged_sha, head, result))
    outcome["feedback"] = {"state": state, "head": head, "checked_at": now,
                           "evaluation": inline_evaluation(result, report_path),
                           "attribution": attribution,
                           "observation_policy": {"interval_seconds": config["delivery"]["feedback_minutes"] * 60,
                                                  "deadline": outcome["merged_at"] + config["limits"]["retention_days"] * 86400
                                                  if isinstance(outcome.get("merged_at"), (int, float)) else None}}
    if origin:
        outcome["feedback"]["reused_from"] = origin
        reuse_count = 1 + (shared.get(("postmerge-reused", project["id"]), 0) if isinstance(shared, dict) else 0)
        if isinstance(shared, dict):
            shared[("postmerge-reused", project["id"])] = reuse_count
        runtime.store.event("postmerge", "Post-merge verification reused run " + str(origin) +
                            " evaluation (reused this tick: " + str(reuse_count) + ")", project["id"], run["id"])
    if merge_record is not None:
        outcome["feedback"]["merge"] = merge_record
    if result["decision"] == "fail" and (previous.get("state") != "regressed" or previous.get("head") != head):
        outcome["feedback"]["investigation_pending"] = True
    # A later mainline failure cannot be attributed to the delivered SHA.
    merge_state = merge_record.get("state") if merge_record else state if head == merged_sha else None
    _persist_result(runtime.store, run, outcome, merge_regressed=merge_state == "regressed")
    if merge_state in ("verified", "regressed"):
        observe_terminal(runtime.store, project["id"], run["id"],
                         "verified" if merge_state == "verified" else "verification_failed")
    runtime.store.event("postmerge", "Post-merge verification: " + outcome["feedback"]["state"], project["id"], run["id"])
    if outcome["feedback"].get("investigation_pending"):
        investigate(runtime, project, run, outcome)


def investigate(runtime, project, run, outcome):
    from .storage_tools import pending_investigation
    feedback_status = outcome.get("feedback")
    if not isinstance(feedback_status, dict):
        feedback_status = {}
        outcome["feedback"] = feedback_status
    report = pending_investigation(feedback_status)
    if report is None:
        return
    evaluation = report.get("evaluation")
    if not isinstance(evaluation, dict):
        evaluation = {}
    if not isinstance(evaluation.get("checks"), dict):
        # 新行只带决策与有界摘要，完整报告在 evaluator 已写好的 report.json 里；
        # 工件缺失或历史行内联完整报告时退回行内摘要，调查任务仍可创建。
        evaluation = artifact_evaluation(runtime, run, report) or evaluation
    failures = bounded_failures(evaluation)
    report_head = report.get("head")
    if not isinstance(report_head, str):
        report_head = "unknown"
    # 调查对象是主线 head 本身：同 head 的第二个 run（含复用结论者）只挂到既有任务，
    # 不再为每个 run 各建一份重复调查；无法确认 head 的报告仍按 run 隔离。
    subject = report_head if report_head != "unknown" else run["id"]
    body = "Investigate observed post-merge mainline failure while monitoring run " + run["id"] + ". "
    body += "This does not prove a regression caused by the candidate. Attribution: " + encode(report.get("attribution", {"scope": "unknown"})) + ". "
    body += "Reproduce and assess value before changing code. Mainline: " + report_head + ". "
    body += "Full evidence is retained in the run's feedback report. Bounded excerpts: " + encode(failures)
    task = runtime.store.add_task(project["id"], "goal", "postmerge:" + project["id"] + ":" + subject,
                                  "Investigate verified post-merge regression", body,
                                  evidence=[{"run": run["id"], "head": report_head, "checks": failures}], priority=100)
    report["investigation_pending"] = False
    report["investigation_task"] = task
    feedback_status.update(investigation_pending=False, investigation_task=task)
    _persist_result(runtime.store, run, outcome)
    runtime.wake.set()
