import concurrent.futures
import copy
import json
import os
import re
import shutil
import sqlite3
import time
import threading
import contextlib
from pathlib import Path

from . import code_graph, diagnostics
from .adapters import add_detected_checks, detect, test_path
from .build import BUILD_ID
from .config import check_detection_enabled, fingerprint
from .experience import feedback_redactor, protected_literals
from .gitops import copy_source, git
from .process import Cancelled, Sandbox, run_process
from .store import encode
from .workflow import (HOST_REPETITIONS, _go_test_options, environment_failure, node_test_options,
                       npm_test_runner, unittest_discovery_options, pytest_options)

MANIFESTS = {"package.json", "pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "pytest.ini", "conftest.py",
             "pom.xml", "build.gradle", "build.gradle.kts", "Makefile", "CMakeLists.txt", "Cargo.toml",
             "composer.json", "composer.lock", "phpunit.xml", "Gemfile", "Gemfile.lock", "Rakefile",
             "Package.swift", "pubspec.yaml", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock",
             "poetry.lock", "Pipfile", "Pipfile.lock", "requirements.txt", "requirements-dev.txt", "go.mod",
             "go.sum", "Cargo.lock", ".npmrc", ".yarnrc", ".yarnrc.yml", "rust-toolchain",
             "rust-toolchain.toml"}
MANIFESTS_LOWER = {name.lower() for name in MANIFESTS}
HARNESS_CONFIG_PREFIXES = ("jest.config.", "vitest.config.", "playwright.config.", "cypress.config.",
                           "test.config.", "karma.conf.", "wdio.conf.", "ava.config.")
HARNESS_CONFIGS = {".mocharc.js", ".mocharc.cjs", ".mocharc.mjs", ".mocharc.json", ".mocharc.yaml",
                   ".mocharc.yml", ".mocharc.toml"}
# Fixture/golden data read by baseline tests is part of the frozen comparison
# surface even though it is not harness configuration. `testdata` is the Go
# convention; `fixtures` only counts beneath a test directory so ordinary
# `src/fixtures/` application data is left to the candidate.
TEST_DATA_DIRECTORIES = {"testdata", "__fixtures__", "snapshots", "__snapshots__"}
TEST_DIRECTORIES = {"test", "tests", "spec", "specs", "__tests__"}
BASELINE_CACHE_LIMIT = 4
HOST_TOOL_DIGEST_CHUNK = 1024 * 1024
HOST_TOOL_DIGEST_CACHE_LIMIT = 32
_HOST_TOOL_DIGESTS = {}
_HOST_TOOL_DIGESTS_LOCK = threading.Lock()
CACHE_STDERR_LIMIT = 16 * 1024
# report.json keeps only a bounded tail of each stream; the full bytes stay in
# the evaluation directory so evidence remains auditable without copying logs.
REPORT_STREAM_LIMIT = 64 * 1024
# Cached rows keep only what gate and review comparisons read; raw artifact
# contents stay in the run directory and are re-read on demand.
CACHE_ARTIFACT_FIELDS = ("state", "reason", "bytes", "sha256")
UNAVAILABLE_OUTPUT = re.compile(
    r"execvp\(\).*No such file|executable file not found|exec:.*not found", re.I)
DOCKER_IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")


def validation_controls(config):
    """Host-provided counterexamples are opt-in; models never synthesize them."""
    validation = config.get("validation")
    if validation is None:
        return []
    if not isinstance(validation, dict):
        raise ValueError("Validation settings must be an object")
    controls = validation.get("controls") or []
    if not isinstance(controls, list):
        raise ValueError("Validation controls must be a list")
    return controls


def _binary_sha256(path):
    """Hash a file in bounded chunks so large binaries are never loaded whole."""
    import hashlib
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        info = os.fstat(handle.fileno())
        while True:
            chunk = handle.read(HOST_TOOL_DIGEST_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest(), (info.st_mtime_ns, info.st_size, info.st_ino)


def _cached_binary_sha256(path):
    """Digest a host binary, rehashing only when its filesystem identity changes."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    key = (path, info.st_mtime_ns, info.st_size, info.st_ino)
    with _HOST_TOOL_DIGESTS_LOCK:
        cached = _HOST_TOOL_DIGESTS.get(key)
    if cached is not None:
        return cached
    try:
        digest, hashed = _binary_sha256(path)
    except OSError:
        return None
    if hashed != (info.st_mtime_ns, info.st_size, info.st_ino):
        # The path was replaced between stat and open: return the digest of the
        # file that was actually hashed, but do not cache it under a stale key.
        return digest
    with _HOST_TOOL_DIGESTS_LOCK:
        if len(_HOST_TOOL_DIGESTS) >= HOST_TOOL_DIGEST_CACHE_LIMIT:
            _HOST_TOOL_DIGESTS.pop(next(iter(_HOST_TOOL_DIGESTS)))
        _HOST_TOOL_DIGESTS[key] = digest
    return digest


def host_tool_versions(checks, execution_environment=None):
    """Probe only known host tools, never execute candidate-provided binaries.

    Probes always run on the host. When checks execute in a container, the
    execution toolchain is identified by ``execution_environment["image_id"]``;
    the reserved ``_scope`` entry marks these records as host-only so they are
    not mistaken for the toolchain inside that image. Scope is only recorded when
    the caller supplies the execution identity, so callers using the result as a
    dependency-cache key keep a stable key. Digests are bounded and
    cached per (path, mtime, size, inode), so repeated evaluations do not
    re-read large toolchains.
    """
    flags = {"python": "--version", "python3": "--version", "node": "--version", "npm": "--version",
             "git": "--version", "go": "version", "cargo": "--version", "rustc": "--version",
             "java": "-version", "mvn": "--version", "ruby": "--version", "php": "--version"}
    result = {}
    for name in sorted({check.get("argv", [""])[0] for check in checks if check.get("argv")}):
        if name not in flags:
            result[name] = {"state": "unavailable", "reason": "not_an_allowlisted_host_probe"}
            continue
        path = shutil.which(name)
        if not path:
            result[name] = {"state": "missing"}
            continue
        from .process import run_process as probe_process
        probe = probe_process([path, flags[name]], timeout=5)
        digest = _cached_binary_sha256(path)
        result[name] = {"state": "available" if probe["exit_code"] == 0 and not probe["error"] else "unavailable",
                        "path": path, "binary_sha256": digest,
                        "version": (probe["stdout"] + probe["stderr"])[:4096].strip()}
    if execution_environment is not None:
        result["_scope"] = {"probe": "host",
                            "checks_run_in": execution_environment.get("backend") or "unknown"}
    return result


def test_identities(text):
    """Record reported identities; opaque runners remain explicitly unverified."""
    executed, skipped = [], []
    if len(text) > 4 * 1024 * 1024:
        return {"state": "unavailable", "executed": [], "skipped": []}
    from xml.etree import ElementTree
    start = text.find("<testsuite")
    if start >= 0:
        for ending in ("</testsuites>", "</testsuite>"):
            end = text.rfind(ending)
            if end < start:
                continue
            try:
                root = ElementTree.fromstring(text[start:end + len(ending)])
            except ElementTree.ParseError:
                continue
            for case in root.iter("testcase"):
                identity = ".".join(filter(None, [case.get("classname"), case.get("name")]))
                skip = case.find("skipped")
                if skip is not None:
                    skipped.append({"id": identity, "reason": skip.get("message") or skip.text or "unspecified"})
                else:
                    executed.append(identity)
            break
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if (isinstance(event, dict) and event.get("Test") and event.get("Package")
                and isinstance(event["Package"], str) and isinstance(event["Test"], str)):
            identity = event["Package"] + "/" + event["Test"]
            if event.get("Action") in ("pass", "fail"):
                executed.append(identity)
            elif event.get("Action") == "skip":
                skipped.append({"id": identity, "reason": "unspecified by go event"})
        match = re.match(r"^(test\S+ \(([^)]+)\)) \.\.\. (.*)$", line)
        if match:
            if match[3].startswith("skipped"):
                skipped.append({"id": match[1], "reason": match[3][7:].strip()})
            else:
                # unittest -v prints "method (module.Class.method) ... ok".  The
                # parenthesized part is the selector-compatible identity callers
                # write in required_test_ids; the whole prefix is display only.
                # Keep both so existing display-form contracts still verify.
                executed.extend((match[2], match[1]))
        match = re.match(r"^(\S+::\S+) (PASSED|FAILED|SKIPPED)(.*)$", line)
        if match:
            if match[2] == "SKIPPED":
                skipped.append({"id": match[1], "reason": match[3].strip() or "unspecified"})
            else:
                executed.append(match[1])
    return {"state": "reported" if executed or skipped else "unavailable",
            "executed": sorted(set(executed)), "skipped": skipped,
            "limitation": "Runner output is diagnostic; sealed check exit status remains authoritative"}


def named_test_rows(results):
    """具名测试可能落在任一阶段：新行为在宿主验收里，被保护的既有测试在回归里。"""
    return [row for stage in ["candidate", "candidate_full", "acceptance_candidate"]
            for row in results.get(stage, [])]


def verify_test_identities(rows, required):
    executed = {identity for row in rows for identity in row.get("test_identities", {}).get("executed", [])}
    missing = sorted(set(required) - executed)
    return {"valid": bool(required) and not missing, "required": required, "missing": missing,
            "basis": "runner_reported_exact_test_ids"}


TEST_ARTIFACTS = ("junit.xml", "test-results.xml", "coverage.xml", "lcov.info", "coverage/lcov.info")


def artifact_snapshot(root):
    """Fingerprint the fixed report paths before a check runs.

    Checks in one stage share a workspace, so a report left behind by an earlier
    check must not be credited to a later one that never wrote it.
    """
    root = Path(root).resolve()
    snapshot = {}
    for relative in TEST_ARTIFACTS:
        try:
            info = os.lstat(root / relative)
        except OSError:
            continue
        snapshot[relative] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    return snapshot


def collect_test_artifacts(root, maximum=2 * 1024 * 1024, previous=None):
    """Collect only fixed workspace-relative reports with a total byte cap.

    When ``previous`` comes from :func:`artifact_snapshot`, a report whose
    fingerprint did not change is reported missing rather than collected: it
    belongs to an earlier check, not the one that just ran.
    """
    import hashlib
    import stat
    root = Path(root).resolve()
    rows, remaining = {}, maximum
    for relative in TEST_ARTIFACTS:
        path = root / relative
        if any(parent.is_symlink() for parent in [path] + list(path.parents) if parent != root):
            rows[relative] = {"state": "rejected", "reason": "symlink"}
            continue
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except FileNotFoundError:
            rows[relative] = {"state": "missing"}
            continue
        except OSError:
            rows[relative] = {"state": "rejected", "reason": "unreadable"}
            continue
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if previous is not None and previous.get(relative) == (
                    info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
                rows[relative] = {"state": "missing"}
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size > remaining:
                rows[relative] = {"state": "rejected", "reason": "type_or_size_limit"}
                continue
            data = stream.read(remaining + 1)
        if len(data) > remaining:
            rows[relative] = {"state": "rejected", "reason": "size_limit"}
            continue
        remaining -= len(data)
        rows[relative] = {"state": "collected", "bytes": len(data),
                          "sha256": hashlib.sha256(data).hexdigest(), "content": data.decode("utf-8", "replace")}
    return rows


def check_with_fresh_artifacts(sandbox, check, target, cancel=None, protected=(), hidden=()):
    """Run one check and collect only the reports that this run created or rewrote."""
    previous = artifact_snapshot(target)
    result = sandbox.check(check, target, cancel, protected, hidden)
    # Result rows come from producers that only echo name/argv (Sandbox._check),
    # while candidate_full merging pairs them with the spec by (name, argv, cwd).
    # Bind the spec cwd here so a check in a subdirectory is not dropped.
    result.setdefault("cwd", check.get("cwd") or ".")
    result["artifacts"] = collect_test_artifacts(target, previous=previous)
    return result


def scheduling_scope(config, acceptance, changed_files):
    """Conservative opt-in gate: scheduling needs config, graph and change evidence."""
    if not config.get("validation", {}).get("affected_check_scheduling"):
        return None
    contract = acceptance.get("contract") if isinstance(acceptance, dict) else None
    graph = contract.get("check_dependencies") if isinstance(contract, dict) else None
    if not isinstance(graph, dict) or not graph or not isinstance(changed_files, list):
        return None
    return graph


def affected_checks(changed, checks, graph):
    """Close over reverse package dependencies; uncertainty always runs all checks."""
    if not changed or not isinstance(graph, dict) or not graph:
        return list(checks)
    names = {check["name"] for check in checks}
    for spec in graph.values():
        if (not isinstance(spec, dict) or not isinstance(spec.get("paths"), list)
                or not spec["paths"] or any(not isinstance(p, str) or not p or p.startswith("/") or ".." in Path(p).parts for p in spec["paths"])
                or not isinstance(spec.get("depends_on"), list) or not isinstance(spec.get("checks"), list)
                or any(dep not in graph for dep in spec["depends_on"]) or not set(spec["checks"]) <= names):
            return list(checks)
    selected = set()
    for path in changed:
        matches = {name for name, spec in graph.items() if any(path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/") for p in spec["paths"])}
        if not matches:
            return list(checks)
        selected.update(matches)
    while True:
        expanded = selected | {name for name, spec in graph.items() if set(spec["depends_on"]) & selected}
        if expanded == selected:
            break
        selected = expanded
    while True:
        expanded = selected | {dep for name in selected for dep in graph[name]["depends_on"]}
        if expanded == selected:
            break
        selected = expanded
    needed = {name for package in selected for name in graph[package]["checks"]}
    return [check for check in checks if check["name"] in needed] or list(checks)


def guardrail_arms(evaluation):
    """Derive paired evidence from host check rows, never a model-reported result."""
    checks = evaluation.get("checks") or {}

    def decision(rows):
        if not rows or any(not isinstance(row, dict) or type(row.get("passed")) is not bool
                           or row.get("error") or row.get("empty_tests") for row in rows):
            return "insufficient_evidence"
        return "pass" if all(row["passed"] for row in rows) else "fail"

    return {"decisions": [decision(checks.get(stage)) for stage in ("baseline", "candidate")],
            "state": evaluation["decision"], "harness_hash": evaluation.get("harness_hash"),
            "checks_digest": fingerprint(checks)}


def check_identity(row):
    """Normalized identity tuple (name, argv, cwd) for a check spec or result row."""
    if not isinstance(row, dict):
        return None
    argv = row.get("argv")
    return (row.get("name"), tuple(argv) if isinstance(argv, (list, tuple)) else (), row.get("cwd") or ".")


def structured_test_summary(text):
    outcomes = {}
    detected = False
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("Action") in ("pass", "fail", "skip") and "Package" in event:
            detected = True
            if isinstance(event.get("Test"), str) and isinstance(event["Package"], str):
                outcomes[(event["Package"], event["Test"])] = event["Action"]
    return {"format": "go_test_json", "counting": "top_level_tests",
            "executed": sum("/" not in name and action in ("pass", "fail") for (_, name), action in outcomes.items()),
            "subtests": sum("/" in name and action in ("pass", "fail") for (_, name), action in outcomes.items()),
            "skipped": sum(action == "skip" for action in outcomes.values())} if detected else None


def junit_test_summary(text):
    """Read bounded JUnit XML from stdout without trusting it for gate decisions."""
    from xml.etree import ElementTree
    start = text.find("<testsuite")
    if start < 0 or len(text) > 4 * 1024 * 1024:
        return None
    for ending in ("</testsuites>", "</testsuite>", "/>"):
        end = text.rfind(ending)
        if end < start:
            continue
        try:
            root = ElementTree.fromstring(text[start:end + len(ending)])
        except ElementTree.ParseError:
            continue
        suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
        if not suites:
            continue
        try:
            values = {name: sum(int(suite.attrib.get(name, 0)) for suite in suites)
                      for name in ("tests", "failures", "errors", "skipped")}
            if any(value < 0 for value in values.values()):
                return None
        except ValueError:
            continue
        return {"format": "junit", "executed": values["tests"], **values}
    return None


def clarity_test_summary(text):
    """Recognize bounded pytest CLI summaries without parsing arbitrary output.

    pytest 7+ prints failures first (``== 2 failed, 3 passed in 1.00s ==``) and
    omits zero-count fields entirely, so a run where every test failed ends
    with ``== 1 failed in 0.03s ==``. Fields are captured by name instead of
    position and missing ones count as zero. Runs of 60+ seconds append a
    humanized duration (``in 65.00s (0:01:05)``), which stays optional."""
    line = re.search(r"(?m)^=+ (.+) in [\d.]+s(?: \([^)]*\))? *=+$", text)
    if not line:
        return None
    fields = {}
    for name, pattern in (("passed", "passed"), ("failed", "failed"),
                          ("skipped", "skipped"), ("errors", "errors?"),
                          ("deselected", "deselected"), ("warnings", "warnings?")):
        match = re.search(r"\b(\d+) " + pattern + r"\b", line.group(1))
        if match:
            fields[name] = int(match.group(1))
    if "passed" in fields and not fields["passed"]:
        # An explicit ``0 passed`` line stays a non-summary instead of being
        # reported as executed evidence for an empty run.
        return None
    passed = fields.get("passed", 0)
    failed = fields.get("failed", 0)
    skipped = fields.get("skipped", 0)
    if passed + failed + skipped == 0:
        # ``no tests ran`` and collection-only errors report no test-body
        # outcomes; leave ``test_summary`` unset instead of reporting 0/0.
        return None
    # Errors overlap passed/failed when fixture setup or teardown fails for a
    # test whose body already reported an outcome (``1 passed, 1 error``).
    # Merging them into ``failed`` double-counts that test in ``executed``, so
    # errors stay a separate field and ``executed`` only sums mutually
    # exclusive test-body outcomes. Skipped tests never ran their body, so they
    # stay out of ``executed`` too; counting them would report ``2 executed``
    # for a skip-only run and hide the empty execution from ``empty_test_run``.
    # Deselected tests were filtered out before execution; keep them out of the
    # executed/skipped totals so the summary does not overstate coverage.
    summary = {"format": "pytest_cli", "executed": passed + failed,
             "passed": passed, "failed": failed, "skipped": skipped}
    if fields.get("errors"):
        summary["errors"] = fields["errors"]
    if fields.get("deselected"):
        summary["deselected"] = fields["deselected"]
    return summary


# pytest -q drops the ``=`` rule and ends with a bare ``2 skipped in 0.01s``.
# Line length is bounded because the summary is short; a run ending in a huge
# unterminated line must not make this scan backtrack across megabytes.
_QUIET_SUMMARY_LINE = re.compile(r"(?m)^[ \t]*([^\n]{1,200}?) in [\d.]+s(?: \([^)]*\))?[ \t]*$")
_QUIET_SUMMARY_FIELD = re.compile(
    r"^(\d+) (passed|failed|skipped|xfailed|xpassed|error|errors|warning|warnings|deselected)$")
_QUIET_SUMMARY_FIELDS = {"passed": "passed", "failed": "failed", "skipped": "skipped",
                         "xfailed": "xfailed", "xpassed": "xpassed",
                         "error": "error", "errors": "error",
                         "warning": "warning", "warnings": "warning",
                         "deselected": "deselected"}
_QUIET_SUMMARY_OUTCOMES = {"passed", "failed", "skipped", "xfailed", "xpassed",
                           "error", "deselected"}


def _pytest_quiet_summary(text):
    """Read pytest's quiet-mode summary line for the empty-run gate only.

    ``pytest -q`` ends with ``2 skipped in 0.01s`` or
    ``1 passed, 1 skipped in 0.01s`` instead of the decorated
    ``===== 2 skipped in 0.01s =====`` form. Only a line made up entirely of
    ``<count> <field>`` tokens is accepted, and one test-outcome field is
    required, so a build log line such as ``3 warnings in 2.1s`` stays
    unrecognized. ``clarity_test_summary`` deliberately keeps requiring the
    decorated form so quiet output never becomes ``test_summary`` evidence.

    Every recognized line contributes to the totals: a wrapper script that
    runs several suites prints one summary per suite, and any suite that
    executed a test body must keep the whole check non-empty. Only the
    zero/nonzero split of the totals drives the gate, so summing repeated or
    ordered summaries cannot turn a skip-only run into executed evidence.
    ``xfailed``/``xpassed`` outcomes ran their bodies too, so they are
    execution evidence; only ``skipped`` (and collection bookkeeping such as
    errors/deselected/warnings) stays out of ``executed``.
    """
    totals = {"passed": 0, "failed": 0, "skipped": 0, "xfailed": 0, "xpassed": 0}
    recognized = False
    for match in _QUIET_SUMMARY_LINE.finditer(text):
        fields = {}
        for token in match.group(1).split(","):
            field = _QUIET_SUMMARY_FIELD.match(token.strip())
            if field is None:
                fields = {}
                break
            fields[_QUIET_SUMMARY_FIELDS[field.group(2)]] = int(field.group(1))
        if not fields or not (_QUIET_SUMMARY_OUTCOMES & set(fields)):
            continue
        recognized = True
        for name in totals:
            totals[name] += fields.get(name, 0)
    if not recognized:
        return None
    return {"format": "pytest_quiet",
            "executed": (totals["passed"] + totals["failed"]
                         + totals["xfailed"] + totals["xpassed"]), **totals}


# empty_test_run 处理的是命令原始输出，verbose 运行可达数十 MB；零计数/空跑/计数/
# 通过四个正则各扫一遍约 1 s/MB。没有空跑线索时结论必然是「非空」，所以先用子串
# 短路：这些 cue 是 empty 正则的可靠超集（"no test" 覆盖 no tests ran/found/to
# run/files 等全部变体）。以数字开头的 cue 还要求前一个字符不是单词字符，避免把
# `Ran 150 tests` 里的 "0 tests" 当成零计数。
_EMPTY_TEST_CUES = ("no test", "no example", "tests: 0", "tests run: 0",
                    "# tests 0", "1..0", "tests 0")
_ZERO_WORD_CUES = ("0 test", "0 example", "0 passing", "0 runs", "0 of 0")
# `\s+` 允许任意空白（含换行），固定子串覆盖不到；仅在出现关键词时补一次扫描。
_FLEXIBLE_EMPTY_CUE = re.compile(r"tests\s+0\b|executed\s+0\s+of\s+0")
# 行首分支用 (?=\s) 前瞻而非消费尾部空白：否则 PASS 行会吞掉下一行 ok 的前导换行，
# finditer 非重叠扫描漏掉真正执行过测试的包。
_POSITIVE_TEST_PATTERN = (r"(?:Ran|running) [1-9]\d* tests?|[1-9]\d* passed|[1-9]\d* examples?|"
                          r"[1-9]\d* passing|Tests run: [1-9]\d*|Total tests: [1-9]\d*|# tests [1-9]\d*|"
                          r"(?:^|\n)\s*(?:ℹ\s*)?tests\s+[1-9]\d*\b|test result: (?:ok|FAILED)\b|"
                          r"(?:^|\n)\s*(?:ok|PASS|FAIL)(?=\s)|\bAll tests? passed\b|\b[1-9]\d* (?:failures?|errors?)\b|"
                          r"[✓✔]\s+[1-9]\d*|[1-9]\d*\s+passed\s+in\s+[\d.]+")
_GO_NO_TEST_MARKER = re.compile(r"\[no tests? (?:to run|files)\]", re.I)


def _has_empty_test_cue(lowered):
    if any(cue in lowered for cue in _EMPTY_TEST_CUES):
        return True
    for cue in _ZERO_WORD_CUES:
        position = lowered.find(cue)
        while position >= 0:
            if position == 0:
                return True
            before = lowered[position - 1]
            if not (before.isalnum() or before == "_"):
                return True
            position = lowered.find(cue, position + 1)
    return bool(("tests" in lowered or "executed" in lowered)
                and _FLEXIBLE_EMPTY_CUE.search(lowered))


def _go_positive_evidence(text):
    """Require positive evidence outside Go's zero-execution artifacts.

    ``go test -run`` still prints ``PASS`` and ``ok pkg [no tests to run]`` when
    the filter matched nothing; neither line proves execution. Only an ``ok``
    line without that marker (a package that really ran tests) does.
    """
    for match in re.finditer(_POSITIVE_TEST_PATTERN, text, re.I):
        position = match.start()
        while position < match.end() and text[position].isspace():
            position += 1
        end = text.find("\n", position)
        line = text[position:end if end >= 0 else len(text)]
        if _GO_NO_TEST_MARKER.search(line) or line.strip().upper() == "PASS":
            continue
        return True
    return False


def _skip_only_test_run(text, lowered):
    """Return True when tests were collected but none executed (all skipped).

    Exit code 0 alone cannot distinguish this: unittest prints
    ``Ran 2 tests ... OK (skipped=2)``, node prints ``# pass 0 / # skipped 2``,
    pytest prints ``===== 2 skipped in 0.01s =====`` (or, with ``-q``, a bare
    ``2 skipped in 0.01s``) and cargo prints ``test result: ok. 0 passed; ...
    5 ignored``; all of them exit 0 without running a single test body. TAP
    stays excluded on purpose: it counts skipped test points as executed
    (``ok 1 - x # SKIP``). Mixed runs with at least one executed test must
    stay non-empty.
    """
    if "skipped" not in lowered and "ignored" not in lowered:
        return False
    empty = executed = False
    # unittest: ``Ran N tests`` counts collected tests; ``OK (skipped=N)`` is
    # printed right below. ``Ran 3 tests ... OK (skipped=2)`` executed one.
    for match in re.finditer(r"\bRan (\d+) tests?\b(?: in [\d.]+s)?", text):
        header = re.search(r"\b(OK|FAILED)\b[^\n]*", text[match.end():match.end() + 256])
        if header is None:
            continue
        skipped = re.search(r"skipped=(\d+)", header.group(0))
        if (header.group(1) == "OK" and skipped
                and int(skipped.group(1)) >= int(match.group(1))):
            empty = True
        else:
            executed = True
    # node --test reports ``# tests/# pass/# fail/# skipped`` (TAP reporter)
    # or the same names with ``ℹ`` (spec reporter); neither prefix uses them.
    if "# pass" in lowered or "\u2139 pass" in lowered:
        counts = {}
        for name in ("tests", "pass", "fail", "skipped"):
            match = re.search(r"(?m)^[ \t]*(?:#|\u2139)[ \t]*" + name + r"[ \t]+(\d+)[ \t]*$", text)
            if match:
                counts[name] = int(match.group(1))
        if "pass" in counts or "fail" in counts:
            if counts.get("pass", 0) == 0 and counts.get("fail", 0) == 0 and counts.get("skipped", 0) > 0:
                empty = True
            else:
                executed = True
    summary = clarity_test_summary(text) if "==" in text and " in " in lowered else None
    if summary is None:
        # pytest -q omits the ``=`` rule; recognize the bare form only for the
        # empty-run gate, never as ``test_summary`` evidence.
        summary = _pytest_quiet_summary(text)
    if summary is not None:
        if summary["executed"] == 0 and summary["skipped"] > 0:
            empty = True
        else:
            executed = True
    # cargo test: ``test result: ok. 0 passed; 0 failed; 5 ignored; ...`` exits
    # 0 and says ok without running any test body when every case is ignored.
    # A binary with an executed case keeps the whole run non-empty.
    if "test result:" in lowered and "ignored" in lowered:
        for match in re.finditer(
                r"(?m)^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored\b",
                text):
            passed, failed, ignored = (int(match.group(number)) for number in (1, 2, 3))
            if passed or failed:
                executed = True
            elif ignored:
                empty = True
    report = junit_test_summary(text)
    if report is not None:
        if (report["skipped"] > 0 and report["skipped"] >= report["tests"]
                and not report["failures"] and not report["errors"]):
            empty = True
        elif report["tests"] - report["skipped"] > 0:
            executed = True
    if not empty and not executed:
        # Verbose skip lines survive truncated output even when the summary is
        # cut; only trust them when no other framework reported execution.
        identities = test_identities(text)
        if identities["state"] == "reported":
            if identities["executed"]:
                executed = True
            elif identities["skipped"]:
                empty = True
    return empty and not executed


def empty_test_run(text):
    # test2json 事件行是唯一的结构化输入；先做一次廉价子串判断，避免对大段
    # verbose 输出执行 splitlines 与逐行 json 解析。
    if '"Action"' in text:
        structured = structured_test_summary(text)
        if structured is not None:
            return structured["executed"] == 0
    lowered = text.lower()
    if not _has_empty_test_cue(lowered):
        # 零收集线索缺失时仍可能是「全部跳过」：unittest/node/pytest 都以
        # exit 0 结束，但没有任何测试体执行，不能算作通过证据。
        return _skip_only_test_run(text, lowered)
    # zero 是确定性的零计数信号（含 TAP 计划行 1..0）。unittest 的 `Ran 0 tests` 输出
    # 结尾恒有独立的 OK 行，不能让它否决零计数，否则零用例检查被计为通过。
    zero = re.search(r"Ran 0 tests|running 0 tests|Total tests: 0|Tests run: 0|# tests 0|"
                     r"1\.\.0(?:\s|$)|0 runs, 0 assertions|\b0 (?:tests?|examples?|passing)\b|"
                     r"(?:^|\n)\s*(?:ℹ\s*)?tests\s+0\b|executed\s+0\s+of\s+0", text, re.I)
    empty = re.search(r"Ran 0 tests|no tests ran|No tests found|No tests were found|no test files|running 0 tests|"
                      r"No examples found|No tests executed|No test is available|Total tests: 0|Tests run: 0|# tests 0|"
                      r"1\.\.0(?:\s|$)|0 runs, 0 assertions|\b0 (?:tests?|examples?|passing)\b|no tests to run|"
                      r"(?:^|\n)\s*(?:ℹ\s*)?tests\s+0\b|executed\s+0\s+of\s+0", text, re.I)
    # positive 表示「确实有测试执行过」；覆盖更多框架的通过/失败行，减少把真实运行误判为空跑。
    # 行首锚点用 (?:^|\n) 而不是内联 (?m)：Python 3.11 起禁用位于模式中段的内联旗标。
    # counted 只含带非零计数或明确结果的证据：裸 ok/PASS/FAIL 行（unittest 结尾恒有）不能否决零计数。
    counted = re.search(r"(?:Ran|running) [1-9]\d* tests?|[1-9]\d* passed|[1-9]\d* examples?|"
                        r"[1-9]\d* passing|Tests run: [1-9]\d*|Total tests: [1-9]\d*|# tests [1-9]\d*|"
                        r"(?:^|\n)\s*(?:ℹ\s*)?tests\s+[1-9]\d*\b|"
                        r"(?:^|\n)\s*(?:not\s+)?ok\s+[1-9]\d*\s|"
                        r"\bAll tests? passed\b|\b[1-9]\d* (?:failures?|errors?)\b|"
                        r"[✓✔]\s+[1-9]\d*|[1-9]\d*\s+passed\s+in\s+[\d.]+", text, re.I)
    if zero:
        return not counted
    if "no tests to run" in lowered or "[no test files]" in lowered:
        positive = _go_positive_evidence(text)
    else:
        positive = re.search(_POSITIVE_TEST_PATTERN, text, re.I)
    return bool(empty and not positive)


def configured_check_files(baseline, checks):
    root = Path(baseline).resolve()
    files = set()
    for check in checks:
        if not isinstance(check, dict) or not isinstance(check.get("argv"), list):
            continue
        cwd = (root / check.get("cwd", ".")).resolve()
        try:
            cwd.relative_to(root)
        except ValueError:
            raise RuntimeError("Configured check directory escapes the project") from None
        for argument in check["argv"]:
            if not isinstance(argument, str) or not argument or argument.startswith("-"):
                continue
            candidate = Path(argument)
            path = (candidate if candidate.is_absolute() else cwd / candidate).resolve()
            try:
                relative = path.relative_to(root)
            except ValueError:
                continue
            if path.is_file():
                files.add(relative)
    return files


def _copy_frozen_fixture(source, destination, baseline, state=None, ancestors=()):
    """Copy fixture data while materializing only project-owned symlink targets."""
    source = Path(source)
    destination = Path(destination)
    baseline = Path(baseline).resolve()
    resolved = source.resolve(strict=True)
    try:
        resolved.relative_to(baseline)
    except ValueError:
        raise RuntimeError("Baseline fixture symlink escapes project") from None
    if state is not None:
        try:
            resolved.relative_to(Path(state).resolve())
        except ValueError:
            pass
        else:
            raise RuntimeError("Baseline fixture overlaps protected host state")
    if resolved in ancestors:
        raise RuntimeError("Baseline fixture symlink cycle")
    if resolved.is_dir():
        destination.mkdir(parents=True, exist_ok=True)
        chain = (*ancestors, resolved)
        for child in resolved.iterdir():
            if child.name in {".git", ".rsi-agent", ".rsi-home", ".rsi-build", "__pycache__"}:
                continue
            _copy_frozen_fixture(child, destination / child.name, baseline, state, chain)
        shutil.copystat(resolved, destination)
        return
    if not resolved.is_file():
        raise RuntimeError("Baseline fixture is not a regular file")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(resolved, destination)


def _copy_added_link_fixtures(source, destination, baseline_source):
    """Preserve new regular files without following candidate-controlled links."""
    additions = []
    for parent, dirs, files in os.walk(source, followlinks=False):
        relative = Path(parent).relative_to(source)
        for name in list(dirs) + files:
            candidate = Path(parent) / name
            original = baseline_source / relative / name
            if candidate.is_symlink():
                if not original.is_symlink() or os.readlink(candidate) != os.readlink(original):
                    raise RuntimeError("Candidate symlink overlaps protected harness")
                continue
            if candidate.is_dir():
                if name in {".git", ".rsi-agent", ".rsi-home", ".rsi-build", "__pycache__"}:
                    dirs.remove(name)
                elif original.is_symlink() or (original.exists() and not original.is_dir()):
                    dirs.remove(name)
                continue
            if not candidate.is_file():
                raise RuntimeError("Candidate fixture is not a regular file")
            if not original.exists() and not original.is_symlink():
                additions.append((candidate, destination / relative / name))
    for candidate, dest in additions:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(candidate, dest)


def freeze_harness(baseline, target, checks=(), state=None):
    """Host-owned baseline tests/build entrypoints overwrite candidate-authored gate changes."""
    baseline = Path(baseline).resolve()
    target = Path(target)
    from .process import scrub_tree
    scrub_tree(baseline, state=state)
    protected = set()
    baseline_harness = set()
    explicit_checks = configured_check_files(baseline, checks)
    for parent, dirs, files in os.walk(baseline, followlinks=False):
        dirs[:] = [d for d in dirs if d not in {".git", ".rsi-agent", ".rsi-home"}]
        for name in list(dirs):
            src = Path(parent) / name
            if not src.is_symlink():
                continue
            relative = src.relative_to(baseline)
            if not _test_data_path(relative / ".fixture"):
                continue
            try:
                resolved = src.resolve(strict=True)
                resolved.relative_to(baseline)
            except (OSError, RuntimeError, ValueError):
                raise RuntimeError("Baseline fixture symlink escapes project") from None
            if not resolved.is_dir():
                raise RuntimeError("Baseline fixture symlink is not a directory")
            dst = target / relative
            for item in dst.parents:
                if item == target.parent:
                    break
                if item.is_symlink():
                    raise RuntimeError("Candidate symlink overlaps protected harness")
            if dst.is_symlink():
                if os.readlink(dst) != os.readlink(src):
                    raise RuntimeError("Candidate symlink overlaps protected harness")
                candidate_source = target / resolved.relative_to(baseline)
                for item in (candidate_source, *candidate_source.parents):
                    if item == target.parent:
                        break
                    if item.is_symlink():
                        raise RuntimeError("Candidate symlink overlaps protected harness")
                dst.unlink()
                if candidate_source.is_dir():
                    _copy_added_link_fixtures(candidate_source, dst, resolved)
            if dst.exists() and not dst.is_dir():
                dst.unlink()
            if dst.is_dir():
                # 候选把同一路径做成真实目录时按普通目录路径处理：只覆盖基线拥有的
                # 内容，保留候选新增的夹具文件，否则引用这些新夹具的回归会在冻结阶段
                # 假失败。目录内出现符号链接仍然拒绝，避免写穿到候选选择的位置。
                for child_parent, child_dirs, child_files in os.walk(dst, followlinks=False):
                    for entry in list(child_dirs) + list(child_files):
                        if (Path(child_parent) / entry).is_symlink():
                            raise RuntimeError("Candidate symlink overlaps protected harness")
            dst.parent.mkdir(parents=True, exist_ok=True)
            _copy_frozen_fixture(resolved, dst, baseline, state)
            for child_parent, _, child_files in os.walk(dst, followlinks=False):
                baseline_harness.update((Path(child_parent) / name).relative_to(target)
                                        for name in child_files)
            protected.add(dst)
            dirs.remove(name)
        for name in files:
            src = Path(parent) / name
            relative = src.relative_to(baseline)
            if not (test_path(relative) or _test_data_path(relative) or relative in explicit_checks or
                    _harness_path(relative) or name.endswith((".csproj", ".fsproj", ".sln"))):
                continue
            dst = target / relative
            # Only a leaf symlink identical to the baseline is baseline-owned.
            # Check all ancestors before unlinking it; never follow candidate links.
            for item in list(dst.parents):
                if item == target.parent:
                    break
                if item.is_symlink():
                    raise RuntimeError("Candidate symlink overlaps protected harness")
            if dst.is_symlink():
                if not src.is_symlink() or os.readlink(dst) != os.readlink(src):
                    raise RuntimeError("Candidate symlink overlaps protected harness")
                dst.unlink()
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_dir():
                shutil.rmtree(dst)
            if src.is_symlink():
                try:
                    resolved = src.resolve(strict=True)
                    if _test_data_path(relative):
                        resolved.relative_to(baseline)
                    if not resolved.exists():
                        continue
                except (OSError, RuntimeError, ValueError):
                    if _test_data_path(relative):
                        raise RuntimeError("Baseline fixture symlink escapes project") from None
                    continue
                if _test_data_path(relative):
                    resolved.relative_to(baseline)
            shutil.copy2(src, dst)
            baseline_harness.add(relative)
            parts = relative.parts
            test_dir = next((i for i, part in enumerate(parts[:-1]) if part.lower() in {"test", "tests", "spec", "specs", "__tests__"}), None)
            protected.add(target.joinpath(*parts[:test_dir + 1]) if test_dir is not None else dst)
    for parent, dirs, files in os.walk(target, followlinks=False):
        for name in list(dirs):
            cargo_dir = Path(parent) / name
            if name == ".cargo" and cargo_dir.is_symlink():
                cargo_dir.unlink()
                dirs.remove(name)
        dirs[:] = [name for name in dirs if name not in {".git", ".rsi-agent", ".rsi-home"}]
        for name in files:
            path = Path(parent) / name
            relative = path.relative_to(target)
            if _harness_path(relative) and relative not in baseline_harness:
                path.unlink()
    return sorted(protected, key=str)


def _added_test_files(candidate, baseline=None):
    try:
        base = git(baseline, "rev-parse", "HEAD") if baseline and _is_repository(baseline) else "HEAD"
        raw = git(candidate, "diff", base, "--diff-filter=A", "--name-only", "-z")
        untracked = git(candidate, "ls-files", "--others", "--exclude-standard", "-z")
    except RuntimeError:
        return None
    return sorted({path for path in (raw + "\0" + untracked).split("\0") if path and test_path(path)})


def _test_symbols(root, filename):
    path = Path(root) / filename
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return []
    if path.suffix == ".go":
        return re.findall(r"(?m)^\s*func\s+(Test[A-Z]\w*)\s*\(", source)
    if path.suffix.lower() in {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}:
        return [match[1] for match in re.findall(r"\b(?:test|it)\s*\(\s*(['\"])([^'\"]+)\1", source)]
    if path.suffix == ".rs":
        return re.findall(r"(?m)#\[test\]\s*(?:#\[[^\]]+\]\s*)*fn\s+([A-Za-z_]\w*)", source)
    return []


def _full_checks(checks, candidate, detected=True):
    """完整检查面：配置的检查 + 探测到的检查。

    探测默认保留，防止候选通过删测试或改配置缩小检查范围。``detected_checks``
    为 false 时只跑配置项：探测对当前运行环境明显不适用（容器里没有对应工具链、
    整套 discover 在隔离环境里本来就跑不起来）时，否则每个候选都会被必然失败的
    探测项判死。
    """
    return add_detected_checks(checks, detect(candidate)["checks"]) if detected else list(checks)


def _isolated_test_check(checks, root, filename, regression_symbols=()):
    root = Path(root).resolve()
    target = (root / filename).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    names = {str(name) for name in regression_symbols}
    for check in checks:
        argv = list(check.get("argv", []))
        if not argv or not all(isinstance(arg, str) for arg in argv):
            continue
        cwd = (root / check.get("cwd", ".")).resolve()
        try:
            cwd.relative_to(root)
        except ValueError:
            continue
        relative = Path(os.path.relpath(target, cwd)).as_posix()
        if ".." in Path(relative).parts:
            continue
        lower = [arg.lower() for arg in argv]
        command = None
        command_cwd = check.get("cwd", ".")
        suffix = Path(filename).suffix.lower()
        python_test = suffix == ".py"
        javascript_test = suffix in {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}
        node_test = suffix in {".js", ".mjs", ".cjs"}

        if python_test and "-m" in lower:
            module_index = lower.index("-m")
            if module_index + 1 < len(lower) and lower[module_index + 1] == "unittest":
                options = unittest_discovery_options(argv)
                if options is not None:
                    original_start = options["start"] or "."
                    original_top = options["top"] or original_start
                    start_dir = (cwd / original_start).resolve()
                    top_dir = (cwd / original_top).resolve()
                    try:
                        start_dir.relative_to(root)
                        top_dir.relative_to(root)
                        target.parent.relative_to(start_dir)
                        start_dir.relative_to(top_dir)
                    except ValueError:
                        continue
                    # unittest discovery patterns match basenames, so refuse ambiguity.
                    if any(path != target for path in target.parent.rglob(target.name) if path.is_file()):
                        continue
                    start_arg = Path(os.path.relpath(target.parent, cwd)).as_posix()
                    top_arg = original_top
                    # 根布局中新建 tests/ 不是 Python package。把它作为发现根，
                    # 保留当前 cwd 的模块导入，同时只执行指定回归文件。
                    if top_dir == cwd and target.parent != top_dir:
                        package = target.parent
                        while package != top_dir and (package / "__init__.py").is_file():
                            package = package.parent
                        if package != top_dir:
                            if options["top"] is not None:
                                continue
                            top_arg = start_arg
                    command = (argv[:module_index + 2] + ["discover"] + options["flags"] +
                               ["-s", start_arg, "-t", top_arg, "-p", target.name])
        if command is None and python_test and "-m" in lower:
            module_index = lower.index("-m")
            if module_index + 1 < len(lower) and lower[module_index + 1] == "pytest":
                options = pytest_options(argv[module_index + 2:])
                command = argv[:module_index + 2] + options + [relative] if options is not None else None
        if command is None and python_test and any(Path(item).name == "pytest" for item in lower):
            runner = next(index for index, item in enumerate(lower) if Path(item).name == "pytest")
            options = pytest_options(argv[runner + 1:])
            command = argv[:runner + 1] + options + [relative] if options is not None else None
        if command is None and suffix == ".go" and any(Path(item).name == "go" for item in lower):
            flags = _go_test_options(argv)
            if names and flags is not None:
                go_index = next(index for index, item in enumerate(lower) if Path(item).name == "go")
                runner = go_index + 1
                parent = Path(relative).parent.as_posix()
                package = "." if parent == "." else "./" + parent
                pattern = "^(" + "|".join(re.escape(name) for name in sorted(names)) + ")$"
                command = argv[:runner + 1] + flags + ["-run", pattern, package]
        if command is None and node_test and Path(lower[0]).name == "node":
            options = node_test_options(argv)
            if options is not None:
                command = [argv[0]] + options + [relative]
        if command is None and Path(lower[0]).name == "npm" and lower[1:] in (["test"], ["run", "test"]):
            package = root / check.get("cwd", ".") / "package.json"
            try:
                package_data = json.loads(package.read_text(encoding="utf-8"))
                scripts = package_data.get("scripts", {}) if isinstance(package_data, dict) else {}
                script = scripts.get("test", "") if isinstance(scripts, dict) else ""
                runner = npm_test_runner(script)
            except (OSError, ValueError, TypeError):
                runner = None
            if runner and ((runner[0] == "node" and node_test) or
                           (runner[0] != "node" and javascript_test)):
                command = (runner + [relative] if runner[0] == "node" else
                           [argv[0], "exec", "--"] + runner + [relative])
        if command is None:
            for runner_name in ["jest", "vitest"]:
                if javascript_test and any(Path(item).name == runner_name for item in lower):
                    runner = next(index for index, item in enumerate(lower) if Path(item).name == runner_name)
                    command = argv[:runner + 1] + (["run"] if runner_name == "vitest" else []) + [relative]
                    break
        if command is None:
            for runner_name in ["phpunit", "rspec"]:
                if ((runner_name == "phpunit" and suffix == ".php") or
                        (runner_name == "rspec" and suffix == ".rb")) and \
                        any(Path(item).name == runner_name for item in lower):
                    runner = next(index for index, item in enumerate(lower) if Path(item).name == runner_name)
                    command = argv[:runner + 1] + [relative]
                    break
        if command:
            timeout = check.get("timeout_seconds", 300)
            return {"name": "isolated regression: " + check.get("name", "test check"),
                    "argv": command, "cwd": command_cwd,
                    "timeout_seconds": timeout}
    return None


def _changed_files(candidate):
    try:
        tracked = git(candidate, "diff", "HEAD", "--name-only", "-z")
        untracked = git(candidate, "ls-files", "--others", "--exclude-standard", "-z")
    except RuntimeError:
        return None
    return sorted({path for path in (tracked + "\0" + untracked).split("\0") if path})


def _is_repository(path):
    return Path(path, ".git").exists()


def _diff_committed(candidate, base, head):
    return sorted({path for path in git(
        candidate, "diff", "--name-only", "-z", base, head, "--").split("\0") if path})


def _committed_changes(baseline, candidate):
    """Files committed on top of the baseline tree, even when the worktree is clean.

    Returns False when history cannot prove which files changed; callers must
    treat that as unavailable evidence, never as an empty change set.
    """
    try:
        base = git(baseline, "rev-parse", "HEAD")
        head = git(candidate, "rev-parse", "HEAD")
        if base == head:
            return []
        try:
            return _diff_committed(candidate, base, head)
        except RuntimeError:
            # Depth-one snapshots fetch a single commit, so baseline-tree
            # objects may be missing; the sealed origin serves exactly this
            # baseline, which the delivery output preflight already trusts.
            git(candidate, "-c", "protocol.file.allow=always", "fetch", "--quiet",
                "--depth=1", "--no-tags", "origin", base, timeout=180)
            return _diff_committed(candidate, base, head)
    except RuntimeError:
        return False


def _harness_differs(baseline, candidate, checks):
    """True when a file executed by a configured check differs between trees."""
    for relative in configured_check_files(baseline, checks):
        left, right = Path(baseline) / relative, Path(candidate) / relative
        try:
            if not left.is_file() or not right.is_file() or left.read_bytes() != right.read_bytes():
                return True
        except OSError:
            return True
    return False


def _test_data_path(path):
    """True for baseline fixture/golden data that tests read as expectations.

    Unlike `_harness_path`, these files are only restored, never deleted: new
    fixture files can belong to new candidate tests and must survive the freeze.
    """
    directories = [part.lower() for part in Path(path).parts[:-1]]
    if any(part in TEST_DATA_DIRECTORIES for part in directories):
        return True
    return any(part == "fixtures" and any(parent in TEST_DIRECTORIES for parent in directories[:index])
               for index, part in enumerate(directories))


def _harness_path(path):
    name = Path(path).name.lower()
    parts = Path(path).parts
    cargo_config = name in {"config", "config.toml"} and ".cargo" in parts[:-1]
    return (cargo_config or name in MANIFESTS_LOWER or name in HARNESS_CONFIGS or name.startswith(HARNESS_CONFIG_PREFIXES) or
            name.startswith("requirements") and name.endswith((".txt", ".in")) or
            name.endswith((".csproj", ".fsproj", ".sln", ".props", ".targets")))


def _changed_harness(files, checks, baseline, added_tests=()):
    explicit_checks = configured_check_files(baseline, checks)
    additions = set(added_tests)
    root = Path(baseline).resolve()
    fixture_links = []
    for parent, dirs, _ in os.walk(root, followlinks=False):
        for name in dirs:
            link = Path(parent) / name
            relative = link.relative_to(root)
            if not link.is_symlink() or not _test_data_path(relative / ".fixture"):
                continue
            try:
                resolved = link.resolve(strict=True)
                resolved.relative_to(root)
            except (OSError, RuntimeError, ValueError):
                continue
            if resolved.is_dir():
                fixture_links.append(resolved)
    for path in files:
        if path in additions:
            continue
        candidate = Path(path)
        baseline_path = root / candidate
        if test_path(path) or _harness_path(path) or candidate in explicit_checks:
            return True
        if _test_data_path(path) and (baseline_path.exists() or baseline_path.is_symlink()):
            return True
        # A changed file may be reached through a baseline fixture directory
        # symlink whose virtual path has no matching entry in the baseline tree.
        try:
            resolved_candidate = baseline_path.resolve(strict=True)
        except (OSError, RuntimeError):
            resolved_candidate = None
        if resolved_candidate is not None:
            for fixture_root in fixture_links:
                try:
                    resolved_candidate.relative_to(fixture_root)
                    return True
                except ValueError:
                    continue
    return False


def _overlay_added_tests(candidate, target, paths):
    protected = []
    for relative in paths:
        source = Path(candidate) / relative
        destination = Path(target) / relative
        if source.is_symlink() or not source.is_file() or destination.exists():
            raise RuntimeError("Added regression test is not a new regular file")
        for parent in [destination.parent, *destination.parents]:
            if parent == Path(target).parent:
                break
            if parent.is_symlink():
                raise RuntimeError("Added regression test overlaps a symlink")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        protected.append(destination)
    return protected


def checkpoint_reuse_enabled(config):
    """Sealed read-only checkpoint reuse is opt-in; only the explicit flag turns it on."""
    recovery = config.get("recovery") if isinstance(config, dict) else None
    return isinstance(recovery, dict) and recovery.get("reuse_sealed_checkpoints") is True


def _report_output_location(directory, trail):
    """Directory and file stem holding one row's complete output streams."""
    if trail and isinstance(trail[-1], int):
        parts, name = trail[:-1], str(trail[-1])
    else:
        parts, name = trail, "0"
    parts = [re.sub(r"[^A-Za-z0-9_-]", "_", str(part)) for part in parts]
    if parts and parts[0] == "checks":
        parts = parts[1:]
    return Path(directory).joinpath(*(parts + ["outputs"])), name


def _bounded_report_row(row, directory, trail):
    """Copy one result row, moving oversized streams to files next to the report."""
    import hashlib
    import uuid
    location, name = _report_output_location(directory, trail)
    item = dict(row)
    for stream, suffix in (("stdout", "out"), ("stderr", "err")):
        text = row.get(stream)
        if not isinstance(text, str):
            continue
        raw = text.encode("utf-8", "replace")
        item[stream + "_bytes"] = len(raw)
        item[stream + "_sha256"] = hashlib.sha256(raw).hexdigest()
        item[stream + "_truncated"] = len(raw) > REPORT_STREAM_LIMIT
        if len(raw) <= REPORT_STREAM_LIMIT:
            continue
        location.mkdir(parents=True, exist_ok=True)
        # Publish complete, content-addressed streams without ever replacing a
        # file referenced by an earlier report; checkpoints can reuse them.
        path = location / (name + "." + item[stream + "_sha256"] + "." + suffix)
        temporary = location / ("." + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("xb") as output:
                output.write(raw)
            try:
                os.link(temporary, path)
            except FileExistsError:
                if hashlib.sha256(path.read_bytes()).hexdigest() != item[stream + "_sha256"]:
                    raise OSError("Existing report output does not match its digest")
        finally:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
        item[stream] = raw[-REPORT_STREAM_LIMIT:].decode("utf-8", "replace")
        item[stream + "_path"] = path.relative_to(directory).as_posix()
    return item


def _bounded_report_node(node, directory, trail=(), memo=None):
    """Copy report data while bounding every row's stdout/stderr to its tail.

    Rows shared by several stages (candidate/candidate_full reuse) keep one
    copy of the full streams, so duplicate stage evidence cannot multiply the
    report size. Callers keep their in-memory rows untouched for gate logic.
    """
    if memo is None:
        memo = {}
    if isinstance(node, dict):
        if "stdout" in node or "stderr" in node:
            key = id(node)
            if key not in memo:
                memo[key] = _bounded_report_row(node, directory, trail)
            return memo[key]
        return {key: _bounded_report_node(value, directory, trail + (key,), memo)
                for key, value in node.items()}
    if isinstance(node, list):
        return [_bounded_report_node(value, directory, trail + (index,), memo)
                for index, value in enumerate(node)]
    return node


def write_evaluation_report(directory, data):
    """Persist the evaluation report without inlining multi-megabyte logs.

    The payload is written to a sibling temporary file and swapped in with
    ``os.replace``: a crash, a full disk or a failed write can no longer leave a
    truncated ``report.json`` standing in for evidence, and a failed write keeps
    the previous complete report before re-raising ``OSError``.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    document = _bounded_report_node(data, directory)
    temporary = directory / ("report.json." + str(os.getpid()) + "." + str(time.time_ns()) + ".tmp")
    try:
        temporary.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, directory / "report.json")
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def _write_report(directory, data):
    """Persist a report even for refusals that never execute checks.

    Callers keep only a bounded inline summary plus a link to report.json; returning
    an early refusal without writing the file would leave that link dangling and drop
    the only copy of its reason and provenance.
    """
    write_evaluation_report(directory, data)
    return data


class Evaluator:
    def __init__(self, store):
        self.store = store

    def validate_controls(self, source, checks, controls, directory, config, cancel=None, seeds=None,
                          baseline=None, hidden=()):
        """Execute host-owned criterion counterexamples through the same sandbox gate.

        Controls prove the baseline harness itself detects a counterexample, so
        each control target freezes the baseline harness before fixtures land;
        candidate-authored tests cannot decide whether the fixture was caught.
        ``baseline=None`` keeps the legacy caller path (no freeze) for callers
        that have no baseline, which cannot prove harness sensitivity.
        """
        from .config import relative_path
        if not controls or len(controls) > 32 or not checks:
            return {"decision": "insufficient_evidence", "controls": []}
        root = Path(directory).resolve()
        root.mkdir(parents=True, exist_ok=False)
        baseline_files = set()
        if baseline is not None:
            for parent, dirs, files in os.walk(baseline, followlinks=False):
                dirs[:] = [d for d in dirs if d not in {".git", ".rsi-agent", ".rsi-home"}]
                for name in files:
                    baseline_files.add((Path(parent) / name).relative_to(baseline))
        def freeze(target):
            if baseline is None:
                return []
            protected = freeze_harness(baseline, target, checks, state=self.store.root)
            # Detection must come from the host-owned harness alone: test files
            # the candidate added (absent from the baseline) never run inside a
            # control, so they cannot decide whether a fixture was caught.
            for parent, dirs, files in os.walk(target, followlinks=False):
                dirs[:] = [d for d in dirs if d not in {".git", ".rsi-agent", ".rsi-home"}]
                for name in files:
                    path = Path(parent) / name
                    relative = path.relative_to(target)
                    if test_path(relative) and relative not in baseline_files:
                        path.unlink()
            return protected
        sandbox = Sandbox(self.store.root, config)
        def execute(target, protected):
            # seed 路径由种子独占：候选在该路径留下的文件先清除再还原，
            # 与 _standard_stage 的 clear=True 语义一致，避免 restore() 抛 overlap。
            self._seed_target(target, seeds, config, clear=True)
            rows = []
            for setup in config["environment"]["setup"]:
                result = sandbox.check(setup, target, cancel, protected, hidden)
                if result["error"] or result["exit_code"]:
                    return [], False
            for check in checks:
                result = sandbox.check(check, target, cancel, protected, hidden)
                result["passed"] = result["exit_code"] == 0 and not result["error"] and not empty_test_run(result["stdout"] + result["stderr"])
                rows.append(result)
            return rows, True
        positive_target = copy_source(source, root / "positive", state=self.store.root)
        positive, ready = execute(positive_target, freeze(positive_target))
        outcomes = []
        seen = set()
        for index, control in enumerate(controls):
            if (not isinstance(control, dict) or not control.get("id") or control["id"] in seen
                    or not control.get("source") or not control.get("criterion") or not control.get("files")):
                raise ValueError("Controls require unique IDs, source, criterion and bounded fixture files")
            seen.add(control["id"])
            target = copy_source(source, root / str(index), state=self.store.root)
            protected = freeze(target)
            total = 0
            for item in control["files"]:
                path = target / relative_path(item["path"])
                if any(p.is_symlink() for p in [path] + list(path.parents)):
                    raise ValueError("Control overlaps symlink")
                total += len(item["content"].encode())
                if total > 1024 * 1024:
                    raise ValueError("Control fixture too large")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(item["content"], encoding="utf-8")
                # The fixture may overwrite a file the frozen harness already
                # protects; the sandbox mounts each destination at most once.
                if path not in protected:
                    protected.append(path)
            rows, prepared = execute(target, protected)
            detected = prepared and any(row["exit_code"] not in (None, 0) and not row["error"]
                                        and not environment_failure(row) for row in rows)
            outcomes.append({"id": control["id"], "source": control["source"], "criterion": control["criterion"],
                             "fixture_hash": fingerprint(control["files"]), "detected": detected, "rows": rows})
        passed = ready and all(row["passed"] for row in positive) and all(row["detected"] for row in outcomes)
        return {"decision": "pass" if passed else "insufficient_evidence", "positive": positive, "controls": outcomes,
                "limitation": "Harness sensitivity only; not a substitute for real requirements acceptance"}

    def seal_checkpoint(self, name, inputs, result, *, effect):
        if effect != "read_only":
            raise ValueError("Only explicitly read-only stages can be sealed")
        data = {"build": BUILD_ID, "inputs": copy.deepcopy(inputs), "result": copy.deepcopy(result), "effect": effect}
        self.store.put_setting("sealed-read-checkpoint:" + name, {**data, "sha256": fingerprint(data)})

    def reuse_checkpoint(self, name, inputs, on_invalidate=None):
        entry = self.store.setting("sealed-read-checkpoint:" + name)
        if entry is None:
            return None
        data = {key: value for key, value in entry.items() if key != "sha256"} if isinstance(entry, dict) else {}
        if (data.get("effect") != "read_only" or "result" not in data or
                fingerprint(data) != entry.get("sha256")):
            reason = "reused_record_invalid"
        elif data.get("build") != BUILD_ID or data.get("inputs") != inputs:
            reason = "input_signature_changed"
        else:
            return copy.deepcopy(data["result"])
        if on_invalidate is not None:
            on_invalidate(name, reason)
        return None

    def execute_stage(self, name, inputs, action, *, effect="read_only", enabled=False,
                      accept=None, on_reuse=None, on_reject=None, on_invalidate=None):
        """Run one stage, reusing a sealed checkpoint only for explicitly enabled read-only work.

        Write and remote stages always execute: no checkpoint can replay them.
        A stored result is used only when build, effect, input fingerprint and
        checksum all match, so any changed input recomputes the stage. When
        ``accept`` is supplied the stored result must also satisfy it: a
        rejected or unevaluable checkpoint is reported through ``on_reject``
        and the stage executes instead. Only an accepted result is sealed, so a
        failed or inconclusive stage is never replayed from a checkpoint.
        """
        if effect != "read_only" or not enabled:
            return action()
        reused = self.reuse_checkpoint(name, inputs, on_invalidate=on_invalidate)
        if reused is not None:
            try:
                acceptable = accept is None or bool(accept(reused))
            except Exception:
                acceptable = False
            if acceptable:
                if on_reuse is not None:
                    on_reuse(name)
                return reused
            if on_reject is not None:
                on_reject(name)
        result = action()
        try:
            can_seal = accept is None or bool(accept(result))
        except Exception:
            can_seal = False
        if can_seal:
            self.seal_checkpoint(name, inputs, result, effect="read_only")
        return result

    @staticmethod
    def _cache_key(cache_scope, cache_base, checks, config, environment_digest, execution_identity,
                   acceptance_hash=None):
        if not cache_scope or not cache_base or not execution_identity:
            return None
        return fingerprint({"build": BUILD_ID, "scope": cache_scope, "base": cache_base, "checks": checks,
                            "execution": execution_identity,
                            "environment": config["environment"], "sandbox": config["sandbox"],
                            "dependency_digest": environment_digest, "acceptance": acceptance_hash})

    def _execution_environment(self, config):
        """Resolve an environment identity safe enough for cross-run reuse.

        Docker runs are pinned to a freshly inspected immutable image ID. Other
        backends depend on host toolchains that cannot be identified reliably,
        so they intentionally receive no cross-run cache identity.
        """
        resolved = copy.deepcopy(config)
        backend = Sandbox(self.store.root, config).backend()
        resolved["sandbox"]["backend"] = backend
        identity = {"build": BUILD_ID, "backend": backend}
        if backend != "docker":
            return resolved, None
        image = config["sandbox"]["image"]
        inspected = run_process(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=10)
        image_id = inspected["stdout"].strip()
        if inspected["exit_code"] or inspected["error"] or not DOCKER_IMAGE_ID.fullmatch(image_id):
            return resolved, None
        resolved["sandbox"]["image"] = image_id
        identity["image_id"] = image_id
        return resolved, identity

    def execution_identity(self, config):
        """Public execution environment identity for cross-run evaluation reuse."""
        return self._execution_environment(config)[1]

    def _cache_get(self, scope, key):
        if not key:
            return None
        entry = self.store.setting("evaluation-baseline-entry:" + scope + ":" + key)
        if not entry:
            # One-time compatibility for caches written before per-key entries.
            entries = self.store.setting("evaluation-baseline:" + scope, {})
            entry = entries.get(key) if isinstance(entries, dict) else None
        return copy.deepcopy(entry["rows"]) if entry and isinstance(entry.get("rows"), list) else None

    def _cache_put(self, scope, key, rows):
        """Best-effort baseline cache write for cross-run reuse.

        The cache only accelerates later evaluations, so a full disk, exhausted
        connection capacity or a read-only state directory must not discard an
        evaluation whose checks already finished. Failures are returned to the
        caller to record in the report instead of escaping.
        """
        if not key:
            return None
        # Execution-layer failures leave no trustworthy baseline to reuse, and a
        # failed check whose stderr reports a missing executable means the
        # environment was unavailable. A check that passed can still mention
        # that text (Go's os/exec reports absent tools this way), so only
        # non-passing rows may veto the whole write.
        if any(row.get("error") or
               (not row.get("passed") and UNAVAILABLE_OUTPUT.search(row.get("stderr") or ""))
               for row in rows):
            return None
        compact = []
        for row in rows:
            item = {field: value for field, value in row.items() if field != "stdout"}
            if isinstance(item.get("artifacts"), dict):
                item["artifacts"] = {
                    name: ({field: artifact[field] for field in CACHE_ARTIFACT_FIELDS if field in artifact}
                           if isinstance(artifact, dict) else artifact)
                    for name, artifact in item["artifacts"].items()}
            item["environment_error"] = environment_failure(row)
            if item.get("stderr"):
                item["stderr"] = item["stderr"][-CACHE_STDERR_LIMIT:]
            item["cached"] = True
            compact.append(item)
        try:
            # A CAS upsert per key prevents concurrent project checks from
            # dropping each other's independently computed cache entries.
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT value FROM settings WHERE key=?",
                                 ("evaluation-baseline-entry:" + scope + ":" + key,)).fetchone()
                try:
                    previous = json.loads(row["value"]) if row and row["value"] else None
                except (TypeError, ValueError):
                    previous = None
                if previous and previous.get("at", 0) > time.time() - 60:
                    return None
                db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)",
                           ("evaluation-baseline-entry:" + scope + ":" + key,
                            encode({"rows": compact, "at": time.time()})))
            entries = self.store.query(
                "SELECT key,value FROM settings WHERE key>=? AND key<? ORDER BY key",
                ("evaluation-baseline-entry:" + scope + ":", "evaluation-baseline-entry:" + scope + ";"))
            if len(entries) > BASELINE_CACHE_LIMIT:
                def _entry_at(item):
                    try:
                        value = json.loads(item["value"] or "{}")
                    except (TypeError, ValueError):
                        value = {}
                    return value.get("at", 0) if isinstance(value, dict) else 0
                stale = sorted(entries, key=_entry_at)
                for item in stale[:len(entries) - BASELINE_CACHE_LIMIT]:
                    self.store.execute("DELETE FROM settings WHERE key=?", (item["key"],))
        except (sqlite3.Error, OSError) as exc:
            # Cache writes are an optimization; cancellation still propagates.
            return {"state": "failed", "reason": type(exc).__name__ + ": " + str(exc)}
        return None

    @staticmethod
    def _seed_target(target, seeds, config, clear=False):
        if not seeds:
            return
        from .environment import restore
        if clear:
            for relative in config["environment"]["seed_paths"]:
                seeded = target / relative
                if not seeded.exists() and not seeded.is_symlink():
                    continue
                if seeded.is_symlink() or not seeded.is_dir():
                    # 候选在 seed 路径留下的普通文件/符号链接按清除语义移除；
                    # 只有真实目录才允许 rmtree，否则抛 NotADirectoryError。
                    seeded.unlink()
                else:
                    shutil.rmtree(seeded)
        restore(seeds, target, config)

    def _standard_stage(self, label, source, baseline, candidate, checks, directory, config, cancel,
                        overlay, seeds, hidden, test_first_files=(), test_first_check=None, run_checks=None,
                        changed_files=(), sealed_samples=()):
        target = copy_source(source, Path(directory) / label, state=self.store.root)
        self._seed_target(target, seeds, config, clear=True)
        harness = candidate if label == "candidate_full" else baseline
        protected = freeze_harness(harness, target, checks, state=self.store.root)
        if label == "baseline" and test_first_files:
            protected.extend(_overlay_added_tests(candidate, target, test_first_files))
        elif label in {"candidate", "candidate_full"} and test_first_files:
            for relative in test_first_files:
                path = target / relative
                if path.is_symlink() or not path.is_file():
                    raise RuntimeError("Added regression test is not a new regular file")
                protected.append(path)
        if overlay:
            from .process import scrub_tree
            scrub_tree(overlay)
            for parent, dirs, files in os.walk(overlay, followlinks=False):
                for name in files:
                    src = Path(parent) / name
                    dst = target / src.relative_to(overlay)
                    if dst.is_symlink() or any(p.is_symlink() for p in dst.parents):
                        raise RuntimeError("Symlink overlaps evaluation overlay")
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                    protected.append(dst)
        sandbox = Sandbox(self.store.root, config)
        for setup in config["environment"]["setup"]:
            result = sandbox.check(setup, target, cancel, protected, hidden)
            if result["exit_code"] or result["error"]:
                return {"setup": result}
        effective_checks = (_full_checks(checks, target, check_detection_enabled(config))
                            if label == "candidate_full" else list(checks))
        if run_checks is not None:
            # The supplementary stage executes only checks that the candidate
            # stage did not run; the configured checks are reused from there.
            effective_checks = [check for check in effective_checks if check in run_checks]
        candidate_stage = label in {"candidate", "candidate_full"}
        execution_order = effective_checks
        if candidate_stage and changed_files and len(effective_checks) > 1:
            graph = code_graph.build_graph(target, priority=changed_files)
            execution_order, _ = diagnostics.prioritize_checks(
                effective_checks, changed_files=changed_files, graph=graph)
        positions = {id(check): index for index, check in enumerate(effective_checks)}
        rows = []
        failures = []
        for check in execution_order:
            result = check_with_fresh_artifacts(sandbox, check, target, cancel, protected, hidden)
            text = result["stdout"] + result["stderr"]
            empty = empty_test_run(text)
            result["passed"] = result["exit_code"] == 0 and not result["error"] and not empty
            result["empty_tests"] = empty
            result["test_summary"] = (structured_test_summary(text) or junit_test_summary(text) or
                                      clarity_test_summary(text))
            result["test_identities"] = test_identities(text)
            if candidate_stage and not result["passed"]:
                failures.extend((positions[id(check)], f.to_dict()) for f in diagnostics.extract_failures(
                    result, changed_files=changed_files or (), protected=sealed_samples, evidence_ref=label))
            rows.append(result)
        # Keep the existing report's spec order even when execution was reprioritized.
        rows = [row for _, row in sorted(zip(execution_order, rows), key=lambda pair: positions[id(pair[0])])]
        outcome = {"rows": rows}
        if candidate_stage:
            clean = feedback_redactor(sealed_samples)
            outcome["check_priority_order"] = [clean(check.get("name"), 200) for check in execution_order]
            outcome["failures"] = [failure for _, failure in failures]
            outcome["failure_row_indices"] = [index for index, _ in failures]
        if test_first_check is not None and label in {"baseline", "candidate"}:
            outcome["test_first_rows"] = []
            for check in test_first_check if isinstance(test_first_check, list) else [test_first_check]:
                focused = sandbox.check(check, target, cancel, protected, hidden)
                focused.setdefault("cwd", check.get("cwd") or ".")
                focused_text = focused["stdout"] + focused["stderr"]
                focused["empty_tests"] = empty_test_run(focused_text)
                focused["passed"] = focused["exit_code"] == 0 and not focused["error"] and not focused["empty_tests"]
                outcome["test_first_rows"].append(focused)
        return outcome

    def _acceptance_stage(self, label, source, baseline, acceptance, directory, config, cancel, seeds, hidden):
        from .config import relative_path
        target = copy_source(source, Path(directory) / label, state=self.store.root)
        if (target / ".rsi-acceptance").exists():
            raise RuntimeError("Candidate overlaps independent acceptance namespace")
        protected = freeze_harness(baseline, target, acceptance["checks"], state=self.store.root)
        for item in acceptance["spec"]["files"]:
            dst = target / relative_path(item["path"])
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(item["content"], encoding="utf-8")
            protected.append(dst)
        # 独立验收复用了 seed 路径：候选写入该路径时按 seed 独占语义清除后还原，
        # 否则 restore() 抛 RuntimeError 会逃出评估而不是给出结构化结论。
        self._seed_target(target, seeds, config, clear=True)
        sandbox = Sandbox(self.store.root, config)
        for setup in config["environment"]["setup"]:
            result = sandbox.check(setup, target, cancel, protected, hidden)
            if result["exit_code"] or result["error"]:
                return {"setup": result}
        contract = acceptance.get("contract")
        rounds = (None,)
        if isinstance(contract, dict) and contract.get("measurement_mode") == HOST_REPETITIONS:
            repeats = contract.get("repetitions")
            if type(repeats) is not int or not 3 <= repeats <= 100:
                return {"rows": []}
            rounds = range(1, repeats + 1)
        rows = []
        for repetition in rounds:
            for check in acceptance["checks"]:
                result = check_with_fresh_artifacts(sandbox, check, target, cancel, protected, hidden)
                if repetition is not None:
                    # Attach provenance after the sandboxed command returns, outside its stdout.
                    result["performance_repetition"] = repetition
                text = result["stdout"] + result["stderr"]
                result["passed"] = result["exit_code"] == 0 and not result["error"] and not empty_test_run(text)
                result["test_identities"] = test_identities(text)
                rows.append(result)
        return {"rows": rows}

    @staticmethod
    def _run_stages(stages, limit, stop=None, on_result=None):
        """Run stages, handing each finished outcome to ``on_result`` at once.

        The callback runs in the calling thread, so callers persist partial
        evidence before a later stage fails or is cancelled.
        """
        if not stages:
            return {}
        workers = min(3, max(1, limit), len(stages))
        if workers == 1 or len(stages) == 1:
            results = {}
            for label, task in stages.items():
                results[label] = task()
                if on_result:
                    on_result(label, results[label])
            return results
        results = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers,
                                                   thread_name_prefix="rsi-eval") as pool:
            futures = {pool.submit(task): label for label, task in stages.items()}
            try:
                for future in concurrent.futures.as_completed(futures):
                    label = futures[future]
                    results[label] = future.result()
                    if on_result:
                        on_result(label, results[label])
            except Exception:
                if stop:
                    stop.set()
                for future in futures:
                    future.cancel()
                raise
        return results

    def evaluate_acceptance_baseline(self, baseline, acceptance, directory, config, cancel=None, seeds=None,
                                     cache_scope=None, cache_base=None, environment_digest=None):
        """Run the sealed baseline acceptance early, optionally in parallel with implementation."""
        execution_config, execution_identity = (
            self._execution_environment(config) if cache_scope and cache_base else (config, None))
        key = self._cache_key(cache_scope, cache_base, acceptance["checks"], execution_config,
                              environment_digest, execution_identity, acceptance.get("hash"))
        if acceptance.get("change_kind") == "performance":
            key = None
        cached = self._cache_get(cache_scope, key)
        if cached is not None:
            return {"rows": cached, "execution_environment": execution_identity}
        hidden = [row["path"] for row in self.store.query("SELECT path FROM projects")]
        outcome = self._acceptance_stage("acceptance_baseline", baseline, baseline, acceptance, directory,
                                         execution_config, cancel, seeds, hidden)
        if "setup" in outcome:
            return {"decision": "insufficient_evidence",
                    "reason": "Independent acceptance environment preparation failed",
                    "setup": outcome["setup"], "rows": [],
                    "execution_environment": execution_identity}
        self._cache_put(cache_scope, key, outcome["rows"])
        return {**outcome, "execution_environment": execution_identity}

    def evaluate_frozen(self, baseline, candidate, checks, directory, config, cancel, *, overlay=None):
        """Build a separate judge tree. Candidate tests and manifests never define the paired metric."""
        tree = copy_source(candidate, Path(directory) / "judge-input", state=self.store.root)
        freeze_harness(baseline, tree, checks, state=self.store.root)
        for parent, dirs, files in os.walk(tree, followlinks=False):
            for name in files:
                target = Path(parent) / name
                path = target.relative_to(tree)
                if (test_path(path) or _test_data_path(path)) and not (Path(baseline) / path).exists():
                    target.unlink()
        seeds = Path(directory).parent / "dependencies"
        return self.evaluate(baseline, tree, checks, directory, {**config, "detected_checks": False}, cancel,
                             overlay=overlay, seeds=seeds if seeds.is_dir() else None, changed_files=[])

    def evaluate(self, baseline, candidate, checks, directory, config, cancel=None, overlay=None, seeds=None,
                 acceptance=None, acceptance_baseline=None, cache_scope=None, cache_base=None,
                 environment_digest=None, test_first=False, test_first_kind="behavior", changed_files=None, required_test_ids=None):
        from .resources import execution_resources
        exclusive = acceptance and acceptance.get("change_kind") == "performance"
        with execution_resources.acquire(exclusive=True, cancel=cancel, priority="benchmark") if exclusive else contextlib.nullcontext():
            return self._evaluate(baseline, candidate, checks, directory, config, cancel, overlay, seeds,
                                  acceptance, acceptance_baseline, cache_scope, cache_base,
                                  environment_digest, test_first, test_first_kind, changed_files, required_test_ids)

    def _evaluate(self, baseline, candidate, checks, directory, config, cancel=None, overlay=None, seeds=None,
                  acceptance=None, acceptance_baseline=None, cache_scope=None, cache_base=None,
                  environment_digest=None, test_first=False, test_first_kind="behavior", changed_files=None, required_test_ids=None):
        """Persist one report for every exit path, then hand the decision back.

        Early refusals and stage-ledger failures used to return without writing
        anything; one write point keeps every return inspectable.
        """
        report_state = {"checks": {}, "execution_environment": None}
        try:
            data = self._evaluate_stages(baseline, candidate, checks, directory, config, cancel, overlay, seeds,
                                         acceptance, acceptance_baseline, cache_scope, cache_base,
                                         environment_digest, test_first, test_first_kind, changed_files,
                                         report_state=report_state, required_test_ids=required_test_ids)
        except Exception as exc:
            try:
                write_evaluation_report(directory, {
                    "decision": "insufficient_evidence",
                    "reason": "Evaluation cancelled" if isinstance(exc, Cancelled)
                    else "Evaluation interrupted: " + str(exc),
                    "interrupted": True, **report_state})
            except OSError:
                pass
            raise
        # 取消/中断路径自己在写盘前标 true；其余出口（含早退）一律标 false。
        data.setdefault("interrupted", False)
        write_evaluation_report(directory, data)
        return data

    def _evaluate_stages(self, baseline, candidate, checks, directory, config, cancel=None, overlay=None, seeds=None,
                         acceptance=None, acceptance_baseline=None, cache_scope=None, cache_base=None,
                         environment_digest=None, test_first=False, test_first_kind="behavior", changed_files=None,
                         report_state=None, required_test_ids=None):
        stage_stop = threading.Event()
        original_cancel = cancel
        cancel = lambda: stage_stop.is_set() or bool(original_cancel and original_cancel())
        if not checks:
            return {"decision": "insufficient_evidence",
                    "reason": "No executable acceptance checks. Configure checks before delivery.", "checks": {}}
        results = report_state["checks"] if report_state is not None else {}
        hidden = [row["path"] for row in self.store.query("SELECT path FROM projects")]
        execution_config, execution_identity = (
            self._execution_environment(config) if cache_scope and cache_base else (config, None))
        if report_state is not None:
            report_state["execution_environment"] = execution_identity
        if changed_files is None:
            changed_files = _changed_files(candidate)
            if changed_files is None and _is_repository(candidate):
                # Committed history cannot recover an unreadable worktree delta.
                changed_files = False
            elif not changed_files and _is_repository(candidate) and not _is_repository(baseline):
                # A clean repository alone does not prove equality with a tree
                # whose baseline commit cannot be identified.
                changed_files = False
        if changed_files is not False and _is_repository(baseline) and _is_repository(candidate):
            # A candidate may contain both committed and uncommitted changes.
            # The supplied/discovered worktree paths cannot establish that the
            # committed part left the baseline harness untouched.
            committed = _committed_changes(baseline, candidate)
            if committed is False:
                changed_files = False
            elif committed:
                changed_files = sorted(set(changed_files or ()) | set(committed))
        if changed_files is False:
            # Diff and committed history were both unavailable: the frozen
            # baseline harness may not be reused, and checks cannot prove a
            # pass, so treat the evaluation as insufficient evidence.
            return _write_report(directory, {
                "decision": "insufficient_evidence",
                "reason": "Changed-file evidence is unavailable; harness freeze provenance cannot be established",
                "changed_files_available": False, "checks": {}})
        added_tests = _added_test_files(candidate, baseline) if test_first else []
        if added_tests is None:
            return _write_report(directory, {
                "decision": "insufficient_evidence",
                "reason": "Added-test evidence is unavailable", "checks": {}})
        existing_test_files = ([path for path in git(baseline, "ls-files", "-z").split("\0") if path and test_path(path)]
                               if test_first else [])
        existing_test_symbols = ({symbol for path in existing_test_files
                                  for symbol in _test_symbols(baseline, path)} if test_first else set())
        regression_test_symbols = ([symbol for path in added_tests for symbol in _test_symbols(candidate, path)
                                   if symbol not in existing_test_symbols] if test_first else [])
        full_checks = _full_checks(checks, candidate, check_detection_enabled(config))
        changed_harness = _changed_harness(changed_files or [], full_checks, baseline, added_tests)
        # Without a repository the harness comparison cannot prove that the
        # candidate did not rewrite tests, so compare the files that the
        # configured checks actually execute.
        harness_differs = changed_harness or _harness_differs(baseline, candidate, full_checks)
        # Opt-in affected-check scheduling: the candidate stage runs only the
        # checks the dependency graph selects for the changed paths, and the
        # full candidate stage re-runs the remaining checks on the same
        # candidate so the executed check surface never shrinks. Any
        # uncertainty (invalid graph, unknown path, unavailable diff, harness
        # drift) leaves the complete set, which is behaviorally identical to
        # scheduling being off.
        scheduled = None
        if not harness_differs and not overlay and not test_first:
            graph = scheduling_scope(config, acceptance, changed_files)
            if graph is not None:
                affected = affected_checks(changed_files or [], full_checks, graph)
                if affected != full_checks:
                    scheduled = affected
        additions = (full_checks if harness_differs else
                     [check for check in full_checks if check not in checks])
        if scheduled is not None:
            additions = [check for check in full_checks if check not in scheduled]
        if test_first and changed_harness:
            return _write_report(directory, {
                "decision": "insufficient_evidence",
                "reason": "Test-first proof cannot modify the existing test harness", "checks": {}})
        test_first_check = None
        if test_first:
            if not 1 <= len(added_tests) <= 8:
                return _write_report(directory, {
                    "decision": "insufficient_evidence",
                    "reason": "Test-first proof requires 1..8 new regression test files", "checks": {}})
            test_first_check = [_isolated_test_check(checks, baseline, filename, regression_test_symbols) for filename in added_tests]
            if any(check is None for check in test_first_check):
                return _write_report(directory, {
                    "decision": "insufficient_evidence",
                    "reason": "Configured test runner cannot execute the new regression test in isolation",
                    "checks": {}})
        reuse_full = (changed_files is not None and full_checks == list(checks) and not overlay and
                      not changed_harness and scheduled is None)
        baseline_key = None if test_first or overlay else self._cache_key(
            cache_scope, cache_base, checks, execution_config, environment_digest, execution_identity)
        cached_baseline = self._cache_get(cache_scope, baseline_key)
        if cached_baseline is not None:
            results["baseline"] = cached_baseline
        acceptance_key = self._cache_key(cache_scope, cache_base, acceptance["checks"], execution_config,
                                         environment_digest, execution_identity,
                                         acceptance.get("hash")) if acceptance else None
        if acceptance and acceptance.get("change_kind") == "performance":
            acceptance_key = None
        cached_acceptance = None
        acceptance_identity_matches = (
            acceptance_baseline is not None and
            acceptance_baseline.get("execution_environment") == execution_identity)
        if acceptance and acceptance_identity_matches:
            if acceptance_baseline.get("decision") == "insufficient_evidence":
                results["acceptance_baseline"] = []
            else:
                results["acceptance_baseline"] = acceptance_baseline.get("rows", [])
        elif acceptance:
            cached_acceptance = self._cache_get(cache_scope, acceptance_key)
            if cached_acceptance is not None:
                results["acceptance_baseline"] = cached_acceptance
        if (acceptance and acceptance_identity_matches and
                acceptance_baseline.get("decision") == "insufficient_evidence"):
            return {"decision": "insufficient_evidence", "reason": acceptance_baseline["reason"],
                    "setup": acceptance_baseline.get("setup"), "checks": results,
                    "execution_environment": execution_identity}
        stages = {}
        if "baseline" not in results:
            stages["baseline"] = lambda: self._standard_stage(
                "baseline", baseline, baseline, candidate, checks, directory, execution_config, cancel, overlay,
                seeds, hidden, added_tests if test_first else (), test_first_check)
        if acceptance and "acceptance_baseline" not in results:
            physical = "acceptance_baseline"
            if acceptance_baseline is not None:
                physical += "_" + fingerprint({
                    "current": execution_identity,
                    "early": acceptance_baseline.get("execution_environment"),
                    "nonce": time.time_ns()})[:12]
            stages["acceptance_baseline"] = lambda: self._acceptance_stage(
                physical, baseline, baseline, acceptance, directory, execution_config, cancel, seeds, hidden)
        contract = acceptance.get("contract") if acceptance else None
        graph = contract.get("check_dependencies") if isinstance(contract, dict) else None
        replay_started = time.monotonic() if graph else None
        sealed_samples = protected_literals(acceptance.get("spec", {}).get("files", ())) if acceptance else ()
        stages["candidate"] = lambda: self._standard_stage(
            "candidate", candidate, baseline, candidate, scheduled if scheduled is not None else checks,
            directory, execution_config, cancel, overlay, seeds, hidden,
            added_tests if test_first else (), test_first_check,
            changed_files=changed_files, sealed_samples=sealed_samples)
        if not reuse_full:
            stages["candidate_full"] = lambda: self._standard_stage(
                "candidate_full", candidate, baseline, candidate, full_checks, directory, execution_config, cancel,
                overlay, seeds, hidden, added_tests if test_first else (), run_checks=additions,
                changed_files=changed_files, sealed_samples=sealed_samples)
        if acceptance:
            stages["acceptance_candidate"] = lambda: self._acceptance_stage(
                "acceptance_candidate", candidate, baseline, acceptance, directory, execution_config, cancel,
                seeds, hidden)
        # Benchmarks have exclusive process-wide access; ordinary checks share
        # the global execution capacity while retaining stage concurrency.
        interim_failures = []

        def checkpoint_stage(label, stage_outcome):
            # 每个阶段一完成就刷新报告：后续阶段被取消或崩溃时，已完成的证据
            # 仍在磁盘上；最终的完整报告会覆盖这份 interim 文档。
            if "setup" in stage_outcome:
                return
            results[label] = stage_outcome["rows"]
            if replay_started is not None and label in {"candidate", "candidate_full"}:
                available = time.monotonic() - replay_started
                for row in results[label]:
                    row["verdict_available_seconds"] = available
            if "test_first_rows" in stage_outcome:
                results["test_first_" + label] = stage_outcome["test_first_rows"]
            try:
                write_evaluation_report(directory, {
                    "decision": "insufficient_evidence", "reason": "Evaluation in progress",
                    "interrupted": False, "checks": results,
                    "execution_environment": execution_identity})
            except OSError as exc:
                # 中间快照尽力而为：磁盘满不能中止仍在产出证据的阶段。
                interim_failures.append(type(exc).__name__ + ": " + str(exc))

        outcomes = self._run_stages(stages, 1 if acceptance and acceptance.get("change_kind") == "performance"
                                    else int(config.get("limits", {}).get("concurrency", 1)),
                                    stop=stage_stop, on_result=checkpoint_stage)
        for label in ["baseline", "acceptance_baseline", "candidate", "candidate_full", "acceptance_candidate"]:
            if label not in outcomes:
                continue
            outcome = outcomes[label]
            if "setup" in outcome:
                return {"decision": "insufficient_evidence",
                        "reason": "Independent acceptance environment preparation failed"
                        if label.startswith("acceptance") else "Isolated dependency preparation failed",
                        "setup": outcome["setup"], "checks": results,
                        "execution_environment": execution_identity}
            results[label] = outcome["rows"]
            if "test_first_rows" in outcome:
                results["test_first_" + label] = outcome["test_first_rows"]
        if reuse_full:
            results["candidate_full"] = list(results.get("candidate", []))
        elif "candidate_full" in results:
            # Keep full_checks order: reused checks come from the candidate
            # stage, supplement checks from this stage. Names repeat across
            # nested modules, so pair them with argv and cwd.
            own = {check_identity(row): row for row in results["candidate_full"]}
            previous = {check_identity(row): row for row in results.get("candidate", [])}
            merged = [own.get(check_identity(check)) or previous.get(check_identity(check)) for check in full_checks]
            results["candidate_full"] = [row for row in merged if row]
        cache_failures = []
        if cached_baseline is None and "baseline" in results:
            failure = self._cache_put(cache_scope, baseline_key, results["baseline"])
            if failure:
                cache_failures.append({**failure, "stage": "baseline"})
        if acceptance and "acceptance_baseline" in outcomes:
            failure = self._cache_put(cache_scope, acceptance_key, results["acceptance_baseline"])
            if failure:
                cache_failures.append({**failure, "stage": "acceptance_baseline"})
        passing = all(row["passed"] for label in ["candidate", "candidate_full", "acceptance_candidate"]
                      for row in results.get(label, []))
        unavailable = any(not row["passed"] and UNAVAILABLE_OUTPUT.search(row["stderr"])
            for label in ["candidate", "candidate_full", "acceptance_candidate"] for row in results.get(label, []))
        data = {"decision": "insufficient_evidence" if unavailable else "pass" if passing else "fail",
                "reason": "Regression and full candidate checks passed" if passing else "Candidate failed independent checks",
                "harness_hash": fingerprint(checks), "candidate_full_reused": reuse_full, "checks": results,
                "execution_environment": execution_identity,
                "host_tools": host_tool_versions(checks, execution_identity)}
        data["check_priority_order"] = {}
        data["failures"] = []
        baseline_status = {check_identity(row): "passed" if row.get("passed") else "failed"
                           for row in results.get("baseline", [])}
        for label in ("candidate", "candidate_full"):
            outcome = outcomes.get(label, {})
            if "check_priority_order" in outcome:
                data["check_priority_order"][label] = outcome["check_priority_order"]
            for index, failure in zip(outcome.get("failure_row_indices", ()), outcome.get("failures", ())):
                identity = check_identity(outcome["rows"][index])
                data["failures"].append({**failure, "baseline_status": baseline_status.get(identity, "unknown")})
        if interim_failures:
            # Interim snapshots are best effort; keep the failed writes visible
            # on the complete report instead of only in the process log.
            data["report_write"] = {"state": "failed", "reason": "; ".join(interim_failures)}
        if cache_failures:
            # The baseline cache only accelerates later runs; record the failed
            # write so it stays observable without changing the decision.
            data["cache_write"] = {
                "state": "failed",
                "reason": "; ".join(item["reason"] for item in cache_failures),
                "stages": [item["stage"] for item in cache_failures]}
        if seeds:
            from .process import scrub_tree
            scrub_tree(seeds)
        if graph:
            data["check_dependency_analysis"] = {
                "affected": [row["name"] for row in affected_checks(changed_files, full_checks, graph)],
                "scheduled": [row["name"] for row in scheduled] if scheduled is not None else None,
                "time_basis": "shared_evaluation_dispatch_monotonic_seconds",
                "execution": "full_checks_retained_until_graph_is_independently_validated"}
        if acceptance:
            from .workflow import improvement
            data["improvement"] = improvement(results, acceptance)
            if passing and data["improvement"]["decision"] != "pass":
                data.update(decision="insufficient_evidence", reason="Checks passed but task-specific improvement is unproven")
            data["acceptance_hash"] = acceptance["hash"]
            data["criteria"] = acceptance["criteria"]
            data["coverage"] = [{"name": check["name"], "criteria": check["criteria"]} for check in acceptance["spec"]["checks"]]
            data["contract"] = acceptance.get("contract")
        elif test_first:
            from .workflow import improvement
            data["improvement"] = improvement(results, {
                "mode": "test_first", "change_kind": test_first_kind, "regression_test_files": added_tests,
                "existing_test_files": existing_test_files, "regression_test_symbols": regression_test_symbols})
            if passing and data["improvement"]["decision"] != "pass":
                data.update(decision="insufficient_evidence",
                            reason="Checks passed but the new regression test did not prove the planned change")
        required = contract.get("required_test_ids") if isinstance(contract, dict) else required_test_ids
        if required:
            data["test_identity_verification"] = verify_test_identities(named_test_rows(results), required)
            if not data["test_identity_verification"]["valid"]:
                data.update(decision="insufficient_evidence", reason="Required regression test IDs were not executed")
        if unavailable:
            data["reason"] = "Required check executable is unavailable; candidate remains unverified"
        try:
            controls = validation_controls(execution_config)
        except ValueError as exc:
            data["controls"] = {"decision": "insufficient_evidence", "reason": str(exc), "controls": []}
            data.update(decision="insufficient_evidence", reason="Invalid host validation controls: " + str(exc))
            controls = []
        if controls:
            if data["decision"] == "pass":
                control_dir = Path(directory) / "controls"
                if control_dir.exists():
                    control_dir = Path(directory) / ("controls-" + str(time.time_ns()))
                try:
                    outcome = self.validate_controls(candidate, checks, controls, control_dir,
                                                     execution_config, cancel, seeds=seeds,
                                                     baseline=baseline, hidden=hidden)
                except ValueError as exc:
                    outcome = {"decision": "insufficient_evidence", "reason": str(exc), "controls": []}
                data["controls"] = outcome
                if outcome["decision"] != "pass":
                    data.update(decision="insufficient_evidence",
                                reason="Host counterexample controls were not detected: " +
                                       (outcome.get("reason") or "control validation failed"))
            else:
                data["controls"] = {"decision": "not_run", "reason": "Candidate checks did not pass",
                                    "controls": []}
        return data
