"""Bounded Issue synchronization with a durable, project-scoped continuation."""
import datetime
import difflib
import heapq
import json
import logging
import math
import re
import time

from .store import encode, issue_snapshot_pending, record_issue_sync_corrupt


ISSUE_COMMENT_TTL = 300
ISSUE_COMMENT_LIMIT = 20
ISSUE_COMMENT_PAGE_SIZE = 100
ISSUE_COMMENT_BODY_LIMIT = 4000
ISSUE_COMMENT_FALLBACK_PAGES = 25
ISSUE_SYNC_MAX_PAGES = 10
ISSUE_SYNC_SECONDS = 20
# pending 暂存行的确定性失败重试上限：语义损坏但形状合法的行每周期 replay
# 必然再失败，超上限后移出 pending 并记 issue_sync_quarantined，不再让
# failures 汇总把整个 sync（含 prs:/ci: 刷新与 summary 事件）永久 wedge。
ISSUE_SYNC_PENDING_MAX_ATTEMPTS = 3
ISSUE_SYNC_QUARANTINE_RETRY_LIMIT = 10
# 只有这些状态的任务还会消费暂存的 Issue 快照；其余状态（已交付、评审中、
# 已终止）写入 pending 只会让重放扫描永不收敛。
HOLDABLE_STATES = ("queued", "planning", "executing", "evaluating", "awaiting_approval",
                   "deferred", "blocked", "waiting_budget", "failed", "interrupted",
                   "insufficient_evidence", "rejected", "obsolete", "cancelled", "expired")
# 取消或中断的任务要等用户明确重试才会再次消费快照，不能自动重放扫描。
REPLAYABLE_STATES = tuple(state for state in HOLDABLE_STATES if state not in ("cancelled", "interrupted"))


def _github_response(text):
    """Split ``gh api --include`` headers from its JSON body."""
    value = text or ""
    headers = {}
    status = None
    if value.lstrip().startswith("HTTP/"):
        head, separator, body = value.partition("\n\n")
        if not separator:
            head, separator, body = value.partition("\r\n\r\n")
        match = re.match(r"HTTP/\S+\s+(\d+)", head)
        status = int(match.group(1)) if match else None
        for line in head.replace("\r\n", "\n").splitlines()[1:]:
            if ":" in line:
                key, item = line.split(":", 1)
                headers[key.strip().lower()] = item.strip()
        value = body
    return value, headers, status


def _link_page(headers):
    match = re.search(r"[?&]page=(\d+)[^>]*>;\s*rel=\"last\"", headers.get("link", ""), re.I)
    return int(match.group(1)) if match else None


def issue_comment_context(runtime, project, task, config, checked=None, cancel=None):
    """Load a bounded, cached window of untrusted comments for an Issue task."""
    if task.get("source") != "issue":
        return {"status": "not_issue", "comments": [], "complete": True, "pages_complete": True,
                "omitted_count": 0, "warning": None, "failure_code": None, "updated_at": None, "fetched_at": None}
    try:
        evidence = json.loads(task.get("evidence") or "[]")
    except (TypeError, ValueError):
        evidence = []
    issue_evidence = next((item for item in evidence if item.get("number") is not None), {})
    number = issue_evidence.get("number")
    repo = config.get("github", {}).get("repository", "")
    if not isinstance(number, int) or number < 1 or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or ""):
        return {"status": "unavailable", "comments": [], "complete": False,
                "failure_code": "invalid_issue_reference",
                "pages_complete": False, "omitted_count": None, "updated_at": None, "fetched_at": None,
                "warning": "Issue comment context is unavailable because the Issue reference or repository is invalid."}
    if checked is None:
        from .process import checked as run_checked
        checked = run_checked

    store = runtime.store
    key = "issue-comments:" + project["id"] + ":" + str(number)
    now = time.time()
    cached = store.setting(key, {})
    if (cached.get("repository") != repo or
            cached.get("issue_updated_at") != issue_evidence.get("updated")):
        cached = {}
    if cached and now - cached.get("checked_at", 0) < ISSUE_COMMENT_TTL:
        return _issue_comment_response(cached, "cached" if cached.get("status") != "unavailable" else "unavailable")

    cursor = cached.get("cursor")
    comments = {str(item["id"]): item for item in cached.get("comments", []) if item.get("id") is not None}
    total_seen = cached.get("total_seen", 0 if cursor is None else None)
    max_comment_id = cached.get("max_comment_id", 0)
    cached_ids = set(comments)
    scan_started = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    watermark = (scan_started - datetime.timedelta(seconds=1)).isoformat(timespec="seconds").replace("+00:00", "Z")
    any_truncated = False
    fetched_comments = {}

    def fetch(page, etag=None):
        args = ["gh", "api", "--include", "--method", "GET",
                "repos/" + repo + "/issues/" + str(number) + "/comments",
                "-f", "per_page=" + str(ISSUE_COMMENT_PAGE_SIZE), "-f", "page=" + str(page)]
        if cursor:
            args += ["-f", "since=" + cursor]
        if etag:
            args += ["-H", "If-None-Match: " + etag]
        body, headers, status = _github_response(checked(args, timeout=60))
        if status == 304:
            return None, headers, status
        rows = json.loads(body)
        if not isinstance(rows, list):
            raise ValueError("Unexpected GitHub Issue comment response")
        return rows, headers, status

    def consume(rows):
        nonlocal any_truncated, max_comment_id
        for row in rows:
            if not isinstance(row, dict) or row.get("id") is None or not isinstance(row.get("body"), str):
                raise ValueError("Unexpected GitHub Issue comment response")
            truncated = len(row["body"]) > ISSUE_COMMENT_BODY_LIMIT
            any_truncated = any_truncated or truncated
            comment = {"id": row["id"], "author": str((row.get("user") or {}).get("login", ""))[:100],
                       "body": row["body"][:ISSUE_COMMENT_BODY_LIMIT], "truncated": truncated,
                       "created_at": row.get("created_at", ""), "updated_at": row.get("updated_at", ""),
                       "url": row.get("html_url", "")}
            max_comment_id = max(max_comment_id, int(comment["id"]) if str(comment["id"]).isdigit() else 0)
            fetched_comments[str(comment["id"])] = comment

    try:
        if cancel and cancel():
            from .process import Cancelled
            raise Cancelled("Issue comment retrieval cancelled")
        etag = cached.get("etag") if cached.get("etag_cursor") == cursor else None
        first_rows, first_headers, status = fetch(1, etag)
        if status == 304 and cached:
            refreshed = {**cached, "checked_at": now, "status": "loaded"}
            store.put_setting(key, refreshed)
            return _issue_comment_response(refreshed, "cached")
        if first_rows is None:
            raise ValueError("Unexpected GitHub Issue comment response")
        last_page = _link_page(first_headers)
        observed_total = None
        pages_complete = False
        if cursor:
            # Incremental responses contain only changed comments and remain
            # ordered by creation. Read every changed page so an old comment
            # edited during this interval cannot be skipped.
            rows = first_rows
            page = 1
            consume(rows)
            while len(rows) >= ISSUE_COMMENT_PAGE_SIZE and page < ISSUE_COMMENT_FALLBACK_PAGES:
                page += 1
                if cancel and cancel():
                    from .process import Cancelled
                    raise Cancelled("Issue comment retrieval cancelled")
                rows, _, _ = fetch(page)
                if rows is None:
                    break
                consume(rows)
            pages_complete = len(rows) < ISSUE_COMMENT_PAGE_SIZE
        elif last_page and last_page > 1:
            # REST comments are oldest-first. The Link header gives the newest
            # page directly, so only the final one or two pages are needed.
            newest, _, _ = fetch(last_page)
            if newest is None:
                raise ValueError("Unexpected GitHub Issue comment response")
            consume(newest)
            observed_total = (last_page - 1) * ISSUE_COMMENT_PAGE_SIZE + len(newest)
            page = last_page - 1
            while len(fetched_comments) < ISSUE_COMMENT_LIMIT and page >= 1:
                if cancel and cancel():
                    from .process import Cancelled
                    raise Cancelled("Issue comment retrieval cancelled")
                rows, _, _ = fetch(page)
                if rows is None:
                    break
                consume(rows)
                if not rows:
                    break
                page -= 1
            pages_complete = True
        elif last_page == 1 or len(first_rows) < ISSUE_COMMENT_PAGE_SIZE:
            consume(first_rows)
            observed_total = len(first_rows)
            pages_complete = True
        else:
            # Servers or test doubles may omit Link. Preserve correctness with a
            # bounded fallback rather than an unbounded historical scan.
            page = 1
            rows = first_rows
            while True:
                consume(rows)
                if len(rows) < ISSUE_COMMENT_PAGE_SIZE or page >= ISSUE_COMMENT_FALLBACK_PAGES:
                    pages_complete = len(rows) < ISSUE_COMMENT_PAGE_SIZE
                    break
                page += 1
                if cancel and cancel():
                    from .process import Cancelled
                    raise Cancelled("Issue comment retrieval cancelled")
                rows, _, _ = fetch(page)
                if rows is None:
                    break
            if pages_complete:
                observed_total = len(fetched_comments)

        comments.update(fetched_comments)
        sort_field = "updated_at" if cursor else "created_at"
        comments = dict(sorted(comments.items(), key=lambda pair: (
            pair[1].get(sort_field, ""), int(pair[0]) if str(pair[0]).isdigit() else 0, str(pair[0])), reverse=True)[:ISSUE_COMMENT_LIMIT])
        retained = list(comments.values())
        authoritative = issue_evidence.get("comments")
        if isinstance(authoritative, int) and authoritative >= 0:
            # 快照计数只用于省略统计；同步之后新增的评论比快照更新，绝不按旧计数裁剪刚取回的内容。
            total_seen = max(authoritative, len(retained))
        elif cursor is None or not isinstance(total_seen, int):
            total_seen = observed_total
        else:
            new_ids = set(fetched_comments) - cached_ids
            total_seen = max(total_seen + len(new_ids), len(retained))
        # Keep the request watermark stable across empty incremental scans so a
        # conditional ETag can turn the next TTL refresh into a 304.
        next_cursor = cursor or watermark
        if fetched_comments:
            next_cursor = max(cursor or "", watermark)
        complete = pages_complete and total_seen is not None and total_seen <= ISSUE_COMMENT_LIMIT and not any_truncated
        warnings = []
        if not pages_complete:
            warnings.append("Comment retrieval did not finish; the latest comments may be incomplete.")
        if total_seen is None or total_seen > ISSUE_COMMENT_LIMIT:
            warnings.append("Only the 20 most recent comments are included; older Issue comments are omitted.")
        if any_truncated or any(item.get("truncated") for item in retained):
            warnings.append("One or more comments were truncated at 4,000 characters.")
            complete = False
        warning = " ".join(warnings) or None
        entry = {"repository": repo, "cursor": next_cursor, "comments": retained, "total_seen": total_seen,
                 "max_comment_id": max_comment_id, "complete": complete, "pages_complete": pages_complete, "warning": warning,
                 "issue_updated_at": issue_evidence.get("updated"), "status": "loaded", "checked_at": now,
                 "last_success_at": now, "etag": first_headers.get("etag"), "etag_cursor": cursor}
        store.put_setting(key, entry)
        return _issue_comment_response(entry, "loaded")
    except Exception as exc:
        from .process import Cancelled
        if isinstance(exc, Cancelled):
            raise
        if cached and ("HTTP 304" in str(exc) or "Not Modified" in str(exc)):
            refreshed = {**cached, "checked_at": now, "status": "loaded"}
            store.put_setting(key, refreshed)
            return _issue_comment_response(refreshed, "cached")
        status = "permission_denied" if "HTTP 403" in str(exc) else "authentication_required" if "HTTP 401" in str(exc) else "unavailable"
        warning = {"permission_denied": "GitHub denied access to Issue comments; comment context is missing.",
                   "authentication_required": "GitHub authentication is required to read Issue comments; comment context is missing.",
                   "unavailable": "Issue comments could not be read completely; comment context may be incomplete."}[status]
        entry = {**cached, "repository": repo, "issue_updated_at": issue_evidence.get("updated"),
                 "checked_at": now, "status": "unavailable", "warning": warning,
                 "complete": False, "failure_code": status}
        store.put_setting(key, entry)
        return _issue_comment_response(entry, "unavailable")


def _issue_comment_response(entry, status):
    return {"status": status, "comments": entry.get("comments", []), "complete": bool(entry.get("complete", False)),
            "pages_complete": bool(entry.get("pages_complete", False)), "omitted_count":
            max(0, entry["total_seen"] - len(entry.get("comments", []))) if isinstance(entry.get("total_seen"), int) else None,
            "warning": entry.get("warning"), "failure_code": entry.get("failure_code"), "updated_at": entry.get("cursor"),
            "fetched_at": entry.get("last_success_at")}


def issue_requirements(db, task):
    """Separate imported text from durable local additions, including legacy revisions."""
    try:
        evidence = json.loads(task["evidence"] or "[]")
    except (TypeError, ValueError):
        evidence = []
    first = evidence[0] if isinstance(evidence, list) and evidence and isinstance(evidence[0], dict) else {}
    saved = first.get("requirements")
    if (isinstance(saved, dict) and isinstance(saved.get("upstream_body"), str) and
            isinstance(saved.get("local_supplements"), list) and
            all(isinstance(item, str) for item in saved["local_supplements"])):
        return saved
    revisions = db.execute("SELECT previous_body,supplement FROM task_revisions WHERE task=? ORDER BY id",
                           (task["id"],)).fetchall()
    upstream = task["body"]
    # Match complete historical append operations, never substrings in upstream
    # prose. Earlier additions may already have been lost by legacy sync.
    for revision in reversed(revisions):
        if upstream == revision["previous_body"] + "\n\n" + revision["supplement"]:
            upstream = revision["previous_body"]
    return {"upstream_body": upstream, "local_supplements": [row["supplement"] for row in revisions]}


class IssueRequirementsTooLong(ValueError):
    """A snapshot cannot be composed without dropping requirements."""


def issue_requirements_body(requirements):
    body = "\n\n".join([requirements["upstream_body"], *requirements["local_supplements"]])
    if len(body) > 30000:
        # Leave the previous task snapshot intact rather than truncate either
        # upstream requirements or user additions.
        raise IssueRequirementsTooLong("Combined requirements exceed 30000 characters")
    return body


def _diff_audit(db, project, run, task_id, prior, row):
    """Emit the requirement diff event inside the same transaction that wrote the task.

    审计与任务行同事务落库：中途失败时两者一起回滚，不会留下没有审计记录的静默改写，
    也不会留下指向旧内容的审计记录。来源时间与原文保留在 before/after/source 中。
    """
    if not prior or (prior["title"], prior["body"]) == (row["title"], row["body"]):
        return False
    try:
        evidence = json.loads(row["evidence"])
    except (TypeError, ValueError):
        evidence = []
    source = evidence[0] if evidence and isinstance(evidence[0], dict) else {}
    db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
               (project, run, "issue_requirements_diff", "Synchronized Issue requirements changed",
                encode({"task": task_id,
                        "before": {key: prior[key] for key in ("title", "body", "evidence")},
                        "after": {key: row[key] for key in ("title", "body", "evidence")},
                        "source": {key: source.get(key) for key in ("number", "url", "updated")},
                        "observed_at": time.time(), "authority": "untrusted_task_data",
                        "diff": "\n".join(difflib.unified_diff(prior["body"].splitlines(), row["body"].splitlines(),
                                                               fromfile="previous", tofile="synchronized", lineterm=""))}),
                time.time()))
    return True


def label_names(issue):
    """Tolerate every label shape observed from the API or a broken cache."""
    labels = issue["labels"]
    if not isinstance(labels, list):
        return set()
    return {name for name in (label.get("name") if isinstance(label, dict) else label
                              for label in labels) if isinstance(name, str) and name}


def _issue_task(db, project, repository, number):
    """Adopt a legacy key only when its evidence proves the repository identity."""
    key = "issue:" + repository.lower() + ":" + str(number)
    existing = db.execute("SELECT * FROM tasks WHERE project=? AND fingerprint=?",
                          (project, key)).fetchone()
    if existing:
        return key, dict(existing)
    legacy = db.execute("SELECT * FROM tasks WHERE project=? AND source='issue' AND fingerprint=?",
                        (project, "issue:" + str(number))).fetchone()
    if legacy:
        try:
            evidence = json.loads(legacy["evidence"])
        except (TypeError, ValueError):
            evidence = []
        expected = "https://github.com/" + repository.lower() + "/issues/" + str(number)
        if (isinstance(evidence, list) and evidence and isinstance(evidence[0], dict) and
                evidence[0].get("number") == number and
                str(evidence[0].get("url", "")).lower().rstrip("/") == expected):
            # Only the lookup key changes; runs, decisions and user actions keep their task ID.
            db.execute("UPDATE tasks SET fingerprint=? WHERE id=?", (key, legacy["id"]))
            return key, {**dict(legacy), "fingerprint": key}
    return key, None


def sync(runtime, project, config, checked, cancel=None, run_id=None):
    repo = config["github"]["repository"]
    if not repo:
        raise ValueError("No GitHub repository configured")
    store = runtime.store
    key = "issue-sync:" + project["id"]
    progress = store.setting(key, {})
    if not isinstance(progress, dict):
        store.event("issue_sync_progress_repaired", "Issue sync progress was not an object; restarting scan",
                    project["id"], run_id)
        progress = {}
    from .config import fingerprint
    policy = fingerprint({"labels": config["github"]["labels"], "exclude": config["github"]["exclude_labels"]})
    if progress.get("repository") != repo or progress.get("policy") != policy:
        same_repo = progress.get("repository") == repo
        progress = {"repository": repo, "policy": policy,
                    "pending": progress.get("pending", {}) if same_repo else {},
                    "quarantined": progress.get("quarantined", {}) if same_repo else {}}
    since, started_at, page = progress.get("since"), progress.get("started"), progress.get("page")
    if (since is not None and not isinstance(since, str)) or (started_at and
            (not isinstance(started_at, str) or type(page) is not int or page < 1)):
        store.event("issue_sync_progress_repaired", "Issue sync cursor was invalid; restarting scan",
                    project["id"], run_id)
        for field in ("since", "started", "page"):
            progress.pop(field, None)
    if not progress.get("started"):
        progress.update(started=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), page=1)
    changed, complete = 0, False
    seen = set()
    pending = progress.get("pending", {})
    if not isinstance(pending, dict):
        # 历史/损坏进度里 pending 可能是 list 等形状；.values() 会直接 AttributeError
        # 穿透出 sync()。重置为空并留证据，本周期远端读取照常进行。
        store.event("issue_sync_progress_repaired",
                    "Issue sync progress held a malformed pending map; it was reset",
                    project["id"], run_id, data={"pending_type": type(pending).__name__})
        pending = {}
    quarantined = progress.get("quarantined", {})
    if not isinstance(quarantined, dict):
        quarantined = {}
    prior_failures = progress.get("failures", 0)
    failures = []
    # 本轮为防止并发授权而预先密封的 Issue；它们不是上一周期遗留的快照，
    # 不能用来抑制本次的变更事件。
    sealed_now = set()

    def note_failure(issue, exc):
        """Record one skipped Issue without masking the original error."""
        number = issue.get("number") if isinstance(issue, dict) else None
        try:
            store.event("issue_sync_error",
                        "Issue sync skipped a row; its writes were rolled back: " + str(exc)[:400],
                        project["id"], run_id, data={"issue": number})
        except Exception:
            logging.getLogger(__name__).exception("Failed to record issue sync failure for %s", number)
        failures.append(exc)

    quarantine_rows = {}
    newly_quarantined = set()

    def revision(entry):
        return entry.get("updated_at") if isinstance(entry, dict) else entry

    def older_revision(updated, reference):
        if not isinstance(updated, str) or not isinstance(reference, str):
            return False
        try:
            updated, reference = (datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
                                  for value in (updated, reference))
            return updated < reference
        except (TypeError, ValueError):
            return False

    def persist_replay(quarantine_event=None):
        progress.update(pending=pending, quarantined=quarantined)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, encode(progress)))
            if quarantine_event:
                message, data = quarantine_event
                db.execute("INSERT INTO events(project,run,kind,message,data,created) VALUES (?,?,?,?,?,?)",
                           (project["id"], run_id, "issue_sync_quarantined", message, encode(data), time.time()))

    def hold_failed(issue):
        """Stash a failed remote row in pending so the next cycle retries it."""
        try:
            _hold_failed(issue)
        except Exception:
            # 暂存只是重试优化；任何畸形行都不得中断整页同步。
            logging.getLogger(__name__).exception("Failed to hold a malformed Issue snapshot")

    def snapshot_of(issue):
        fields = ("number", "updated_at", "html_url", "state", "labels", "comments")
        entry = {field: issue[field] for field in fields if field in issue}
        for field, limit in (("title", 300), ("body", 30000)):
            if field in issue:
                entry[field] = str(issue[field] or "")[:limit]
        return entry

    def _hold_failed(issue):
        if not isinstance(issue, dict):
            return
        try:
            number = str(int(issue["number"]))
        except (TypeError, ValueError, KeyError):
            return
        required = ("number", "updated_at", "html_url", "state", "labels", "title", "body")
        if number not in quarantined and any(field not in issue for field in required):
            seal(number, issue)
            return
        # Keep a replacement for a quarantined revision sealed even if it is
        # incomplete. Falling back to the older snapshot would lose the update.
        entry = snapshot_of(issue)
        # 远端每次刷新都会重投同一条失败行：保留既有 attempts，否则确定性坏行
        # 的计数永远被覆写回 0、到不了隔离上限，sync 仍会被永久 wedge。
        previous = pending.get(number)
        attempts = 0
        if isinstance(previous, dict) and previous.get("updated_at") == issue.get("updated_at"):
            existing = previous.get("attempts", 0)
            attempts = existing if isinstance(existing, int) and existing >= 0 else 0
        entry["attempts"] = attempts
        pending[number] = entry
        # Publish a replacement and retire the older quarantine in the same write.
        # A failed replacement must never permit the older snapshot to replay.
        retired = quarantined.pop(number, None)
        try:
            persist_replay()
        except Exception:
            if retired is not None:
                quarantined[number] = retired
            raise
        sealed_now.add(number)
        seal(number, issue)

    def seal(number, issue):
        """Block candidate authorization while a newer upstream revision is unapplied."""
        corrupt = False
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            task = db.execute("SELECT * FROM tasks WHERE project=? AND fingerprint IN (?,?) ORDER BY fingerprint DESC",
                              (project["id"], "issue:" + repo.lower() + ":" + number, "issue:" + number)).fetchone()
            pending = task and issue_snapshot_pending(db, project["id"], task["id"])
            if pending:
                corrupt = pending == "corrupt"
                active = db.execute("SELECT id FROM runs WHERE task=? AND ended IS NULL", (task["id"],)).fetchone()
                if active:
                    try:
                        evidence = json.loads(task["evidence"])
                        updated = evidence[0].get("updated")
                    except (TypeError, ValueError, IndexError, KeyError, AttributeError):
                        updated = None
                    try:
                        labels = label_names(issue)
                        allowed = not set(config["github"]["exclude_labels"]) & labels and (
                            not config["github"]["labels"] or set(config["github"]["labels"]) <= labels)
                        changed = (updated != issue.get("updated_at")
                                   or str(issue.get("state", "")).lower() != "open" or not allowed)
                    except (TypeError, AttributeError):
                        changed = True
                    if changed:
                        db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)",
                                   ("issue-revision-pending:" + active["id"], encode({"task": task["id"]})))
        # 损坏诊断走独立连接、在 seal 自身事务之外：与 claim/_deliver 同一保障，
        # 本事务若因并发失败回滚也不丢证据；节流仍在 record 内判定。
        if corrupt:
            try:
                record_issue_sync_corrupt(store, project["id"])
            except Exception:
                logging.getLogger(__name__).exception(
                    "Failed to record corrupt issue sync progress for %s", project["id"])

    def apply(issue):
        nonlocal changed
        if "pull_request" in issue:
            return
        number = int(issue["number"])
        seen.add(number)
        # Serialize the snapshot read and write with revise_task and run claims.
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            task_key, existing = _issue_task(db, project["id"], repo, number)
            if existing:
                prior = dict(existing)
                if apply_existing(issue, existing, db):
                    row = db.execute("SELECT id,title,body,evidence FROM tasks WHERE id=?",
                                     (existing["id"],)).fetchone()
                    _diff_audit(db, project["id"], run_id, existing["id"], prior, dict(row))
                    changed += 1
                progress["pending"] = pending
                db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, encode(progress)))
                if str(number) in pending:
                    active = db.execute("SELECT id FROM runs WHERE task=? AND ended IS NULL", (existing["id"],)).fetchone()
                    if active:
                        db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)",
                                   ("issue-revision-pending:" + active["id"], encode({"task": existing["id"]})))
                return
        labels = label_names(issue)
        allowed = not set(config["github"]["exclude_labels"]) & labels and (
            not config["github"]["labels"] or set(config["github"]["labels"]) <= labels)
        if issue["state"].lower() == "open" and allowed:
            evidence = [{"number": number, "url": issue["html_url"], "updated": issue["updated_at"],
                         "state": issue["state"], "comments": int(issue.get("comments") or 0)}]
            store.add_task(project["id"], "issue", task_key, issue["title"], issue["body"] or "", evidence, priority=60)
            pending.pop(str(number), None)
            changed += 1
        else:
            pending.pop(str(number), None)

    def revoke_candidate(existing, db):
        db.execute("UPDATE tasks SET state='cancelled',updated=? WHERE project=? "
                   "AND source='system_publish' AND state='queued' AND body IN "
                   "(SELECT id FROM runs WHERE task=? AND state='awaiting_approval')",
                   (time.time(), project["id"], existing["id"]))
        db.execute("UPDATE runs SET state='superseded' WHERE task=? AND state='awaiting_approval'",
                   (existing["id"],))

    def apply_existing(issue, existing, db):
        number = int(issue["number"])
        held = pending.pop(str(number), None)
        if str(number) in sealed_now:
            held = None
        active = db.execute("SELECT id FROM runs WHERE task=? AND ended IS NULL", (existing["id"],)).fetchone()
        try:
            previous = json.loads(existing["evidence"]) if existing else []
        except (TypeError, ValueError):
            previous = []
        if not isinstance(previous, list) or not previous or not isinstance(previous[0], dict):
            previous = []
        if previous and older_revision(issue.get("updated_at"), previous[0].get("updated")):
            return False
        revised = not previous or previous[0].get("updated") != issue["updated_at"]
        exclusion = previous[0].get("sync_exclusion") if previous else None
        labels = label_names(issue)
        allowed = not set(config["github"]["exclude_labels"]) & labels and (
            not config["github"]["labels"] or set(config["github"]["labels"]) <= labels)
        if issue["state"].lower() != "open" or not allowed:
            if not active and existing["state"] in ["queued", "deferred", "blocked", "waiting_budget", "rejected", "insufficient_evidence", "failed", "interrupted", "awaiting_approval"]:
                excluded_at = time.time()
                excluded_evidence = [dict(previous[0]), *previous[1:]] if previous else [{}]
                excluded_evidence[0]["sync_exclusion"] = {"state": existing["state"], "at": excluded_at}
                if existing["state"] == "awaiting_approval":
                    revoke_candidate(existing, db)
                db.execute("UPDATE tasks SET state='obsolete',evidence=?,updated=? WHERE id=? AND state=?",
                              (encode(excluded_evidence), excluded_at, existing["id"], existing["state"]))
                return True
            if not active and existing["state"] in ["merged", "completed", "pr_closed"] and revised:
                # 记录关闭快照，让下一次重新打开可以被识别为「重开」。
                closed_evidence = [{"number": number, "url": issue["html_url"], "updated": issue["updated_at"],
                                    "state": issue["state"], "comments": int(issue.get("comments") or 0),
                                    "requirements": issue_requirements(db, existing)}]
                db.execute("UPDATE tasks SET evidence=?,updated=? WHERE id=?",
                              (encode(closed_evidence), time.time(), existing["id"]))
                return True
            if active or existing["state"] not in ["pr_open", "merged", "completed", "obsolete", "pr_closed", "reverted", "superseded"]:
                pending[str(number)] = {k: issue[k] for k in ["number", "updated_at", "html_url", "state", "labels"]}
                pending[str(number)].update(title=issue["title"][:300], body=(issue["body"] or "")[:30000])
                if not held or held["updated_at"] != issue["updated_at"]:
                    db.execute("INSERT INTO events(project,kind,message,data,created) VALUES (?,?,?,?,?)",
                               (project["id"], "issue_revision", "Issue closed or excluded during execution; recheck before delivery",
                                encode({"task": existing["id"], "updated": issue["updated_at"]}), time.time()))
            return False
        requirements = issue_requirements(db, existing)
        evidence = [{"number": number, "url": issue["html_url"], "updated": issue["updated_at"],
                     "state": issue["state"], "comments": int(issue.get("comments") or 0),
                     "requirements": requirements}]
        if not active and existing["state"] in ["completed", "merged", "pr_closed"]:
            # 已交付的任务不因 Issue 的普通编辑重新入队；只有 Issue 从关闭重新打开才值得重跑。
            reopened = bool(previous and isinstance(previous[0], dict) and
                            previous[0].get("state") and str(previous[0]["state"]).lower() != "open")
            if revised and reopened:
                requirements = {**requirements, "upstream_body": (issue["body"] or "")[:30000]}
                evidence[0]["requirements"] = requirements
                body = issue_requirements_body(requirements)
                db.execute("UPDATE tasks SET title=?,body=?,evidence=?,state='queued',available=0,"
                           "attempts=0,infra_retries=0,budget_waits=0,updated=? WHERE id=?",
                           (issue["title"][:300], body, encode(evidence), time.time(), existing["id"]))
                db.execute("DELETE FROM settings WHERE key=?", ("task-schedule:" + existing["id"],))
                return True
            if revised:
                db.execute("UPDATE tasks SET evidence=?,updated=? WHERE id=?",
                              (encode(evidence), time.time(), existing["id"]))
                return True
            return False
        if existing:
            if (not active and existing["state"] == "obsolete" and not revised and isinstance(exclusion, dict) and
                    exclusion.get("at") == existing["updated"] and exclusion.get("state") in
                    ["queued", "deferred", "blocked", "waiting_budget", "rejected", "insufficient_evidence", "failed", "interrupted", "awaiting_approval"]):
                # Restore the prior decision, including deferral, rather than paying to plan it again.
                # 因 Issue 同步被压成 blocked 的任务不会自己恢复，恢复政策后必须回到队列。
                restored_evidence = [dict(previous[0]), *previous[1:]]
                restored_evidence[0].pop("sync_exclusion", None)
                db.execute("UPDATE tasks SET state=?,evidence=?,updated=? WHERE id=? AND state='obsolete' AND updated=?",
                              ("queued" if exclusion["state"] in ("awaiting_approval", "blocked") else exclusion["state"], encode(restored_evidence), time.time(), existing["id"], existing["updated"]))
                return True
            if not active and existing["state"] in ["queued", "deferred", "obsolete", "rejected", "blocked", "waiting_budget", "insufficient_evidence", "failed", "interrupted", "awaiting_approval"] and revised:
                requirements = {**requirements, "upstream_body": (issue["body"] or "")[:30000]}
                evidence[0]["requirements"] = requirements
                body = issue_requirements_body(requirements)
                if existing["state"] == "awaiting_approval":
                    # A changed Issue invalidates the candidate before the updated
                    # requirements are queued, in the same transaction.
                    revoke_candidate(existing, db)
                from .settlement import held as settlement_hold
                target = "blocked" if settlement_hold(db, existing["id"]) else "queued"
                db.execute("UPDATE tasks SET title=?,body=?,evidence=?,state=?,available=0,updated=? WHERE id=?",
                    (issue["title"][:300], body, encode(evidence), target, time.time(), existing["id"]))
                db.execute("DELETE FROM settings WHERE key=?", ("task-schedule:" + existing["id"],))
                return True
            if (not active and not revised and existing["state"] in
                  ["queued", "deferred", "rejected", "blocked", "waiting_budget", "insufficient_evidence", "failed", "interrupted"] and
                  requirements["local_supplements"] and
                  (not previous or not previous[0].get("requirements") or
                   issue_requirements_body(requirements) != existing["body"])):
                # Preserve source metadata during this representation migration.
                # A repaired body remains a real input change for reassessment.
                body = issue_requirements_body(requirements)
                evidence = [dict(previous[0]), *previous[1:]]
                evidence[0]["requirements"] = requirements
                encoded_evidence = encode(evidence)
                if body == existing["body"]:
                    decision = db.execute("SELECT data FROM task_decisions WHERE task=?", (existing["id"],)).fetchone()
                    if decision:
                        try:
                            prior = json.loads(decision["data"])
                        except (TypeError, ValueError):
                            prior = {}
                        if not isinstance(prior, dict):
                            prior = {}
                        old_signature = fingerprint({"body": body, "evidence": existing["evidence"],
                                                     "policy": config["triage"]["policy"]})
                        if prior.get("triage_input") == old_signature:
                            prior["triage_input"] = fingerprint({"body": body, "evidence": encoded_evidence,
                                                                 "policy": config["triage"]["policy"]})
                            db.execute("UPDATE task_decisions SET data=? WHERE task=?", (encode(prior), existing["id"]))
                db.execute("UPDATE tasks SET body=?,evidence=? WHERE id=?",
                           (body, encoded_evidence, existing["id"]))
                return body != existing["body"] or encoded_evidence != existing["evidence"]
            if revised:
                # Keep active runs' evidence immutable. The new revision remains visible for next sync.
                # 已交付或已在评审的任务不会消费暂存快照；写进去只会让重放扫描永不收敛。
                if existing["state"] in HOLDABLE_STATES:
                    pending[str(number)] = {k: issue[k] for k in ["number", "updated_at", "html_url", "state", "labels"]}
                    pending[str(number)].update(title=issue["title"][:300], body=(issue["body"] or "")[:30000])
                if not held or held["updated_at"] != issue["updated_at"]:
                    db.execute("INSERT INTO events(project,kind,message,data,created) VALUES (?,?,?,?,?)",
                               (project["id"], "issue_revision", "Issue changed during execution; recheck before delivery",
                                encode({"task": existing["id"], "updated": issue["updated_at"]}), time.time()))
        return False

    quarantine_cursor = progress.get("quarantine_cursor", "")
    if not isinstance(quarantine_cursor, str):
        quarantine_cursor = ""

    def recover_quarantined():
        nonlocal quarantine_cursor
        if not quarantined:
            return
        deadline = time.monotonic() + 5
        # Finish reading the incremental scan before falling back to a stored
        # snapshot, so a newer remote revision can replace it first.
        numbers = sorted(quarantined, key=lambda number: (number <= quarantine_cursor, number))
        for number in numbers[:ISSUE_SYNC_QUARANTINE_RETRY_LIMIT]:
            if time.monotonic() >= deadline:
                break
            if cancel and cancel():
                from .process import Cancelled
                raise Cancelled("Issue sync cancelled; continuation retained")
            quarantine_cursor = number
            if number in newly_quarantined or number in pending:
                continue
            snapshot = quarantined[number]
            issue = quarantine_rows.get(number, snapshot)
            if not isinstance(issue, dict):
                # Older releases stored only the timestamp. An incremental list
                # can already have moved beyond it, so fetch that Issue directly.
                try:
                    remaining = max(1, deadline - time.monotonic())
                    args = ["gh", "api", "--method", "GET", "repos/" + repo + "/issues/" + str(int(number))]
                    issue = json.loads(checked(args, timeout=remaining))
                    if str(int(issue["number"])) != number or "pull_request" in issue:
                        continue
                    if not isinstance(revision(issue), str) or not revision(issue):
                        continue
                except (RuntimeError, ValueError, TypeError, KeyError):
                    continue
            if older_revision(revision(issue), revision(snapshot)):
                continue
            if issue is not snapshot:
                quarantined[number] = snapshot_of(issue)
                persist_replay()
            try:
                apply(issue)
            except Exception:
                # Quarantine already records the failure. Leave the gate closed
                # and the scan healthy while a later pass checks for recovery.
                pending.pop(number, None)
                continue
            quarantined.pop(number)

    for pending_key, issue in list(pending.items()):
        try:
            issue_number = str(int(issue["number"])) if isinstance(issue, dict) else None
        except (TypeError, ValueError, KeyError):
            issue_number = None
        if issue_number is None:
            # 暂存条目缺 number 或不可转 int：handler 内 int() 会穿透出 sync()。
            # 记事件后把原键从 pending 摘除——只 continue 会让它每周期重复
            # 进入这个分支、无限追加 quarantine 事件。
            pending.pop(pending_key, None)
            persist_replay(("Issue sync dropped a malformed pending snapshot",
                            {"issue": issue if isinstance(issue, dict) else None}))
            continue
        if issue_number in quarantined and revision(quarantined[issue_number]) == revision(issue):
            pending.pop(pending_key, None)
            persist_replay()
            continue
        try:
            apply(issue)
        except IssueRequirementsTooLong:
            # Keep the sealed task and pending snapshot, but still fetch remote
            # updates: a newer, shorter revision can replace this held snapshot.
            pending[issue_number] = issue
        except Exception as exc:
            # 其他失败同样保留 pending 快照并记录证据，不阻断本周期远端读取；
            # 首个异常在本周期汇总后抛回调用方。确定性坏行每次 replay 都失败，
            # 计入 attempts，超上限后隔离丢弃而不是让 failures 永久 wedge sync。
            attempts = issue.get("attempts", 0) + 1 if isinstance(issue.get("attempts", 0), int) else 1
            note_failure(issue, exc)
            if attempts >= ISSUE_SYNC_PENDING_MAX_ATTEMPTS:
                updated = issue.get("updated_at")
                quarantined[issue_number] = issue
                newly_quarantined.add(issue_number)
                pending.pop(pending_key, None)
                pending.pop(issue_number, None)
                persist_replay(("Issue sync quarantined a snapshot after %d failed replays: %s" % (
                    attempts, str(exc)[:300]), {"issue": issue_number, "updated_at": updated, "attempts": attempts}))
                continue
            issue["attempts"] = attempts
            pending[issue_number] = issue
            persist_replay()
        else:
            # 新建任务成功后清除暂存；apply_existing 路径在函数内自行 pop，且
            # 活跃期间会重新写入新快照——只有仍是原对象的条目才移除。
            if pending.get(issue_number) is issue:
                pending.pop(issue_number, None)
    # API 按页读取并持久化游标，不限制可同步的 Issue 总数。
    size = 100
    started = time.monotonic()
    pages_read = 0
    while True:
        if cancel and cancel():
            from .process import Cancelled
            raise Cancelled("Issue sync cancelled; continuation retained")
        if pages_read >= ISSUE_SYNC_MAX_PAGES or time.monotonic() - started >= ISSUE_SYNC_SECONDS:
            break
        args = ["gh", "api", "--method", "GET", "repos/" + repo + "/issues", "-f", "state=all",
                "-f", "sort=created", "-f", "direction=asc", "-f", "per_page=" + str(size),
                "-f", "page=" + str(progress["page"])]
        if progress.get("since"):
            args += ["-f", "since=" + progress["since"]]
        # A fixed since filter and creation order keep edits from moving existing rows.
        # The next cycle overlaps this cycle start to catch newly matching older Issues.
        remaining = max(1, min(60, ISSUE_SYNC_SECONDS - (time.monotonic() - started)))
        rows = json.loads(checked(args, timeout=remaining))
        if not isinstance(rows, list):
            raise RuntimeError("Unexpected GitHub Issue response")
        for issue in rows:
            number, held = None, None
            try:
                # Seal the observed revision before attempting its update. If the
                # update rolls back, candidate authorization remains blocked.
                if isinstance(issue, dict) and "pull_request" not in issue:
                    number = str(int(issue["number"]))
                    seen.add(int(number))
                    if any(older_revision(revision(issue), revision(entries.get(number)))
                           for entries in (pending, quarantined)):
                        continue
                    if number in quarantined:
                        updated = revision(issue)
                        if not isinstance(updated, str) or not updated:
                            continue
                        if revision(quarantined[number]) == updated:
                            quarantine_rows[number] = issue
                            continue
                    hold_failed(issue)
                    held = pending.get(number)
                apply(issue)
            except Exception as exc:
                # apply_existing removes pending in memory before validation.
                # Restore the sealed entry and its retry count on rollback.
                if held is not None:
                    pending[number] = held
                note_failure(issue, exc)
        progress["page"] += 1
        pages_read += 1
        if len(rows) < size:
            recover_quarantined()
            complete = True
            # Overlap catches updates made while this cycle was draining. A page
            # with skipped rows keeps the previous since watermark instead of
            # this cycle's start, so the next incremental scan re-reads them.
            # prior_failures carries the same guard across continuation pages.
            has_failures = failures or prior_failures
            progress = {"repository": repo, "policy": policy,
                        "since": progress["started"] if not has_failures else progress.get("since"),
                        "page": 1, "failures": len(failures)}
        else:
            # 中间页因页/时间预算中断时，上一周期的失败计数必须带进下一周期；
            # 否则续扫到末页重建时 has_failures 为假、since 被推进，本周期之前
            # 被跳过的行（updated_at 早于新水印）将永久漏读。complete 重建分支
            # 只保留本周期计数：旧失败已靠 since 水印获得重读机会。
            progress["failures"] = len(failures) or prior_failures
        progress.update(pending=pending, quarantined=quarantined, quarantine_cursor=quarantine_cursor)
        # Keep active-run markers aligned with the same gate that protects delivery.
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, encode(progress)))
            for run in db.execute("SELECT r.id,r.task FROM runs r JOIN tasks t ON t.id=r.task "
                                  "WHERE r.project=? AND r.ended IS NULL AND t.source='issue'", (project["id"],)):
                marker = "issue-revision-pending:" + run["id"]
                if issue_snapshot_pending(db, project["id"], run["task"], progress):
                    db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (marker, encode({"task": run["task"]})))
                else:
                    db.execute("DELETE FROM settings WHERE key=?", (marker,))
        if complete:
            break
    if failures:
        # 页内其余行已照常处理、游标与 pending 均已落库；此刻把首个失败还给
        # 调用方，保留「任务/审计写入不回滚、异常可见」的原有契约。summary event
        # 在 raise 前不写：有跳过时扫描不完整，不应记录 kind='issues'。
        raise failures[0]
    store.event("issues", "Scanned %d Issues; %d updates synchronized%s" % (
                    len(seen), changed, "" if complete else "; sync continues next cycle"), project["id"],
                data={"complete": complete, "scanned": len(seen), "changed": changed,
                      "skipped": len(failures),
                      "next_page": progress["page"], "pages_read": pages_read})


def problem_title(title):
    return " ".join(title.split()).casefold()


def finding_identity(finding, *, legacy=False):
    from .config import fingerprint
    # 同一行可能包含多个缺陷；代码引用本身不能证明它们是同一个问题。
    identity = {"path": finding["path"], "quote": finding["quote"],
                "title": problem_title(finding["title"])}
    if not legacy and "body" in finding and "acceptance" in finding:
        identity.update(body=finding["body"].strip(), acceptance=finding["acceptance"])
    return fingerprint(identity)


def evidence_anchors(value):
    try:
        rows = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return _object_anchors(rows)


def _object_anchors(rows):
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def evidence_paths(values):
    return [path for path in values if isinstance(path, str) and path] if isinstance(values, list) else []


def related_task(backlog, finding):
    """Require an identical problem title and literal source anchor to suppress."""
    title = problem_title(finding["title"])
    if not title or not finding["quote"].strip():
        return None
    for row in backlog:
        if title == problem_title(row["title"]) and any(
                anchor.get("path") == finding["path"] and anchor.get("quote") == finding["quote"]
                for anchor in evidence_anchors(row["evidence"])):
            return row["id"]
    return None


def related_work(store, project, task, limit=12, *, on_invalid_json=None, cutoff=None, historical_result=None):
    """Rank overlapping work; callers may report and skip malformed JSON fields."""
    from .context import terms

    def parse(raw, task_id, field):
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as error:
            if on_invalid_json is None:
                raise
            on_invalid_json(task_id, field, error)
            return None

    subject_anchors = _object_anchors(parse(task.get("evidence"), task["id"], "evidence"))
    paths = set(evidence_paths([item.get("path") for item in subject_anchors]))
    words = terms(task["title"] + " " + task.get("body", ""))
    def ranked(rows):
        for row in rows:
            result = parse(row["result"], row["id"], "result")
            if not isinstance(result, dict):
                result = {}
            if historical_result and not historical_result(result):
                continue
            anchors = _object_anchors(parse(row["evidence"], row["id"], "evidence"))
            other_paths = set(evidence_paths([item.get("path") for item in anchors]))
            other_paths.update(evidence_paths(result.get("files")))
            shared = sorted(paths & other_paths)
            overlap = len(words & terms(row["title"]))
            if not shared and (not words or overlap < 2):
                continue
            yield (len(shared), overlap, row["updated"] or 0,
                   {"id": row["id"], "title": row["title"], "state": row["state"],
                    "match": "shared_path" if shared else "text_hint",
                    "shared_paths": shared, "summary": str(result.get("summary", ""))[:1500],
                    "pr": result.get("pr"), "base": result.get("base")})

    # 流式遍历完整历史，仅保留最高分结果，并列时保持原顺序。
    with store.connect() as db:
        rows = db.execute("SELECT t.id,t.title,t.state,t.evidence,t.updated,"
                          "(SELECT result FROM runs WHERE task=t.id AND (? IS NULL OR (started<=? AND ended<=?)) "
                          "ORDER BY started DESC,rowid DESC LIMIT 1) AS result "
                          "FROM tasks t WHERE project=? AND id<>? AND source NOT LIKE 'system_%' "
                          "AND (? IS NULL OR (created<=? AND updated<=?)) "
                          "AND state NOT IN ('rejected','obsolete','cancelled','superseded') ORDER BY updated DESC",
                          (cutoff, cutoff, cutoff, project, task["id"], cutoff, cutoff, cutoff))
        order = lambda item: (-item[0], -item[1], -item[2])
        selected = (sorted(ranked(rows), key=order)[:limit] if limit < 0 else
                    heapq.nsmallest(limit, ranked(rows), key=order))
    return [item[3] for item in selected]


def value_priority(value, risk):
    """Transparent ordering bands; these are policy weights, not probabilities."""
    benefit = {"low": 10, "medium": 30, "high": 50}[value["impact"]]
    cost = {"low": 0, "medium": 8, "high": 16}[value["effort"]]
    uncertainty = {"high": 0, "medium": 8, "low": 25}[value["confidence"]]
    return max(1, min(99, 40 + benefit - cost - uncertainty - {"low": 0, "medium": 5, "high": 10}[risk]))


RISK_WEIGHTS = {"intercept": -2., "churn": 1., "complexity": .8, "regression": 1.5,
                "coverage_gap": 1., "contract_centrality": .8, "coverage_unknown": .25}


def _unit(value):
    if not math.isfinite(value):
        raise ValueError("Expected finite risk feature")
    return min(1., max(0., float(value)))


def risk_features(features):
    values = {key: _unit(features.get(key, 0.)) for key in
              ("churn", "complexity", "regression", "contract_centrality")}
    coverage = features.get("coverage")
    unknown = (features.get("coverage_unknown") or
               coverage is None and ("coverage" in features or features.get("coverage_gap") is None))
    gap = 0. if unknown else 1 - _unit(coverage) if coverage is not None else _unit(features["coverage_gap"])
    return {**values, "coverage_gap": gap, "coverage_unknown": float(bool(unknown))}


def defect_risk_probability(features, weights=None):
    w = RISK_WEIGHTS if weights is None else weights
    score = w.get("intercept", 0.) + sum(w.get(k, 0.) * x for k, x in risk_features(features).items())
    return 1 / (1 + math.exp(-score)) if score >= 0 else math.exp(score) / (1 + math.exp(score))


def rank_inspection_targets(targets, *, weights=None, lambda_unc=0.35, rotation_tick=0, exploration_interval=4):
    if type(exploration_interval) is not int or exploration_interval < 1:
        raise ValueError("Expected a positive exploration interval")
    ranked = []
    for target in targets:
        features = risk_features(target.get("features", target))
        p = defect_risk_probability(features, weights)
        uncertainty = _unit(target.get("uncertainty", features["coverage_unknown"]))
        priority = p * target.get("impact", 1.) / max(.1, target.get("cost", 1.)) + lambda_unc * uncertainty
        ranked.append({**target, "features": features, "probability": p, "uncertainty": uncertainty,
                       "priority": priority, "exploration": False})
    ranked.sort(key=lambda row: -row["priority"])
    if ranked and rotation_tick > 0 and rotation_tick % exploration_interval == 0:
        index = max(range(len(ranked)), key=lambda i: (ranked[i]["uncertainty"],
                                                       -(ranked[i].get("last_inspected") or 0)))
        target = ranked.pop(index)
        ranked.insert(0, {**target, "exploration": True})
    return ranked


def update_risk_weights(weights, labeled_observations, *, lr=0.15, l2=0.05):
    """Online regularized logistic updates on adjudicated defects and false positives."""
    current = dict(RISK_WEIGHTS if weights is None else weights)
    for observation in labeled_observations:
        if isinstance(observation, dict):
            features, label = observation["features"], observation["label"]
        else:
            features, label = observation
        if label not in (0, 1):
            raise ValueError("Expected a confirmed risk label")
        error = label - defect_risk_probability(features, current)
        for key, value in {"intercept": 1., **risk_features(features)}.items():
            w = current.get(key, 0.)
            current[key] = w + lr * (error * value - l2 * w)
    return current
