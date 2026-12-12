"""Bounded retry evidence and persistent workflow decisions."""
import json
import re
import time

from .store import decode_object


def safe_excerpt(value, limit=1200):
    text = str(value or "")
    text = re.sub(r"https?://\S+", "<URL redacted>", text)
    text = re.sub(r"(?i)(bearer\s+|(?:api[_-]?key|token|password|secret)\s*[=:]\s*)[^\s,;]+", r"\1<redacted>", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]+", "<redacted>", text)
    return text[:limit]


def failure_excerpt(value, limit=1000):
    """保留失败详情而不是开头。

    unittest 先打一屏进度点，FAIL / ERROR 行和收尾统计在末尾；按前 N 个字符
    截断等于什么都没给，下一轮只能瞎猜改哪里。
    """
    lines = str(value or "").splitlines()
    progress = re.compile(r"[.sFEx]*")
    useful = [line.strip()[:300] for line in lines
              if line.strip() and not progress.fullmatch(line.strip())]
    notable = [line for line in useful if line.startswith(("FAIL:", "ERROR:"))]
    kept = list(dict.fromkeys(notable[:8] + useful[-6:]))
    joined = "\n".join(kept).strip()
    return joined[-limit:] if len(joined) > limit else joined


def feedback_redactor(protected):
    variants = {variant for value in map(str, protected) for variant in
                (value, json.dumps(value, ensure_ascii=True)[1:-1], repr(value)[1:-1]) if variant}
    long = [v for v in variants if len(v) >= 24]
    short = [v for v in variants if len(v) < 24]

    def excerpt(value, limit=700):
        raw = str(value or "")
        if ".rsi-acceptance" in raw.lower():
            return "<sealed>"
        text = safe_excerpt(raw, None)
        # Contextual redactions lose sample boundaries; hide rather than expose remnants.
        if variants and text != raw:
            return "<sealed>"
        # Bound the matcher by visible output, never by the size of sealed fixtures.
        text = text[:limit + 24]
        for fragment in short:
            if fragment in text and (len(fragment) >= 4 or
                    re.search(r"(?<!\w)" + re.escape(fragment) + r"(?!\w)", text)):
                return "<sealed>"
        if long and len(text) >= 24:
            windows = {text[i:i + 24] for i in range(len(text) - 23)}
            if any(value[i:i + 24] in windows for value in long for i in range(len(value) - 23)):
                return "<sealed>"
        return text[:limit]
    return excerpt


def retry_feedback(row, protected=()):
    from .diagnostics import extract_failures
    result = decode_object(row["result"])
    review, failure, evaluation = (result.get(key) for key in ("review", "failure", "evaluation"))
    findings = review.get("findings") if isinstance(review, dict) else None
    checks = evaluation.get("checks") if isinstance(evaluation, dict) else None
    feedback = {key: row.get(key) for key in ["id", "base", "state"]}
    protected = tuple(protected)
    excerpt = feedback_redactor(protected)
    for key in ["summary", "patch_hash"]:
        if key in result:
            feedback[key] = excerpt(result[key])
    if isinstance(failure, dict) and failure:
        feedback["failure"] = {k: excerpt(failure.get(k)) for k in ["code", "action"]}
    feedback["review_findings"] = []
    for finding in findings if isinstance(findings, list) else []:
        if not isinstance(finding, dict) or any(".rsi-acceptance" in str(v) for v in finding.values()):
            continue
        feedback["review_findings"].append({k: excerpt(finding.get(k)) for k in
                                           ["severity", "path", "line", "title", "reason", "suggestion"]})
        if len(feedback["review_findings"]) == 8:
            break
    # Sealed acceptance files, commands, logs and protected samples never enter retry prompts.
    feedback["failed_regression_checks"] = []
    if isinstance(checks, dict):
        feedback["structured_failures"] = []
    for stage in ["candidate", "candidate_full"]:
        rows = checks.get(stage) if isinstance(checks, dict) else None
        for check in rows if isinstance(rows, list) else []:
            if not isinstance(check, dict) or check.get("passed"):
                continue
            exit_code = check.get("exit_code")
            changed = result.get("files")
            if not isinstance(changed, list):
                edits = evaluation.get("edit_diagnostics")
                changed = edits.get("changed_files") if isinstance(edits, dict) else None
            failures = extract_failures(check, protected=protected, evidence_ref=stage,
                                        changed_files=changed if isinstance(changed, list) else ())
            feedback["structured_failures"].extend(f.to_dict() for f in failures[:5])
            feedback["failed_regression_checks"].append({
                "stage": stage, "name": excerpt(check.get("name"), 200),
                "exit_code": exit_code if type(exit_code) is int else None,
                "stderr": failure_excerpt(excerpt(check.get("stderr"), 20000)),
            })
            if len(feedback["failed_regression_checks"]) == 5:
                return feedback
    return feedback


def protected_feedback_values(store, task):
    """Remove literal sealed samples even when quoted in application-file findings."""
    rows = store.query("SELECT s.data FROM stages s JOIN runs r ON r.id=s.run WHERE r.task=? AND s.stage='acceptance' ORDER BY s.created DESC LIMIT 2", (task,))
    fixtures = []
    for row in rows:
        files = decode_object(row["data"]).get("files")
        if isinstance(files, list):
            fixtures.extend(files)
    return protected_literals(fixtures)


def protected_literals(files):
    import ast
    values = set()
    for item in files:
        content = item.get("content") if isinstance(item, dict) else None
        if not isinstance(content, str):
            continue
        values.update(line.strip() for line in content.splitlines() if len(line.strip()) >= 10)
        try:
            for node in ast.walk(ast.parse(content)):
                if isinstance(node, ast.Constant) and type(node.value) in [str, int, float]:
                    values.add(str(node.value))
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            values.update(re.findall(r"[\"']([^\"'\n]+)[\"']", content))
        # Acceptance may use JavaScript, shell or other languages, not only Python.
        for number in re.findall(r"(?<![\w.])(?:0[xX][\da-fA-F_]+|[+-]?\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)(?!\w)", content):
            values.add(number)
            try:
                values.add(str(int(number.replace('_', ''), 16)) if number.lower().startswith('0x') else format(float(number.replace('_', '')), '.15g'))
            except (ValueError, OverflowError):
                pass
    return sorted((v for v in values if v), key=len, reverse=True)


def queue_status(store, project):
    now = time.time()
    paused = store.one("SELECT paused FROM projects WHERE id=?", (project,))
    active = store.query("SELECT t.source FROM runs r JOIN tasks t ON t.id=r.task "
                         "WHERE r.project=? AND r.ended IS NULL", (project,))
    active_sources = [row["source"] for row in active]
    rows = store.query("SELECT * FROM tasks WHERE project=? AND state='queued' ORDER BY " + store.queue_order(), (project, now))
    # 一次 JOIN 取回全部排队任务的依赖，避免逐条查询。
    dependencies = {}
    for row in store.query("SELECT d.task AS task,d.dependency AS id,p.state AS state,p.title AS title FROM task_dependencies d "
                           "LEFT JOIN tasks p ON p.id=d.dependency WHERE d.task IN "
                           "(SELECT id FROM tasks WHERE project=? AND state='queued')", (project,)):
        dependencies.setdefault(row["task"], []).append({"id": row["id"], "state": row["state"], "title": row["title"]})
    ready = 0
    for row in rows:
        parents = dependencies.get(row["id"], [])
        dependency = next((parent for parent in parents if parent["state"] != "merged"), parents[0] if parents else None)
        busy = not store.compatible_source(active_sources, row["source"])
        reason = "dependency" if dependency and dependency["state"] != "merged" else "backoff" if row["available"] > now else "paused" if paused and paused["paused"] else "running" if busy else "ready"
        if reason == "ready":
            ready += 1
        row.update(wait_reason=reason, queue_position=ready if reason == "ready" else None,
                   dependency=dependency, dependencies=parents)
    return rows
