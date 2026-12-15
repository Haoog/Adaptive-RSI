"""服务会话、认证、异常及备份资源边界的真实 HTTP 回归。"""
import ast
import base64
import concurrent.futures
import fcntl
import hashlib
import http.client
import io
import json
import os
import runpy
import sqlite3
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import quote

from adaptive_rsi.catalog import CatalogError
from adaptive_rsi.operations import Operations
from adaptive_rsi.server import CSRF_HEADER, Handler, Server
from adaptive_rsi.store import MAX_CONNECTIONS, POOL_SIZE, Store


class LinuxInstallerReportingTest(unittest.TestCase):
    def test_both_linux_installers_require_an_idle_service_and_confirm_the_installed_build(self):
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tools = root / "tools"
            tools.mkdir()

            def shim(name, body):
                path = tools / name
                path.write_text("#!/usr/bin/env bash\nset -eu\n" + body + "\n")
                path.chmod(0o755)

            shim("uname", "echo Linux")
            shim("systemctl", """case "$2:$TEST_HEALTH" in
              list-units:busy) echo 'adaptive-rsi.service loaded active running Adaptive RSI' ;;
              list-units:unknown) exit 9 ;;
              list-units:ready) echo 'adaptive-rsi.service loaded inactive dead Adaptive RSI' ;;
              list-jobs:queued) echo '10 adaptive-rsi.service start waiting' ;;
              list-units:*|list-jobs:*) exit 0 ;;
              *) exit 9 ;;
            esac""")
            shim("docker", 'echo docker >> "$TEST_MUTATIONS"')
            shim("gh", "exit 0")
            shim("git", "exit 0")
            shim("unzip", """[[ "$TEST_HEALTH" == fresh ]]
            mkdir -p "$4/adaptive-rsi/adaptive_rsi"
            cp "$TEST_BUILD_SOURCE" "$4/adaptive-rsi/adaptive_rsi/build.py"
            """)
            shim("shasum", '[[ "$TEST_HEALTH" == fresh && "$*" == "-a 256 -c adaptive-rsi-1.2.3-plugin.zip.sha256" ]]')
            shim("curl", """echo curl >> "$TEST_MUTATIONS"
            while (( $# )); do
              if [[ "$1" == -o ]]; then
                [[ "$TEST_HEALTH" == fresh ]]
                touch "$2"
                exit
              fi
              shift
            done
            printf '%s' '{"tag_name":"v1.2.3"}'""")
            shim("python3", """case "$1" in
              -m) mkdir -p "$3/bin"; ln -s /usr/bin/true "$3/bin/python" ;;
              -c|-I) exec "$TEST_PYTHON" "$@" ;;
              -) if [[ $# == 3 ]]; then exec "$TEST_PYTHON" "$TEST_PROBE" "$2" "$3"; fi
                 exec "$TEST_PYTHON" "$@" ;;
              *) exit 9 ;;
            esac""")
            probe = root / "probe.py"
            probe.write_text("""
import http.client
import io
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

source = sys.stdin.read()
now = 0.0
mode = os.environ['TEST_HEALTH']
read_text = Path.read_text

def read(path, *args, **kwargs):
    if path == Path('/proc/42/cgroup'):
        return '0::/another-unit\\n' if mode == 'foreign' else '0::/adaptive-rsi.service\\n'
    return read_text(path, *args, **kwargs)

def sleep(delay):
    global now
    now += delay

def systemd(args, **kwargs):
    if args[0] == 'loginctl':
        return subprocess.CompletedProcess(args, 0, stdout=os.environ['TEST_LINGER'])
    assert args[0] == 'systemctl', args
    if 'show' in args:
        return subprocess.CompletedProcess(args, 0, stdout='ActiveState=active\\nMainPID=99\\nControlGroup=/adaptive-rsi.service\\n')
    assert 'daemon-reload' in args or ('enable' in args and '--no-block' in args), args
    return subprocess.CompletedProcess(args, 0, stdout='')

class Health:
    def __init__(self, host, port, timeout):
        assert (host, port) == ('127.0.0.1', 6123)
        assert 0 < timeout <= 2

    def request(self, method, path, headers):
        assert (method, path, headers) == ('GET', '/api/health', {'Cookie':'fixture=private'})
        if os.environ['TEST_HEALTH'] == 'unavailable':
            raise ConnectionRefusedError()

    def getresponse(self):
        assert mode != 'foreign'
        build = 'stale-build' if mode == 'stale' else os.environ['TEST_BUILD']
        response = io.BytesIO(('{{"pid":42,"build":"{}"}}'.format(build)).encode())
        response.status = 200
        return response

    def close(self):
        pass

with patch.object(subprocess, 'run', side_effect=systemd), patch.object(time, 'monotonic', lambda: now), \
     patch.object(time, 'sleep', side_effect=sleep), patch.object(http.client, 'HTTPConnection', Health), \
     patch.object(Path, 'read_text', read):
    exec(compile(source, '<installer health probe>', 'exec'))
""")
            for entry in ("install-server.sh", "remote-install.sh"):
                modes = ("busy", "queued", "unknown", "locked", "managed", "unavailable", "stale", "foreign", "ready")
                if entry == "remote-install.sh":
                    modes += ("fresh",)
                for health in modes:
                    with self.subTest(entry=entry, health=health):
                        home = root / (entry + "-" + health)
                        share = home / ".local/share"
                        state = share / "adaptive-rsi"
                        state.mkdir(parents=True)
                        (state / "server.json").write_text(json.dumps({
                            "local_origin": "http://127.0.0.1:6123", "pid": 42,
                            "cookie": "fixture", "token": "private",
                        }))
                        package = share / "adaptive-rsi-installations/1.2.3/adaptive_rsi"
                        package.mkdir(parents=True)
                        build_source = repo / "adaptive_rsi/build.py"
                        (package / "build.py").write_bytes(build_source.read_bytes())
                        build_source = package / "build.py" if entry == "remote-install.sh" else build_source
                        expected = runpy.run_path(str(build_source))["BUILD_ID"]
                        if health == "fresh":
                            (package / "build.py").unlink()
                            package.rmdir()
                            package.parent.rmdir()
                        mutation_log = home / "mutations"
                        if health == "managed":
                            (state / "installations").mkdir()
                            (state / "installations/active.json").write_text("{}")
                        ready = health in ("ready", "fresh")
                        linger = "yes" if ready else "no"
                        env = {**os.environ, "PATH": str(tools) + ":/usr/bin:/bin", "HOME": str(home),
                               "XDG_DATA_HOME": str(share), "XDG_CONFIG_HOME": str(home / ".config"),
                               "LC_ALL": "C", "LC_MESSAGES": "C", "LANG": "en_US.UTF-8",
                               "TEST_PROBE": str(probe), "TEST_PYTHON": sys.executable,
                               "TEST_HEALTH": health, "TEST_LINGER": linger,
                               "TEST_BUILD": expected, "TEST_MUTATIONS": str(mutation_log),
                               "TEST_BUILD_SOURCE": str(repo / "adaptive_rsi/build.py")}
                        if ready:
                            env["LC_ALL"] = "en_US.UTF-8"
                        lock_path = state / "runtime.lock"
                        with lock_path.open("a+") as lock:
                            if health == "locked":
                                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                            result = subprocess.run(["bash", str(repo / "scripts" / entry)], env=env,
                                                    capture_output=True, encoding="utf-8", errors="replace", timeout=10)
                        self.assertNotIn("private", result.stdout + result.stderr)
                        if health in ("busy", "queued", "unknown", "locked", "managed"):
                            self.assertEqual(result.returncode, 1, result)
                            self.assertFalse(mutation_log.exists())
                            self.assertFalse((share / "adaptive-rsi-installations/current").exists())
                            self.assertFalse((home / ".config/systemd/user/adaptive-rsi.service").exists())
                            self.assertNotIn("启动请求", result.stdout)
                        elif not ready:
                            self.assertEqual(result.returncode, 1, result.stderr)
                            self.assertIn("systemd 用户服务状态：active", result.stdout)
                            self.assertIn("未确认本次安装的构建正在运行", result.stdout)
                            self.assertIn("linger：未启用", result.stdout)
                        else:
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertIn("systemd user service state: active", result.stdout)
                            self.assertIn("Health check ready", result.stdout)
                            self.assertIn("linger: enabled", result.stdout)
                            if health == "fresh":
                                self.assertTrue((share / "adaptive-rsi-installations/current").is_symlink())
                                self.assertTrue((package / "build.py").is_file())


class ServerHardeningTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "state")
        self.runtime = SimpleNamespace(store=self.store, dispatch_lock=threading.RLock(),
                                       updates=SimpleNamespace(require_ready=lambda: None))
        self.runtime.operations = Operations(self.runtime)
        self.addCleanup(self.runtime.operations.close)
        self.server = Server(self.runtime)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.backups = self.store.root / "backups"
        self.backups.mkdir()
        self.identifier = "a" * 16
        self.backup = self.backups / (self.identifier + ".sqlite3")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.store.close()
        self.temp.cleanup()

    def request(self, path="/api/health", method="GET", body=None, authenticated=True, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        values = {}
        if authenticated:
            values["Cookie"] = self.server.cookie + "=" + self.server.token
        if method == "POST":
            values.update({"Origin": self.server.local_origin, "X-RSI-CSRF": self.server.csrf,
                           "Content-Type": "application/json"})
            body = json.dumps(body or {})
        values.update(headers or {})
        try:
            connection.request(method, path, body=body, headers=values)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_observatory_assets_require_a_session_and_load_in_dependency_order(self):
        status, headers, html = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertIn("style-src 'self'", headers["Content-Security-Policy"])
        self.assertLess(html.index(b'/workspace.css'), html.index(b'/observatory.css'))
        self.assertLess(html.index(b'/app.js'), html.index(b'/visualizations.js'))
        self.assertLess(html.index(b'/visualizations.js'), html.index(b'/observatory.js'))
        web = Path(__file__).resolve().parents[1] / "adaptive_rsi" / "web"
        for name in ("observatory.css", "visualizations.js", "observatory.js"):
            with self.subTest(asset=name):
                self.assertEqual(self.request("/" + name, authenticated=False)[0], 401)
                status, headers, body = self.request("/" + name)
                self.assertEqual(status, 200)
                self.assertIn("css" if name.endswith(".css") else "javascript", headers["Content-Type"])
                self.assertEqual(body, (web / name).read_bytes())

    def test_operation_status_distinguishes_a_missing_operation_from_a_missing_route(self):
        path = "/api/operation?id=" + self.identifier
        status, _, payload = self.request(path)
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(payload), {
            "error": "Operation not found", "error_code": "operation_not_found",
        })

        status, _, payload = self.request("/api/nonexistent-operation-route")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(payload), {"error": "Not found"})

        self.store.execute("INSERT INTO operations VALUES (?,?,?,'{}',?,?)",
                           (self.identifier, "restore-check", "completed", 1, 2))
        status, _, payload = self.request(path)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["state"], "completed")

    def test_update_check_acknowledges_current_pending_state(self):
        pending = {"state": "checking", "busy": False, "current": "fixture"}
        starts = []
        self.runtime.updates.check_async = lambda: starts.append(True) or True
        self.runtime.updates.snapshot = lambda: pending
        status, _, payload = self.request("/api/updates/check", "POST")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {"started": True, "update": pending})
        self.assertEqual(starts, [True])
        self.runtime.updates.check_async = lambda: False
        status, _, payload = self.request("/api/updates/check", "POST")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {"started": False, "update": pending})

    def test_release_retry_preserves_fixed_rejections_and_hides_unknown_errors(self):
        messages = [
            'Post-merge verification must pass for the exact target commit before retrying delivery',
            'A newer deployment owns this target; stale delivery cannot be retried',
            'Only a confirmed failed workflow run can be retried; uncertain dispatches require reconciliation',
        ]
        for message in messages + ['PRIVATE-INTERNAL-ERROR']:
            with self.subTest(message=message):
                def reject(*args):
                    raise ValueError(message)
                self.runtime.retry_release = reject
                status, _, body = self.request('/api/release-retry', 'POST',
                                               {'project': 'p', 'run': 'r', 'kind': 'deploy'})
                payload = json.loads(body)
                self.assertEqual(status, 400)
                self.assertEqual(payload['error'], message if message in messages else 'Invalid request')
                self.assertEqual(payload['error_code'], 'validation_error' if message in messages else 'invalid_request')

    def test_diagnostic_export_requires_consent_and_recomputes_allowlisted_preview(self):
        secret = "private-key-and-source-text"
        self.store.execute("INSERT INTO runs(id,project,state,result) VALUES ('r','p',?,?)",
                           (secret, json.dumps({"failure": {"code": secret}})))
        self.store.put_setting("secret", secret)
        status, _, payload = self.request("/api/diagnostics/preview")
        self.assertEqual(status, 200)
        preview = json.loads(payload)
        self.assertEqual(set(preview), {"format", "version", "created", "included",
                                        "row_counts", "invalid_evidence_count", "sqlite_version"})
        self.assertNotIn(secret, payload.decode())
        status, _, payload = self.request("/api/diagnostics/export", "POST", {"consent": False})
        self.assertEqual(status, 400)
        self.assertNotIn(secret, payload.decode())
        status, _, payload = self.request("/api/diagnostics/export", "POST",
                                          {"consent": True, "preview": {"secret": secret}})
        self.assertEqual(status, 400)
        status, _, payload = self.request("/api/diagnostics/export", "POST", {"consent": True})
        self.assertEqual(status, 200)
        exported = json.loads(payload)
        self.assertEqual(exported["filename"], "adaptive-rsi-diagnostics.json")
        body = json.loads(exported["body"])
        self.assertEqual(set(body), set(preview))
        self.assertNotIn(secret, exported["body"])

    def test_reviewed_diagnostic_snapshot_survives_data_change_until_rotation(self):
        route = "/api/diagnostics/preview?snapshot=true"
        self.assertEqual(self.request(route, authenticated=False)[0], 401)
        status, _, raw = self.request(route)
        self.assertEqual(status, 200)
        preview = json.loads(raw)
        self.assertEqual(set(preview), {"snapshot", "body"})
        self.store.execute("INSERT INTO runs(id,project,state,result) VALUES ('r','p','hidden-text','{}')")
        request = {"consent": True, "snapshot": preview["snapshot"]}
        status, _, raw = self.request("/api/diagnostics/export", "POST", request)
        self.assertEqual(status, 200)
        envelope = json.loads(raw)
        self.assertEqual(envelope["body"], preview["body"])
        self.assertEqual(envelope["bytes"], len(preview["body"].encode()))
        self.assertNotIn("hidden-text", envelope["body"])
        self.assertNotEqual(json.loads(json.loads(self.request(route)[2])["body"])["row_counts"],
                            json.loads(envelope["body"])["row_counts"])
        with patch("adaptive_rsi.server.time.monotonic", return_value=time.monotonic() + 601):
            self.assertEqual(self.request("/api/diagnostics/export", "POST", request)[0], 409)
        self.server.rotate_session()
        status, _, raw = self.request("/api/diagnostics/export", "POST", request)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(raw)["error_code"], "diagnostic_preview_expired")

    def test_recent_backup_operations_recovers_lost_submission_without_exposing_other_results(self):
        self.runtime.stop, self.runtime.wake = threading.Event(), threading.Event()
        started, release = threading.Event(), threading.Event()
        def execute(*args):
            started.set()
            if not release.wait(3):
                raise RuntimeError("test deadline")
            return {"private": "hidden receipt text"}
        self.runtime.operations._execute = execute
        self.addCleanup(release.set)
        self.assertEqual(self.request("/api/operations", authenticated=False)[0], 401)
        capabilities = json.loads(self.request("/api/contract")[2])["descriptor"]["capabilities"]
        self.assertIn("operation-history", capabilities)
        self.assertIn("operations", capabilities)
        request = {"kind": "restore-check", "parameters": {"id": self.identifier}, "reuse_active": True}
        try:
            self.assertEqual(self.request("/api/operations", "POST", request)[0], 200)
            self.assertTrue(started.wait(2))
            # Ignore the creation response, as if the UI never received it.
            rows = json.loads(self.request("/api/operations")[2])["operations"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["backup_id"], self.identifier)
            self.assertEqual(json.loads(self.request("/api/operations", "POST", request)[2])["id"], rows[0]["id"])
            self.store.execute("INSERT INTO operations VALUES ('other','diagnostics','completed','{}',1,2)")
            with tempfile.TemporaryDirectory() as other:
                isolated = Store(Path(other))
                try:
                    independent = Operations(SimpleNamespace(store=isolated))
                    self.assertEqual(independent.recent_backups(), [])
                    independent.close()
                finally:
                    isolated.close()
        finally:
            release.set()
            self.runtime.operations.close()
        recovered = Operations(self.runtime)
        try:
            recovered.recover()
            recent = recovered.recent_backups()
            self.assertEqual([(row["id"], row["state"], row["backup_id"]) for row in recent],
                             [(rows[0]["id"], "completed", self.identifier)])
            self.assertNotIn("hidden receipt text", json.dumps(recent))
        finally:
            recovered.close()

    def test_recent_backup_operations_stay_with_the_source_after_database_restore(self):
        from adaptive_rsi.storage_tools import backup, restore
        self.store.execute("INSERT INTO operations VALUES (?,'restore-check','completed','{}',1,2)",
                           (self.identifier,))
        self.store.execute("INSERT INTO operation_backup_targets VALUES (?,?)", (self.identifier, self.identifier))
        saved = backup(self.store)
        destination = self.root / "restored"
        restore(self.backups / (saved["id"] + ".sqlite3"), destination)
        restored = Store(destination)
        try:
            self.assertIsNone(restored.one("SELECT id FROM operations WHERE id=?", (self.identifier,)))
            self.assertIsNone(restored.one("SELECT operation FROM operation_backup_targets"))
            self.assertEqual(self.runtime.operations.recent_backups()[0]["id"], self.identifier)
        finally:
            restored.close()

    def test_storage_summary_and_usage_have_independent_cost_and_timestamp(self):
        self.backup.write_bytes(b"fixture")
        with patch("adaptive_rsi.storage_tools._cached_digests", side_effect=AssertionError("hashing")), \
                patch("adaptive_rsi.storage_tools.storage_usage", side_effect=AssertionError("storage scan")):
            status, _, raw = self.request("/api/storage?summary=true")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["backups"][0]["id"], self.identifier)
        with patch("adaptive_rsi.storage_tools._cached_digests", side_effect=AssertionError("hashing")):
            status, _, raw = self.request("/api/storage?usage=true")
            self.assertEqual(status, 200)
            usage = json.loads(raw)
            self.assertGreater(usage["scanned_at"], 0)
            self.assertEqual(usage["bytes"]["backups"], 7)
            self.assertEqual(json.loads(self.request("/api/storage?usage=true")[2]), usage)
            with self.server._storage_usage_gate:
                self.assertEqual(self.request("/api/storage?usage=true")[0], 503)

    def test_shutdown_status_exposes_phase_and_remaining_work(self):
        self.runtime.shutdown_status = lambda: {"phase": "workers", "started": 1.0, "ended": None,
                                                "remaining_workers": 2, "remaining_operations": 1,
                                                "maintenance_running": False}
        status, _, payload = self.request("/api/shutdown-status")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {"phase": "workers", "started": 1.0, "ended": None,
                                               "remaining_workers": 2, "remaining_operations": 1,
                                               "maintenance_running": False})
        # The probe must remain readable after the runtime closes its store,
        # because the overlay keeps polling until the process exits.
        self.store.close()
        status, _, payload = self.request("/api/shutdown-status")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["phase"], "workers")

    def test_rotation_is_private_atomic_and_preserves_cookie_contract(self):
        old_token = self.server.token
        status, headers, payload = self.request("/api/session/rotate", "POST")
        self.assertEqual(status, 200)
        result = json.loads(payload)
        self.assertEqual(result, {"url": self.server.url, "csrf": self.server.csrf})
        self.assertIn(self.server.cookie + "=" + self.server.token, headers["Set-Cookie"])
        saved = self.store.root / "server.json"
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(saved.read_text())["token"], self.server.token)
        self.assertNotEqual(old_token, self.server.token)
        self.assertEqual(self.request(headers={"Cookie": self.server.cookie + "=" + old_token})[0], 401)
        self.assertEqual(self.request()[0], 200)

    def test_rotation_failure_preserves_existing_session_and_hides_path(self):
        before = self.server.token, self.server.csrf, self.server.url
        with patch("adaptive_rsi.server.atomic_json", side_effect=OSError("/private/path secret-key")):
            status, _, payload = self.request("/api/session/rotate", "POST")
        self.assertEqual(status, 500)
        self.assertNotIn(b"secret-key", payload)
        self.assertNotIn(b"/private/path", payload)
        self.assertEqual(before, (self.server.token, self.server.csrf, self.server.url))
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.request("/api/session/rotate", "POST")[0], 200)

    def test_concurrent_rotation_does_not_hold_dispatch_lock_and_returns_matching_sessions(self):
        first_response_entered, first_response_finished = threading.Event(), threading.Event()
        waiting_for_session = threading.Event()
        original_respond = Handler.respond

        class ObservedLock:
            def __init__(self, lock):
                self.lock = lock
                self.guard = threading.Lock()
                self.owner = None
                self.depth = 0

            def acquire(self):
                identity = threading.get_ident()
                with self.guard:
                    if self.owner is not None and self.owner != identity:
                        waiting_for_session.set()
                acquired = self.lock.acquire()
                if acquired:
                    with self.guard:
                        self.owner = identity
                        self.depth += 1
                return acquired

            def release(self):
                with self.guard:
                    self.depth -= 1
                    if not self.depth:
                        self.owner = None
                self.lock.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *_):
                self.release()

        session_lock = ObservedLock(self.server._session_lock)
        self.server._session_lock = session_lock
        self.runtime.pause = lambda project, paused: {"project": project, "paused": paused}

        def slow_first_response(handler, *args, **kwargs):
            if handler.path == "/api/session/rotate" and not first_response_entered.is_set():
                first_response_entered.set()
                if not first_response_finished.wait(5):
                    raise TimeoutError("test did not release the first rotation response")
            return original_respond(handler, *args, **kwargs)

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        try:
            with patch.object(Handler, "respond", slow_first_response):
                first = pool.submit(self.request, "/api/session/rotate", "POST")
                self.assertTrue(first_response_entered.wait(2), "first rotation did not reach response write")
                second = pool.submit(self.request, "/api/session/rotate", "POST")
                self.assertTrue(waiting_for_session.wait(2), "second rotation did not wait for the session lock")

                connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=1)
                started = time.monotonic()
                try:
                    connection.request("POST", "/api/pause", body=json.dumps({"project": "p", "paused": True}),
                                       headers={"Cookie": self.server.cookie + "=" + self.server.token,
                                                "Origin": self.server.local_origin,
                                                "X-RSI-CSRF": self.server.csrf,
                                                "Content-Type": "application/json"})
                    response = connection.getresponse()
                    status, body = response.status, response.read()
                except (TimeoutError, socket.timeout):
                    self.fail("a concurrent rotation blocked an unrelated write")
                finally:
                    connection.close()
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body), {"saved": True})
                self.assertLess(time.monotonic() - started, 1.0)
                first_response_finished.set()
                first_result = first.result(timeout=5)
                second_result = second.result(timeout=5)
        finally:
            first_response_finished.set()
            pool.shutdown(wait=True)

        for status, headers, payload in (first_result, second_result):
            self.assertEqual(status, 200)
            result = json.loads(payload)
            token = result["url"].split("token=", 1)[1]
            self.assertTrue(headers["Set-Cookie"].startswith(self.server.cookie + "=" + token + ";"))
            self.assertTrue(result["csrf"])
        first_session, second_session = json.loads(first_result[2]), json.loads(second_result[2])
        self.assertNotEqual(first_session["url"], second_session["url"])
        self.assertEqual(second_session["url"], self.server.url)
        self.assertEqual(second_session["csrf"], self.server.csrf)

    def test_post_response_does_not_hold_dispatch_lock_during_slow_socket_write(self):
        lock = self.runtime.dispatch_lock
        admission_lock_states, write_lock_states = [], []
        response_entered, response_finished = threading.Event(), threading.Event()
        self.runtime.updates.require_ready = lambda: admission_lock_states.append(lock._is_owned())

        def archive(project, confirmation):
            write_lock_states.append(lock._is_owned())
            return {"payload": "x" * (8 * 1024 * 1024)}

        self.runtime.archive_project = archive
        original_setup, original_respond = Handler.setup, Handler.respond

        class ObservedWriter:
            def __init__(self, stream):
                self.stream = stream

            def write(self, data):
                if len(data) > 1024 * 1024:
                    response_entered.set()
                return self.stream.write(data)

            def __getattr__(self, name):
                return getattr(self.stream, name)

        def small_socket_buffer(handler):
            original_setup(handler)
            handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            # 这个超时同样作用于读取请求本身：0.25s 在并行跑测试、runner 被抢占时
            # 会让请求还没读完就超时，handler 走不到应答，测试就以「POST 响应未开始」
            # 偶发失败。放宽到 2s 给读取留出余量，写仍然会在背压下超时收尾。
            handler.connection.settimeout(2)
            handler.wfile = ObservedWriter(handler.wfile)

        def observe_response(handler, *args, **kwargs):
            try:
                return original_respond(handler, *args, **kwargs)
            finally:
                if handler.path == "/api/project/archive":
                    response_finished.set()

        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client.settimeout(5)
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        body = b'{"project":"p"}'
        request = (b"POST /api/project/archive HTTP/1.1\r\n"
                   + f"Host: 127.0.0.1:{self.server.server_port}\r\n".encode()
                   + f"Cookie: {self.server.cookie}={self.server.token}\r\n".encode()
                   + f"Origin: {self.server.local_origin}\r\n".encode()
                   + f"X-RSI-CSRF: {self.server.csrf}\r\n".encode()
                   + b"Content-Type: application/json\r\nConnection: close\r\n"
                   + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        try:
            with patch.object(Handler, "setup", small_socket_buffer), \
                    patch.object(Handler, "respond", observe_response):
                # The server can construct its handler as soon as the client connects.
                client.connect(("127.0.0.1", self.server.server_port))
                client.sendall(request)
                self.assertTrue(response_entered.wait(5), "POST 响应未开始")
                self.assertFalse(response_finished.wait(.1), "大响应没有形成慢客户端背压")
                acquired = lock.acquire(timeout=.5)
                if acquired:
                    lock.release()
                self.assertTrue(acquired, "响应传输期间 dispatch_lock 仍被占用")
                self.assertTrue(response_finished.wait(5), "慢客户端响应没有按 socket timeout 收尾")
        finally:
            client.close()
            self.assertTrue(response_finished.wait(5), "断开客户端后响应处理线程未结束")

        self.assertEqual(admission_lock_states, [True])
        self.assertEqual(write_lock_states, [True])
        rows = []
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            rows = self.store.query("SELECT status,error_code FROM request_log WHERE path='/api/project/archive'")
            if rows:
                break
            time.sleep(.01)
        self.assertEqual([(row["status"], row["error_code"]) for row in rows],
                         [(500, "response_interrupted")])

    def test_concurrent_rotation_has_complete_private_final_file(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.server.rotate_session(), range(12)))
        saved = self.store.root / "server.json"
        data = json.loads(saved.read_text())
        self.assertEqual(data["token"], self.server.token)
        self.assertEqual(data["csrf"], self.server.csrf)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len({item["url"] for item in results}), 12)

    def test_rotation_replaces_session_symlink_without_reading_target(self):
        victim = self.root / "victim"
        victim.write_text("private victim content")
        (self.store.root / "server.json").symlink_to(victim)
        self.server.rotate_session()
        self.assertFalse((self.store.root / "server.json").is_symlink())
        self.assertEqual(victim.read_text(), "private victim content")

    def patch_run(self, size):
        identifier = "b" * 16
        directory = self.store.root / "runs" / identifier
        directory.mkdir(parents=True)
        self.store.execute("INSERT INTO runs(id,project,state,path) VALUES (?,?,?,?)",
                           (identifier, "project", "merged", str(directory)))
        (directory / "candidate.patch").write_bytes(b"x" * size)
        return identifier, directory

    def test_oversized_patch_preview_is_not_reported_as_missing_artifacts(self):
        identifier, directory = self.patch_run(2 * 1024 * 1024 + 10)
        status, _, body = self.request("/api/patch?id=" + identifier)
        payload = json.loads(body)
        self.assertEqual(status, 413)
        self.assertEqual(payload["error_code"], "patch_too_large")
        self.assertIn("2 MiB", payload["error"])
        self.assertIn("run directory", payload["error"])
        self.assertNotIn(str(directory), body.decode())
        status, _, body = self.request("/api/diff-files?id=" + identifier)
        self.assertEqual((status, json.loads(body)), (413, payload))
        (directory / "candidate.patch").unlink()
        for route in ("/api/patch?id=", "/api/diff-files?id="):
            status, _, body = self.request(route + identifier)
            self.assertEqual((status, json.loads(body)),
                             (404, {"error": "Run has no artifacts in this state directory",
                                    "error_code": "candidate_artifact_missing"}))

    def test_backup_binary_stream_and_json_chunk_compatibility(self):
        content = bytes(range(256)) * 5000
        self.backup.write_bytes(content)
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded file read")):
            status, headers, body = self.request("/api/backup?id=" + self.identifier)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Length"], str(len(content)))
        self.assertEqual(body, content)
        status, _, body = self.request("/api/backup?id=" + self.identifier + "&format=json&offset=7")
        self.assertEqual(status, 200)
        chunk = json.loads(body)
        self.assertEqual(chunk["size"], len(content))
        self.assertEqual(chunk["length"], 512 * 1024)
        self.assertEqual(base64.b64decode(chunk["data"]), content[7:7 + 512 * 1024])
        status, _, body = self.request("/api/backup?id=" + self.identifier + "&format=json&offset=" + str(len(content)))
        self.assertEqual(json.loads(body)["length"], 0)
        self.assertEqual(status, 200)

    def test_backup_download_records_completed_and_missing_responses(self):
        self.backup.write_bytes(b'backup payload')
        self.assertEqual(self.request('/api/backup?id=' + self.identifier)[0], 200)
        rows = []
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            rows = self.store.query("SELECT status,error_code FROM request_log WHERE path='/api/backup'")
            if rows:
                break
            time.sleep(.01)
        self.assertEqual([(r['status'], r['error_code']) for r in rows], [(200, '')])
        self.backup.unlink()
        self.assertEqual(self.request('/api/backup?id=' + self.identifier)[0], 400)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            rows = self.store.query("SELECT status,error_code FROM request_log WHERE path='/api/backup' ORDER BY rowid")
            if len(rows) == 2:
                break
            time.sleep(.01)
        self.assertEqual([(r['status'], r['error_code']) for r in rows], [(200, ''), (400, 'http_400')])

    def test_request_log_write_does_not_wait_for_the_database_write_lock(self):
        holder = sqlite3.connect(str(self.store.path), timeout=0)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            status, _, _ = self.request("/api/health")
            elapsed = time.monotonic() - started
            # 响应体先于 finally 写出，等到 handler 真正尝试写日志再断言释放时机。
            deadline = time.monotonic() + 1
            while (self.store.metrics()["request_logging"]["observed"] < 1
                   and time.monotonic() < deadline):
                time.sleep(.005)
            self.assertEqual(self.store.metrics()["request_logging"]["observed"], 1)
            # 写锁仍被占用时 handler 线程就必须归还连接，而不是等满默认 15s。
            deadline = time.monotonic() + .2
            while self.store.metrics()["borrowed"] and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertEqual(self.store.metrics()["borrowed"], 0)
            self.assertEqual(self.store.metrics()["request_logging"]["failed"], 1)
        finally:
            holder.rollback()
        self.assertEqual(status, 200)
        self.assertLess(elapsed, .2)
        # 锁释放后日志照常写入，采样与计数语义不变。
        self.assertEqual(self.request("/api/health")[0], 200)
        rows = []
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            rows = self.store.query("SELECT status FROM request_log WHERE path='/api/health'")
            if rows:
                break
            time.sleep(.01)
        self.assertEqual([row["status"] for row in rows], [200])

    def test_interrupted_backup_stream_is_not_logged_as_success(self):
        self.backup.write_bytes(b'payload')
        original = Handler.end_headers
        def truncate_after_headers(handler):
            original(handler)
            if handler.path.startswith('/api/backup'):
                self.backup.write_bytes(b'')
        with patch.object(Handler, 'end_headers', truncate_after_headers):
            with self.assertRaises(http.client.IncompleteRead):
                self.request('/api/backup?id=' + self.identifier)
        rows = []
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            rows = self.store.query("SELECT status,error_code FROM request_log WHERE path='/api/backup'")
            if rows:
                break
            time.sleep(.01)
        self.assertEqual([(r['status'], r['error_code']) for r in rows], [(500, 'download_interrupted')])
        self.assertTrue(self.server._backup_gate.acquire(blocking=False))
        self.server._backup_gate.release()

    def test_database_capacity_exhaustion_returns_retryable_503(self):
        # 测试夹具的 runtime 是 SimpleNamespace；真实 configure 的第一步也是读配置，
        # 这里用同样的 store 访问验证 POST 错误边界会透传 StoreBusy。补齐 /api/state
        # 需要的最小只读接口，让“释放容量后恢复 200”可以在同一条路由上断言。
        from adaptive_rsi.config import DEFAULTS
        self.runtime.configure = lambda *args, **kwargs: {"config": self.store.setting("config", {})}
        self.runtime.config = lambda *args: json.loads(json.dumps(DEFAULTS))
        self.runtime.updates.snapshot = lambda: {}
        # /api/state 现在在 SQLite 快照外组装更新视图（避免慢写拖住控制台轮询）。
        self.runtime.updates.console_snapshot = lambda: {}
        capacity = self.store._connection_capacity
        limit = MAX_CONNECTIONS + POOL_SIZE
        for _ in range(limit):
            self.assertTrue(capacity.acquire(blocking=False))
        try:
            # 生产默认仍等 15 秒（与 SQLite busy 超时一致）；用例缩短等待，
            # 证明等待预算来自实例配置，而不是写死在 connect() 里。
            with patch.object(self.store, "connection_wait", 0.05):
                for path, method, body in (("/api/state", "GET", None),
                                           ("/api/config", "POST", {"values": {}})):
                    started = time.monotonic()
                    status, headers, payload = self.request(path, method, body)
                    self.assertLess(time.monotonic() - started, 5)
                    detail = json.loads(payload)
                    self.assertEqual(status, 503)
                    self.assertEqual(headers.get("Retry-After"), "1")
                    self.assertEqual(detail["error_code"], "store_busy")
                # 不依赖数据库的端点不能被容量耗尽拖住。
                self.assertEqual(self.request("/api/health")[0], 200)
        finally:
            for _ in range(limit):
                capacity.release()
        self.assertEqual(self.request("/api/state")[0], 200)

    def test_large_backup_advertises_exact_length_and_streams_with_legacy_offsets(self):
        boundary = 1024 * 1024 * 1024
        with self.backup.open("wb") as stream:
            stream.write(b"first")
            stream.seek(boundary)
            stream.write(b"last")
        size = boundary + 4
        path = "/api/backup?id=" + self.identifier
        status, headers, body = self.request(path, "HEAD")
        self.assertEqual((status, headers["Content-Length"], body), (200, str(size), b""))
        status, _, body = self.request(f"{path}&format=json&offset={boundary}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"size": size, "offset": boundary, "data": "bGFzdA==", "length": 4})

        # Exercise the real HTTP stream with virtual elapsed time. The first
        # chunk fits the large backup's budget, while the next exceeds it.
        with patch("adaptive_rsi.server.time", wraps=time) as clock:
            clock.monotonic.side_effect = [10, 132, 2180]
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
            try:
                connection.request("GET", path, headers={"Cookie": f"{self.server.cookie}={self.server.token}"})
                with connection.getresponse() as response:
                    self.assertEqual((response.status, response.getheader("Content-Length")), (200, str(size)))
                    self.assertEqual(response.read(64 * 1024), b"first".ljust(64 * 1024, b"\x00"))
                    self.assertEqual(response.read(1), b"")
            finally:
                connection.close()
            self.assertEqual(clock.monotonic.call_count, 3)
        self.assertEqual(self.request("/api/health")[0], 200)

    def test_backup_rejects_symlinks_fifo_and_bad_offsets(self):
        self.backup.symlink_to(self.root / "missing-private-target")
        status, _, body = self.request("/api/backup?id=" + self.identifier)
        self.assertEqual(status, 500)
        self.assertNotIn(str(self.root).encode(), body)
        self.backup.unlink()
        os.mkfifo(self.backup)
        self.assertEqual(self.request("/api/backup?id=" + self.identifier)[0], 400)
        self.backup.unlink()
        self.backup.write_bytes(b"abc")
        for offset in ["-1", "4", "bad"]:
            self.assertEqual(self.request("/api/backup?id=" + self.identifier + "&format=json&offset=" + offset)[0], 400)
        self.assertEqual(self.request("/api/backup?id=../../private")[0], 400)
        self.assertEqual(self.request("/api/backup?id=" + self.identifier, authenticated=False)[0], 401)

    def test_backup_concurrency_gate_never_blocks_health(self):
        self.backup.write_bytes(b"abc")
        gate = self.server._backup_gate
        gate.acquire()
        gate.acquire()
        try:
            status, headers, _ = self.request("/api/backup?id=" + self.identifier)
            self.assertEqual(status, 429)
            self.assertEqual(headers["Retry-After"], "1")
            self.assertEqual(self.request()[0], 200)
        finally:
            gate.release()
            gate.release()
        self.assertEqual(self.request("/api/backup?id=" + self.identifier)[0], 200)

    def test_backup_copy_outside_scheduler_lock_stays_visible_to_update_admission(self):
        from adaptive_rsi import storage_tools
        from adaptive_rsi.lifecycle import readiness

        started, release = threading.Event(), threading.Event()
        pauses, answers = [], []

        def slow_backup(store, **kwargs):
            started.set()
            release.wait(5)
            return {"id": "b" * 16, "bytes": 1, "created": 0.0}

        self.runtime.pause = lambda project, paused: pauses.append((project, paused))
        self.runtime.model_center = SimpleNamespace(busy=0, catalog_inflight=set())
        self.runtime.auth_sessions = SimpleNamespace(busy=0)
        self.runtime.import_in_progress = False
        self.runtime.maintenance_lock = threading.Lock()
        self.runtime.updates.desktop_managed = True
        poster = threading.Thread(target=lambda: answers.append(self.request("/api/backup", "POST")), daemon=True)
        with patch.object(storage_tools, "backup", slow_backup):
            poster.start()
            self.assertTrue(started.wait(5), "备份桩未进入拷贝阶段")
            try:
                # 拷贝在 dispatch_lock 之外进行，调度与暂停请求不再被整库拷贝冻结。
                clock = time.monotonic()
                status, _, _ = self.request("/api/pause", "POST", {"project": "p", "paused": True})
                self.assertEqual(status, 200)
                self.assertLess(time.monotonic() - clock, 1.0, "备份期间 /api/pause 被 dispatch_lock 阻塞")
                self.assertEqual(pauses, [("p", True)])
                # 锁外拷贝必须在同一临界区内登记为在办工作，桌面更新不得在它结束前 commit。
                self.assertTrue(self.runtime.operations.busy())
                prepared = readiness(self.runtime, "prepare", "9.0.0")
                self.assertFalse(prepared["ready"])
                self.assertIn("background_operations", prepared["reasons"])
                with self.assertRaisesRegex(ValueError, "active operations"):
                    readiness(self.runtime, "commit", lease=prepared["barrier"]["lease"])
            finally:
                release.set()
            poster.join(5)
        self.assertEqual(answers[0][0], 200)
        self.assertFalse(self.runtime.operations.busy())
        self.runtime.updates.desktop_owner_pid = os.getpid()
        committed = readiness(self.runtime, "commit", lease=prepared["barrier"]["lease"])
        self.assertEqual(committed["barrier"]["phase"], "installing")

    def test_backup_read_and_write_sizes_are_bounded_and_disconnect_releases_gate(self):
        self.backup.write_bytes(b"a" * (192 * 1024))
        handler = object.__new__(Handler)
        handler.server = self.server
        handler.connection = SimpleNamespace(settimeout=lambda _: None)
        handler.send_response = lambda _: None
        handler.headers_common = lambda: None
        handler.send_header = lambda *_: None
        handler.end_headers = lambda: None
        writes = []
        handler.wfile = SimpleNamespace(write=lambda chunk: writes.append(len(chunk)), flush=lambda: None)
        handler.backup(self.backup, {})
        self.assertEqual(writes, [65536] * 3)
        self.assertEqual((handler._response_status, handler._response_error_code), (200, ''))
        handler.wfile = SimpleNamespace(write=lambda _: (_ for _ in ()).throw(BrokenPipeError()))
        handler.backup(self.backup, {})
        self.assertTrue(handler.close_connection)
        self.assertTrue(self.server._backup_gate.acquire(blocking=False))
        self.assertTrue(self.server._backup_gate.acquire(blocking=False))
        self.server._backup_gate.release()
        self.server._backup_gate.release()

    def test_backup_manifest_hashes_bounded_chunks_from_the_open_descriptor(self):
        content = b"manifest fixture" * 18000
        self.backup.write_bytes(content)
        handler = object.__new__(Handler)
        handler.server = self.server
        responses, reads = [], []
        handler.respond = lambda data, code=200, content_type="application/json; charset=utf-8", headers=None: responses.append(data)
        original = os.fdopen

        class BoundedReader:
            def __init__(self, descriptor, mode):
                self.stream = original(descriptor, mode)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.stream.close()

            def fileno(self):
                return self.stream.fileno()

            def read(self, size=-1):
                self_test.assertGreater(size, 0)
                self_test.assertLessEqual(size, 64 * 1024)
                reads.append(size)
                return self.stream.read(size)

        def verify(path, *, deadline):
            self.assertGreater(deadline, time.monotonic())
            # Reopening the path after verification would hash different bytes.
            replacement = path.with_suffix('.replacement')
            replacement.write_bytes(b"replacement content")
            replacement.replace(path)
            return {"bytes": len(content), "schema_version": 1}

        self_test = self
        with patch("adaptive_rsi.server.os.fdopen", side_effect=BoundedReader), \
                patch("adaptive_rsi.storage_tools.verify_backup", side_effect=verify):
            handler.backup(self.backup, {"format": ["manifest"]})
        self.assertTrue(reads)
        self.assertEqual(responses[0]["backup"]["sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(responses[0]["backup"]["bytes"], len(content))

    def test_backup_total_deadline_closes_connection(self):
        self.backup.write_bytes(b"a" * 128000)
        handler = object.__new__(Handler)
        handler.server = self.server
        handler.connection = SimpleNamespace(settimeout=lambda _: None)
        handler.send_response = lambda _: None
        handler.headers_common = lambda: None
        handler.send_header = lambda *_: None
        handler.end_headers = lambda: None
        handler.wfile = io.BytesIO()
        with patch("adaptive_rsi.server.time.monotonic", side_effect=[10, 132]):
            handler.backup(self.backup, {})
        self.assertEqual(handler.wfile.getvalue(), b"")
        self.assertTrue(handler.close_connection)

        # The size-based allowance still lets the second chunk through at 120 s.
        with patch("adaptive_rsi.server.time.monotonic", side_effect=[10, 129, 130]):
            handler.backup(self.backup, {})
        self.assertEqual(handler.wfile.getvalue(), self.backup.read_bytes())
        self.assertTrue(handler.close_connection)

    def test_respond_treats_socket_write_timeout_as_client_disconnect(self):
        # 慢读客户端会让 wfile.write 抛 TimeoutError（OSError 子类）；它与断管
        # 一样是死连接：关闭连接、request_log 记中断而不是从未送达的 200，
        # 异常不再上抛给 except Exception → api_error 对同一 socket 二次响应。
        def disconnected(handler):
            handler.server = self.server
            handler.send_response = lambda _: None
            handler.headers_common = lambda: None
            handler.send_header = lambda *_: None
            handler.end_headers = lambda: None
            handler.close_connection = False
            handler._request_id = "fixture-request"
            return handler

        handler = disconnected(object.__new__(Handler))
        writes = []
        handler.wfile = SimpleNamespace(write=lambda _: (_ for _ in ()).throw(TimeoutError()))
        handler.api_error = lambda exc: writes.append("api_error")
        try:
            # Mirror the _do_GET/_do_POST boundary: respond() must swallow the
            # write failure, so api_error is never reached for this request.
            try:
                handler.respond({"ok": True})
            except Exception as exc:
                handler.api_error(exc)
        finally:
            del handler.api_error
        self.assertEqual(writes, [])
        self.assertTrue(handler.close_connection)
        self.assertEqual((handler._response_status, handler._response_error_code),
                         (500, "response_interrupted"))

        # api_error itself must also survive a dead socket instead of raising
        # into handle_error's stderr traceback for a second futile respond().
        Handler.api_error(handler, RuntimeError("boom"))
        self.assertTrue(handler.close_connection)
        self.assertEqual((handler._response_status, handler._response_error_code),
                         (500, "response_interrupted"))

        # Other OSError write failures keep the same closed-socket semantics.
        handler = disconnected(object.__new__(Handler))
        handler.wfile = SimpleNamespace(
            write=lambda _: (_ for _ in ()).throw(ConnectionResetError()))
        handler.respond({"error": "x"}, 404)
        self.assertTrue(handler.close_connection)
        self.assertEqual((handler._response_status, handler._response_error_code),
                         (500, "response_interrupted"))

    def test_auth_failure_limit_is_thread_safe_and_valid_clients_bypass_it(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(lambda _: self.request(authenticated=False), range(42)))
        self.assertEqual(sum(status == 401 for status, _, _ in responses), 30)
        self.assertEqual(sum(status == 429 for status, _, _ in responses), 12)
        denied = [json.loads(payload) for status, _, payload in responses if status == 401]
        limited = [json.loads(payload) for status, _, payload in responses if status == 429]
        self.assertTrue(all(payload["error_code"] == "session_required" for payload in denied))
        self.assertTrue(all(payload["error_code"] == "session_required_rate_limited" for payload in limited))
        # 限流只抑制 API；首次打开控制台的人仍须看到唯一的恢复指引，而不是一行 JSON。
        for path in ("/", "/index.html"):
            status, headers, payload = self.request(path, authenticated=False)
            self.assertEqual(status, 429)
            self.assertTrue(headers["Content-Type"].startswith("text/html"))
            self.assertIn("Retry-After", headers)
            self.assertIn("python3 scripts/rsi open", payload.decode())
        # HEAD 与 GET 共享限流后的登录页头，但不传输 body。
        status, headers, payload = self.request("/", "HEAD", authenticated=False)
        self.assertEqual((status, payload), (429, b""))
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        status, headers, _ = self.request("/api/health", authenticated=False)
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.request("/?token=" + self.server.token, authenticated=False)[0], 303)
        self.assertEqual(self.request("/login.css", authenticated=False)[0], 200)
        self.assertEqual(self.request("/install", authenticated=False)[0], 200)
        self.server._failure_window = 0
        self.assertEqual(self.request(authenticated=False)[0], 401)

    def test_login_redirect_is_recorded_with_request_identity(self):
        status, headers, body = self.request("/?token=" + self.server.token, authenticated=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/")
        self.assertIn(self.server.cookie + "=" + self.server.token, headers["Set-Cookie"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(body, b"")
        request_id = headers["X-RSI-Request-ID"]
        # 记录在发送响应之前提交，因此客户端拿到 303 时日志行必然已存在。
        rows = self.store.query("SELECT id,method,status,error_code FROM request_log WHERE path='/'")
        self.assertEqual([(row["method"], row["status"], row["error_code"]) for row in rows], [("GET", 303, "")])
        self.assertEqual(rows[0]["id"], request_id)
        # 查询串里的 token 绝不进入日志。
        self.assertEqual(self.store.one("SELECT count(*) AS n FROM request_log WHERE path LIKE '%token%'")["n"], 0)

    def test_unsupported_api_method_returns_json_405_with_security_headers(self):
        status, headers, body = self.request("/api/state", "PUT")
        self.assertEqual(status, 405)
        self.assertEqual([part.strip() for part in headers["Allow"].split(",")],
                         ["GET", "HEAD", "POST", "OPTIONS"])
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("Content-Security-Policy", headers)
        self.assertTrue(headers["X-RSI-Request-ID"])
        self.assertEqual(json.loads(body), {"error": "Method not allowed", "error_code": "http_405"})
        # 未实现的方法在未知路径上仍是 4xx，不会退化成 500 或默认 HTML 页。
        status, headers, body = self.request("/api/unknown", "PROPFIND")
        self.assertEqual((status, headers["Content-Type"].split(";")[0]), (405, "application/json"))
        self.assertEqual(json.loads(body)["error_code"], "http_405")
        self.assertEqual(self.request("/unknown", "PROPFIND")[0], 405)
        self.assertEqual(self.request("/unknown")[0], 404)

    def test_head_and_options_share_the_get_header_contract(self):
        status, headers, body = self.request("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Length"], str(len(body)))
        status, head_headers, head_body = self.request("/api/health", "HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(head_body, b"")
        self.assertEqual(head_headers["Content-Length"], headers["Content-Length"])
        for name in ("Content-Type", "Cache-Control", "Content-Security-Policy",
                     "X-Content-Type-Options", "Referrer-Policy"):
            self.assertEqual(head_headers[name], headers[name])
        status, headers, body = self.request("/api/health", "OPTIONS")
        self.assertEqual((status, body), (204, b""))
        self.assertEqual(headers["Allow"], "GET, HEAD, POST, OPTIONS")
        # 备份流同样只发头：文件内容不会被 HEAD 传输，并发闸门也会释放。
        self.backup.write_bytes(b"payload")
        status, headers, body = self.request("/api/backup?id=" + self.identifier, "HEAD")
        self.assertEqual((status, headers["Content-Length"], body), (200, "7", b""))
        self.assertTrue(self.server._backup_gate.acquire(blocking=False))
        self.server._backup_gate.release()

    def test_unauthenticated_head_keeps_the_login_page_representation(self):
        # 未登录访问控制台根路径时，HEAD 必须与 GET 一样返回登录页的 401 表示，
        # 只是不传输 body；不能退化成 JSON 错误，否则 GET/HEAD 头契约被打破。
        status, headers, body = self.request("/", authenticated=False)
        self.assertEqual(status, 401)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        self.assertEqual(headers["Content-Length"], str(len(body)))
        status, head_headers, head_body = self.request("/", "HEAD", authenticated=False)
        self.assertEqual((status, head_body), (401, b""))
        for name in ("Content-Type", "Content-Length", "Cache-Control",
                     "Content-Security-Policy", "X-Content-Type-Options", "Referrer-Policy"):
            self.assertEqual(head_headers[name], headers[name])

    def test_audit_is_bounded_and_never_records_request_secrets(self):
        for _ in range(6):
            self.request("/?token=private-query-token", authenticated=False,
                         headers={"Cookie": "private-cookie", "X-Forwarded-For": "private-forwarded"})
        events = self.store.query("SELECT data,message FROM events WHERE kind='security_failure'")
        self.assertEqual(len(events), 1)
        self.server._audit_after = 0
        self.request(authenticated=False)
        events = self.store.query("SELECT data,message FROM events WHERE kind='security_failure'")
        self.assertEqual(len(events), 2)
        self.assertEqual(json.loads(events[-1]["data"])["suppressed"], 5)
        self.assertNotIn("private-", json.dumps(events))
        self.assertEqual(self.request(headers={"Host": "private-invalid-host"})[0], 403)
        self.assertEqual(self.request("/api/session/rotate", "POST", headers={"Origin": "https://private-origin"})[0], 403)
        self.assertEqual(len(self.store.query("SELECT * FROM events WHERE kind='security_failure'")), 2)

    def test_exception_boundary_hides_details_and_retains_machine_codes(self):
        secret = "/private/state secret-key https://user:pass@provider.test"
        for exception, expected in [(OSError(secret), 500), (sqlite3.OperationalError(secret), 500),
                                    (RuntimeError(secret), 500), (ValueError(secret), 400),
                                    (AttributeError(secret), 500)]:
            with self.subTest(exception=type(exception)), patch.object(self.store, "one", side_effect=exception):
                status, _, body = self.request("/api/task")
                self.assertEqual(status, expected)
                self.assertNotIn(secret.encode(), body)
        for code in ["missing_key", "connection", "unknown_provider", "provider_paused", "model_missing",
                     "tool_format", "unsupported", "http_error", "budget_exhausted",
                     "opencode_incompatible_2.1.3", secret]:
            with patch("adaptive_rsi.server.list_models", side_effect=CatalogError(code)):
                status, _, body = self.request("/api/models", "POST", {"provider": "x"})
            self.assertNotIn(secret.encode(), body)
            if code != secret:
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(body)["catalog_error"], code)

    def test_configuration_diagnostics_do_not_echo_exception_paths_or_credentials(self):
        from adaptive_rsi.server import configuration_error
        from zoneinfo import ZoneInfoNotFoundError
        secret = "/private/state https://user:pass@host.test secret-key"
        self.assertNotIn(secret, configuration_error(ValueError(secret), "{}"))
        self.assertNotIn(secret, configuration_error(ZoneInfoNotFoundError(secret),
                          json.dumps({"schedule": {"timezone": secret}})))
        self.assertIn("Mars/Olympus", configuration_error(ZoneInfoNotFoundError(secret),
                      json.dumps({"schedule": {"timezone": "Mars/Olympus"}})))
        self.assertIn("Expecting value", configuration_error(json.JSONDecodeError(secret, "secret", 0), "secret"))

    def test_stopping_task_errors_retain_actionable_guidance(self):
        message = "Wait for the active run to finish stopping before retrying or supplementing this task"
        def stopping(*args, **kwargs):
            raise ValueError(message)
        self.runtime.retry = stopping
        status, _, body = self.request("/api/retry", "POST", {"task": "stopping-task"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": message, "error_code": "validation_error"})

    def test_configuration_validation_retains_fixed_guidance_without_echoing_inputs(self):
        from adaptive_rsi.config import validate
        self.runtime.configure = lambda values, *_, **__: validate(values)
        invalid = [
            ({"schedule": {"working_hours": [20, 20]}}, "working_hours requires different start/end hours in 0..24; start must be below 24"),
            ({"github": {"repository": "invalid"}}, "Repository must be owner/name"),
            ({"limits": {"concurrency": 5}}, "Maximum concurrency is 4"),
        ]
        for values, expected in invalid:
            with self.subTest(values=values):
                status, _, body = self.request("/api/config", "POST", {"values": values})
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(body)["error"], expected)
                self.assertEqual(json.loads(body)["error_code"], "validation_error")
        status, _, body = self.request("/api/config", "POST", {"values": {"private-secret-field": "secret"}})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error_code"], "invalid_configuration")
        self.assertNotIn(b"private-secret-field", body)
        status, _, body = self.request("/api/state?sections=private-secret-field")
        self.assertEqual(status, 400)
        self.assertNotIn(b"private-secret-field", body)
        self.assertIn(b"core, candidates or analytics", body)

    def test_revision_conflict_reports_the_same_structured_reason_for_config_and_routes(self):
        # 同一条 revision 冲突必须让两个写端点返回相同的可操作原因码，而不是一个带原因、一个只剩通用兜底。
        from adaptive_rsi.runtime import Runtime
        runtime = Runtime(Store(self.root / "revision-state"))
        server = Server(runtime)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        headers = {"Cookie": server.cookie + "=" + server.token, "Origin": server.local_origin,
                   "X-RSI-CSRF": server.csrf, "Content-Type": "application/json"}

        def post(path, body):
            payload = json.dumps(body).encode()
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                connection.request("POST", path, body=payload, headers=headers)
                response = connection.getresponse()
                return response.status, response.read()
            finally:
                connection.close()

        try:
            stale = runtime.store.config_revision()
            runtime.configure({"schedule": {"weight": 3}})
            self.assertNotEqual(runtime.store.config_revision(), stale)
            secret = "private-revision-secret"
            status, config_body = post("/api/config", {"values": {"schedule": {"weight": 4}}, "revision": stale})
            self.assertEqual(status, 400)
            status, routes_body = post("/api/model-center/routes",
                                       {"models": {"planning": {"provider": secret}}, "revision": stale})
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(config_body), json.loads(routes_body))
            self.assertEqual(json.loads(routes_body)["reason_code"], "config_revision_conflict")
            self.assertIsNone(json.loads(routes_body)["field_path"])
            self.assertNotIn(secret.encode(), config_body + routes_body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)
            runtime.close()

    def test_feedback_overview_is_read_only_and_project_scoped(self):
        for candidate, project in [("feedback-p", "p"), ("feedback-q", "q")]:
            self.store.execute("INSERT INTO candidates(id,project,kind,status,content,evidence,created) "
                               "VALUES (?,?,?,?,?,?,?)",
                               (candidate, project, "strategy", "stable", "{}", "{}", 1))
        self.store.event("monitor_feedback", "fixture", "p", None,
                         {"candidate": "feedback-p", "label": "false_positive", "source": "human:alice"})
        self.store.event("monitor_feedback", "fixture", "q", None,
                         {"candidate": "feedback-q", "label": "rejected", "source": "human:bob"})
        before = self.store.one("SELECT evidence,status FROM candidates WHERE id=?", ("feedback-p",))
        status, _, payload = self.request("/api/monitoring-feedback?project=p")
        self.assertEqual(status, 200)
        body = json.loads(payload)
        self.assertEqual(body["samples"], 1)
        self.assertEqual(body["sources"], {"human:alice": 1})
        self.assertEqual(body["labeled_candidates"], 1)
        self.assertFalse(body["automatic_threshold_changes"])
        self.assertTrue(body["read_only"])
        after = self.store.one("SELECT evidence,status FROM candidates WHERE id=?", ("feedback-p",))
        self.assertEqual(after["evidence"], before["evidence"])
        self.assertEqual(after["status"], before["status"])

    def test_task_run_history_pages_without_loss_or_duplicates(self):
        self.store.execute("INSERT INTO projects(id,name,path,created) VALUES ('p','P','/tmp/p',0)")
        self.store.execute("INSERT INTO tasks(id,project,title,created) VALUES ('t','p','Task',0)")
        # 二十次运行共享同一 started，用于验证游标必须同时比较 id 才能继续翻页。
        for index in range(60):
            started = 1000.0 if index < 20 else 1000.0 + index
            self.store.execute("INSERT INTO runs(id,task,project,state,started,ended,result) "
                               "VALUES (?,?,?,?,?,?,?)",
                               ("run-%02d" % index, "t", "p", "failed", started, started + 1, "{}"))
        status, _, payload = self.request("/api/task-runs?task=t&project=p&limit=50")
        self.assertEqual(status, 200)
        first = json.loads(payload)
        self.assertEqual(set(first), {"runs", "has_more", "next_before"})
        self.assertEqual(len(first["runs"]), 50)
        self.assertTrue(first["has_more"])
        last = first["runs"][-1]
        self.assertEqual(last["id"], "run-10")
        self.assertEqual(first["next_before"], "%s:%s" % (last["started"], last["id"]))

        status, _, payload = self.request("/api/task-runs?task=t&project=p&limit=50&before=" +
                                          quote(first["next_before"], safe=""))
        self.assertEqual(status, 200)
        second = json.loads(payload)
        self.assertEqual(len(second["runs"]), 10)
        self.assertFalse(second["has_more"])
        self.assertIsNone(second["next_before"])
        self.assertEqual([row["id"] for row in second["runs"]], ["run-%02d" % index for index in range(9, -1, -1)])

        identifiers = [row["id"] for row in first["runs"] + second["runs"]]
        self.assertEqual(len(identifiers), len(set(identifiers)))
        self.assertEqual(set(identifiers), {"run-%02d" % index for index in range(60)})

    def test_latest_run_tie_is_consistent_across_read_models(self):
        self.store.execute("INSERT INTO projects(id,name,path,created) VALUES ('p','P',?,0)", (str(self.root),))
        # 两个任务分别覆盖 id 字典序大于/小于插入序：started 相同时，所有读模型都必须选中最后写入的 run。
        fixtures = {"tie-min": [("b1", {"feedback": {"state": "regressed"}}), ("a1", {"summary": "latest"})],
                    "tie-max": [("a2", {"feedback": {"state": "regressed"}}), ("b2", {"summary": "latest"})]}
        for task, runs in fixtures.items():
            self.store.execute("INSERT INTO tasks(id,project,source,title,state,created,updated) "
                               "VALUES (?,?,'user',?,'merged',0,0)", (task, "p", task))
            for identifier, result in runs:
                self.store.execute("INSERT INTO runs(id,task,project,state,started,ended,result) "
                                   "VALUES (?,?,?,?,?,?,?)",
                                   (identifier, task, "p", "merged", 1000.0, 1001.0, json.dumps(result)))
        expected = {"tie-min": ("a1", ["a1", "b1"]), "tie-max": ("b2", ["b2", "a2"])}

        status, _, payload = self.request("/api/attention")
        self.assertEqual(status, 200)
        notices = {row["id"]: row for row in json.loads(payload)["notifications"]}

        from adaptive_rsi.dashboard import records
        state = records(self.store)
        tasks = {row["id"]: row for row in state["tasks"]}
        runs = {}
        for row in state["runs"]:
            runs.setdefault(row["task"], []).append(row["id"])

        for task, (latest, order) in expected.items():
            with self.subTest(task=task):
                self.assertEqual(notices[task]["run"], latest)
                # display_state 由同一次 latest run 派生；旧排序会取到 regressed 反馈。
                self.assertEqual(tasks[task]["display_state"], "merged")
                self.assertEqual(runs[task], order)
                status, _, payload = self.request("/api/task-runs?task=%s&project=p&limit=2" % task)
                self.assertEqual(status, 200)
                self.assertEqual([row["id"] for row in json.loads(payload)["runs"]], order)

    def test_attention_reads_instance_id_without_writing(self):
        # 实例 ID 是启动期常量：新建 Store 打开状态目录时就有值，且按 JSON 字符串存储。
        instance = self.store.setting("instance-id")
        self.assertIsInstance(instance, str)
        observer = sqlite3.connect(str(self.store.path), timeout=5)
        self.addCleanup(observer.close)
        # request_log 是所有 GET 共有的可观测写入，这里隔离它，只看端点自身：
        # 独立连接（非池连接）的 data_version 只在其它连接提交写事务时变化。
        with patch.object(self.store, "record_request", return_value=False):
            before = observer.execute("PRAGMA data_version").fetchone()[0]
            status, _, payload = self.request("/api/attention")
            after = observer.execute("PRAGMA data_version").fetchone()[0]
        self.assertEqual(status, 200)
        self.assertEqual(after, before)
        data = json.loads(payload)
        self.assertEqual(data["instance"], instance)
        self.assertEqual(self.store.setting("instance-id"), instance)
        for field in ("instance", "notifications", "projects"):
            self.assertIn(field, data)

        # 行被删除时端点仍返回 200（实例 ID 为空），并且不重建该行。
        self.store.execute("DELETE FROM settings WHERE key='instance-id'")
        with patch.object(self.store, "record_request", return_value=False):
            before = observer.execute("PRAGMA data_version").fetchone()[0]
            status, _, payload = self.request("/api/attention")
            after = observer.execute("PRAGMA data_version").fetchone()[0]
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["instance"], None)
        self.assertEqual(after, before)
        self.assertEqual(self.store.query("SELECT value FROM settings WHERE key='instance-id'"), [])

    def test_backup_copy_runs_outside_dispatch_lock(self):
        from adaptive_rsi import storage_tools

        started, release = threading.Event(), threading.Event()
        responses, claims, pauses = [], [], []

        def slow_backup(store, **kwargs):
            started.set()
            release.wait(5)
            return {"id": "b" * 16, "bytes": 1, "created": 0.0}

        def claimed(self, project, config):
            claims.append(project)
            return None

        self.runtime.pause = lambda project, paused: pauses.append((project, paused))
        poster = threading.Thread(target=lambda: responses.append(self.request("/api/backup", "POST")), daemon=True)
        with patch.object(storage_tools, "backup", slow_backup), patch.object(Store, "claim", claimed):
            poster.start()
            self.assertTrue(started.wait(5), "备份桩未进入拷贝阶段")
            try:
                clock = time.monotonic()
                status, _, _ = self.request("/api/pause", "POST", {"project": "p", "paused": True})
                self.assertEqual(status, 200)
                self.assertLess(time.monotonic() - clock, 0.2, "备份期间 /api/pause 被 dispatch_lock 阻塞")
                self.assertEqual(pauses, [("p", True)])

                # 调度循环领取任务同样只需 dispatch_lock：备份期间必须能立即进入。
                def dispatch_once():
                    with self.runtime.dispatch_lock:
                        self.store.claim("p", {})

                dispatcher = threading.Thread(target=dispatch_once, daemon=True)
                clock = time.monotonic()
                dispatcher.start()
                dispatcher.join(0.2)
                self.assertFalse(dispatcher.is_alive(), "备份期间 dispatch_lock 仍被占用")
                self.assertLess(time.monotonic() - clock, 0.2)
                self.assertEqual(claims, ["p"])

                # 只读接口不与拷贝争锁，中位数不应因锁竞争变差。
                latencies = []
                for _ in range(3):
                    clock = time.monotonic()
                    self.assertEqual(self.request("/api/health")[0], 200)
                    latencies.append(time.monotonic() - clock)
                self.assertLess(sorted(latencies)[1], 0.2)
            finally:
                release.set()
            poster.join(5)
        self.assertFalse(poster.is_alive(), "备份请求未结束")
        status, _, payload = responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {"id": "b" * 16, "bytes": 1, "created": 0.0})

    def test_backup_and_rehearsal_require_updates_ready_before_copying(self):
        from adaptive_rsi import storage_tools
        from adaptive_rsi.updates import UpdateInProgress

        checked = []

        def refuse():
            checked.append(True)
            raise UpdateInProgress("Software update in progress")

        def forbidden(*args, **kwargs):
            raise AssertionError("更新期间不得开始拷贝")

        self.runtime.updates.require_ready = refuse
        with patch.object(storage_tools, "backup", forbidden), \
                patch.object(storage_tools, "rehearse_restore", forbidden):
            status, _, payload = self.request("/api/backup", "POST")
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(payload)["error_code"], "update_in_progress")
            status, _, payload = self.request("/api/rehearse-restore", "POST", {"id": self.identifier})
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(payload)["error_code"], "update_in_progress")
        self.assertEqual(checked, [True, True])
        self.assertEqual(list(self.backups.glob("*.sqlite3")), [])

    def test_storage_copies_block_update_commit_until_the_request_finishes(self):
        from adaptive_rsi import storage_tools
        from adaptive_rsi.lifecycle import readiness
        from adaptive_rsi.updates import UpdateManager
        updates = object.__new__(UpdateManager)
        updates.runtime, updates.store = self.runtime, self.store
        self.runtime.updates.desktop_managed = True
        self.runtime.model_center = SimpleNamespace(busy=0, catalog_inflight=())
        self.runtime.auth_sessions = SimpleNamespace(busy=0)
        self.runtime.import_in_progress = False
        self.runtime.maintenance_lock = threading.Lock()
        self.runtime.wake = threading.Event()
        for endpoint, function, fails in [('/api/backup', 'backup', False),
                                           ('/api/rehearse-restore', 'rehearse_restore', True)]:
            with self.subTest(endpoint=endpoint):
                entered, release = threading.Event(), threading.Event()
                responses = []
                def copy(*args, **kwargs):
                    entered.set()
                    self.assertTrue(release.wait(5))
                    if fails:
                        raise ValueError('fixture copy failure')
                    return {'id': self.identifier}
                poster = threading.Thread(target=lambda: responses.append(
                    self.request(endpoint, 'POST', {'id': self.identifier})), daemon=True)
                with patch.object(storage_tools, function, side_effect=copy):
                    poster.start()
                    self.assertTrue(entered.wait(2))
                    try:
                        prepared = readiness(self.runtime, 'prepare', '0.5.999')
                        self.assertFalse(prepared['ready'])
                        self.assertIn('background_operations', prepared['reasons'])
                        self.assertTrue(updates.work_busy())
                        with self.assertRaisesRegex(ValueError, 'active operations'):
                            readiness(self.runtime, 'commit', lease=prepared['barrier']['lease'])
                    finally:
                        release.set()
                        poster.join(3)
                self.assertFalse(poster.is_alive())
                self.assertTrue(readiness(self.runtime)['ready'])
                self.assertFalse(updates.work_busy())
                readiness(self.runtime, 'cancel', lease=prepared['barrier']['lease'])
                self.assertEqual(responses[0][0], 400 if fails else 200)

    def test_backup_endpoint_still_publishes_backup_file(self):
        status, _, payload = self.request("/api/backup", "POST")
        self.assertEqual(status, 200)
        result = json.loads(payload)
        self.assertEqual(set(result), {"id", "bytes", "created"})
        self.assertTrue((self.backups / (result["id"] + ".sqlite3")).is_file())

    def test_rehearsal_report_path_is_confined_to_state_directory(self):
        from adaptive_rsi import storage_tools

        snapshot = storage_tools.backup(self.store)
        victim = self.root / "victim.txt"
        victim.write_text("ORIGINAL CONTENT")
        cases = [
            # 状态目录之外的绝对路径与相对逃逸都不得写文件。
            str(victim),
            str(self.store.root / "reports" / ".." / ".." / "victim.txt"),
        ]
        for destination in cases:
            status, _, body = self.request("/api/rehearse-restore", "POST",
                                           {"id": snapshot["id"], "report": destination})
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body)["error"], "report_outside_state_directory")
        self.assertEqual(victim.read_text(), "ORIGINAL CONTENT")

        # 状态目录内的合法目标（reports/ 与 backups/ 下）仍然允许。
        for destination in (str(self.store.root / "reports" / "api-rehearsal.json"),
                            str(self.store.root / "backups" / "api-rehearsal.json")):
            status, _, body = self.request("/api/rehearse-restore", "POST",
                                           {"id": snapshot["id"], "report": destination})
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["valid"])
            self.assertTrue(Path(destination).is_file())

    def test_rehearsal_default_report_path_rejects_symlinked_reports_dir(self):
        from adaptive_rsi import storage_tools

        snapshot = storage_tools.backup(self.store)
        # 默认路径分支（report 省略或为 true）经 reports/ 目录；它是指向状态目录
        # 外部的符号链接时同样不得写出界外文件。
        outside = self.root / "escaped-reports"
        outside.mkdir()
        reports_link = self.store.root / "reports"
        reports_link.symlink_to(outside, target_is_directory=True)
        escaped = outside / f"rehearsal-{snapshot['id']}.json"

        for body in ({"id": snapshot["id"]}, {"id": snapshot["id"], "report": True}):
            status, _, payload = self.request("/api/rehearse-restore", "POST", body)
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(payload)["error"], "report_outside_state_directory")
            self.assertFalse(escaped.exists())

    def test_rehearsal_report_read_rejects_symlinked_file(self):
        reports = self.store.root / "reports"
        reports.mkdir()
        # 合法报告仍按原样返回，字段结构不变。
        report = {"id": self.identifier, "valid": True, "source": "fixture"}
        report_file = reports / f"rehearsal-{self.identifier}.json"
        report_file.write_text(json.dumps(report), encoding="utf-8")
        status, _, body = self.request(f"/api/rehearsal?id={self.identifier}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), report)

        # 同一路径替换为指向状态目录外文件的符号链接后不得跟随读取。
        secret = self.root / "secret.txt"
        secret.write_text('{"leaked":"SECRET-FILE-CONTENT"}', encoding="utf-8")
        report_file.unlink()
        report_file.symlink_to(secret)
        for endpoint in ("/api/rehearsal", "/api/rehearse-restore"):
            with self.subTest(endpoint=endpoint):
                status, _, body = self.request(f"{endpoint}?id={self.identifier}")
                self.assertEqual(status, 400)
                self.assertNotIn(b"SECRET-FILE-CONTENT", body)
                self.assertEqual(json.loads(body)["error"], "Rehearsal report not found")

    def test_rehearsal_report_read_rejects_symlinked_reports_directory(self):
        outside = self.root / "outside-reports"
        outside.mkdir()
        (outside / f"rehearsal-{self.identifier}.json").write_text(
            '{"leaked":"SECRET-FILE-CONTENT"}', encoding="utf-8")
        (self.store.root / "reports").symlink_to(outside, target_is_directory=True)
        status, _, body = self.request(f"/api/rehearsal?id={self.identifier}")
        self.assertEqual(status, 400)
        self.assertNotIn(b"SECRET-FILE-CONTENT", body)

    def test_openapi_document_covers_every_dispatched_api_route(self):
        # 文档由 OPENAPI_ROUTES 生成；从 _do_GET/_do_POST 的字面量重新推导路由集合，
        # 新增或改名却漏登记时这里会点名缺哪条。
        source = (Path(__file__).resolve().parents[1] / "adaptive_rsi" / "server.py").read_text()
        handler = next(node for node in ast.parse(source).body
                       if isinstance(node, ast.ClassDef) and node.name == "Handler")
        functions = {node.name: node for node in handler.body
                     if isinstance(node, ast.FunctionDef)}
        # 前缀匹配是兜底分支，不是独立路由。
        prefixes = {"/api/", "/api/auth/", "/api/model-center/"}
        dispatched = {}
        for name, method in (("_do_GET", "get"), ("_do_POST", "post")):
            for node in ast.walk(functions[name]):
                if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                        and node.value.startswith("/api/") and node.value not in prefixes):
                    dispatched.setdefault(node.value, set()).add(method)
        status, _, payload = self.request("/api/contract?format=openapi")
        self.assertEqual(status, 200)
        document = {path: set(item) for path, item in json.loads(payload)["paths"].items()}
        self.assertEqual([], sorted(set(dispatched) - set(document)),
                         "OpenAPI 文档缺少已实现路由")
        self.assertEqual([], sorted(set(document) - set(dispatched)),
                         "OpenAPI 文档包含未实现的路由")
        for path in sorted(dispatched):
            self.assertEqual(sorted(dispatched[path]), sorted(document[path]), path)

    def test_openapi_document_states_transport_gate(self):
        # be-429：只列路由的文档会让照文档写的客户端在分派前撞上不解释的 403；
        # 文档必须写明 Host allowlist 与每个写请求的 Origin/CSRF 要求。
        status, headers, payload = self.request("/api/contract?format=openapi")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
        document = json.loads(payload)
        self.assertEqual(document["servers"][0], {"url": self.server.origin})
        self.assertTrue(all(entry["url"].split("://", 1)[1] in self.server.allowed_hosts
                            for entry in document["servers"]))
        description = document["info"]["description"]
        for required in ("Host", "allowlist", "Origin", CSRF_HEADER, "Content-Type"):
            self.assertIn(required, description)
        parameters = document["components"]["parameters"]
        self.assertEqual((parameters["Origin"]["name"], parameters["Origin"]["in"]), ("Origin", "header"))
        self.assertEqual((parameters["Csrf"]["name"], parameters["Csrf"]["in"]), (CSRF_HEADER, "header"))
        self.assertTrue(parameters["Origin"]["required"] and parameters["Csrf"]["required"])
        self.assertEqual(document["components"]["securitySchemes"]["sessionCookie"]["name"],
                         self.server.cookie)
        self.assertEqual(document["components"]["schemas"]["Error"]["required"], ["error"])
        for path, methods in document["paths"].items():
            for method, operation in methods.items():
                responses = operation["responses"]
                self.assertLessEqual({"200", "400", "401", "403"}, set(responses), (path, method))
                self.assertEqual(responses["403"]["content"]["application/json"]["schema"],
                                 {"$ref": "#/components/schemas/Error"})
                refs = [parameter["$ref"] for parameter in operation.get("parameters", [])]
                if method == "post":
                    self.assertEqual(refs, ["#/components/parameters/Origin",
                                            "#/components/parameters/Csrf"], path)
                    self.assertTrue(operation["requestBody"]["required"], path)
                else:
                    self.assertEqual([], refs, path)
        # 文档里的头名就是分派前实际校验的头：换成错误值仍然 403，文档没有说谎。
        status, _, _ = self.request("/api/config", "POST", {"values": {}},
                                    headers={CSRF_HEADER: "not-the-token"})
        self.assertEqual(status, 403)

    def test_connection_gate_releases_permit_when_thread_spawn_fails(self):
        # Thread.start() 抛错时 process_request 必须退还 gate 名额，
        # 否则反复失败会耗尽信号量并让服务器永久拒接新连接。
        gate = self.server._connection_gate
        before = gate._value
        with patch("socketserver.ThreadingMixIn.process_request", side_effect=RuntimeError("spawn failed")):
            fake_request = MagicMock()
            for _ in range(3):
                with self.assertRaises(RuntimeError):
                    self.server.process_request(fake_request, ("127.0.0.1", 0))
        self.assertEqual(gate._value, before)


if __name__ == "__main__":
    unittest.main()
