import hmac
import html
import json
import mimetypes
import os
import re
import secrets
import select
import sqlite3
import stat
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__, model_center, candidate_artifacts
from .build import BUILD_ID
from .dashboard import records
from .store import StoreBusy, decode_object, decode_evidence
from .settlement import SettlementError, summary as settlement_summary
from .task_revisions import TaskRevisionConflict, latest_run_id, task_version
from .adapters import detect
from .catalog import CatalogError, list_models
from .credentials import CredentialError
from .model_center import CenterError
from .telemetry import quality_summary
from .config import BUILTIN_PROVIDERS
from .contracts import API_VERSION, GUARDRAIL_REQUESTS, descriptor
from .evolution import Evolution
from .maintenance import MAINTENANCE_INTERVAL
from .operations import OperationNotFound
from .release import ReconciliationRejected
from .updates import UpdateInProgress, atomic_json


from .server_validation import (SAFE_ERROR_CODES, SAFE_VALIDATION_MESSAGES, RequestError,
                                project_display_name, configuration_error)


STREAM_HEARTBEAT = 15

# Every literal /api route dispatched by Handler._do_GET and Handler._do_POST.
# The OpenAPI document is generated from this catalog; tests.test_server_hardening
# compares it with the dispatch code and names any route missing from either side.
# Prefix matches (/api/, /api/auth/, /api/model-center/) are fallbacks, not routes.
OPENAPI_ROUTES = """
GET /api/attention
POST /api/auth/cancel
POST /api/auth/complete
POST /api/auth/key
POST /api/auth/logout
GET /api/auth/providers
GET /api/auth/session
POST /api/auth/start
GET /api/auth/status
GET /api/backup
POST /api/backup
POST /api/cancel
GET /api/candidate
GET /api/capabilities
POST /api/cases
POST /api/config
GET /api/config-history
POST /api/config/repair
POST /api/config/repair-global
POST /api/config/undo
GET /api/contract
POST /api/deliver
POST /api/desktop-update
GET /api/diagnostics
POST /api/diagnostics/export
GET /api/diagnostics/preview
GET /api/diff-files
GET /api/desktop/queue
GET /api/observatory/inbox
GET /api/run-tools
GET /api/events
GET /api/events/stream
POST /api/evolution/promote
POST /api/goal
GET /api/health
GET /api/maintenance-review
POST /api/maintenance-review
GET /api/mobile
GET /api/model-center
POST /api/model-center/diagnose
POST /api/model-center/fetch
POST /api/model-center/model
POST /api/model-center/probe
POST /api/model-center/provider
POST /api/model-center/remove
POST /api/model-center/resume
POST /api/model-center/routes
POST /api/models
GET /api/models/discover
POST /api/models/preset/preview
GET /api/monitoring-feedback
GET /api/observatory/summary
GET /api/observatory/lineage
GET /api/observatory/repo-map
GET /api/observatory/learning
POST /api/observatory/learning/decide
POST /api/observatory/knowledge/revoke
POST /api/observatory/guardrails/compile
POST /api/observatory/guardrails/replay
POST /api/observatory/guardrails/promote
POST /api/observatory/guardrails/retire
GET /api/operation
GET /api/operations
POST /api/operations
POST /api/operations/cancel
GET /api/patch
POST /api/pause
POST /api/project/archive
POST /api/project/restore
POST /api/projects
POST /api/projects/import
POST /api/projects/preview
GET /api/readiness
GET /api/rehearsal
POST /api/rehearsal
GET /api/rehearse-restore
POST /api/rehearse-restore
POST /api/release-abandon
POST /api/release-authorize
GET /api/release-candidates
POST /api/release-resolve
POST /api/release-retry
GET /api/release-status
GET /api/release-workflows
POST /api/request
POST /api/retry
POST /api/revert-code
POST /api/rollback
GET /api/run
POST /api/session/rotate
GET /api/shutdown-status
GET /api/state
GET /api/storage
GET /api/sys-metrics
GET /api/task
GET /api/task-blockers
GET /api/task-cancel-preview
GET /api/task-groups
GET /api/task-interventions
GET /api/task-revision
GET /api/task-revisions
GET /api/task-runs
POST /api/task/revise
POST /api/task/schedule
POST /api/task/schedule-time
POST /api/task/settlement/resolve
POST /api/task/value-feedback
GET /api/tasks/batch
POST /api/tasks/batch
GET /api/tasks/batches
POST /api/updates/apply
POST /api/updates/check
GET /api/usage
GET /api/workflow-metrics
"""


# Every write must carry the token from GET /api/contract in this header. The
# dispatch guard and the generated document read the same constant, so the
# document cannot name a header the server does not check.
CSRF_HEADER = "X-RSI-CSRF"


def _openapi_json(schema):
    return {"content": {"application/json": {"schema": schema}}}


def openapi_paths():
    """Return OpenAPI path items generated from the declared route catalog.

    Every operation documents the responses of the transport gate the handler
    applies before dispatch (Host allowlist, session cookie); writes also
    declare the Origin and CSRF header they require. Without them the request
    is answered 403 before the route logic runs, which is why a client written
    from a bare route list meets unexplained failures.
    """
    error = {"$ref": "#/components/schemas/Error"}
    denied = {
        "400": {"description": "Invalid request body or parameters", **_openapi_json(error)},
        "401": {"description": "Session cookie missing or invalid (error_code=session_required)",
                **_openapi_json(error)},
        "403": {"description": "Host not in the allowlist, or Origin/CSRF mismatch",
                **_openapi_json(error)},
    }
    paths = {}
    for entry in OPENAPI_ROUTES.strip().splitlines():
        method, path = entry.split()
        operation = {"responses": {"200": {"description": "JSON response"}, **denied}}
        if path in ("/api/task/revise", "/api/retry"):
            operation["description"] = ("Optional expected_run_id (empty before the first run) and task_revision "
                                        "from the displayed task or run. Replay the same intent with request_id.")
            operation["responses"]["409"] = {"description": "Task or latest run changed", **_openapi_json(error)}
        if path == "/api/events/stream":
            operation["description"] = ("Same-origin SSE. Optional project, since and runtime_epoch query parameters. "
                                        "Last-Event-ID takes precedence over since. Refresh state on resync.")
            operation["responses"]["200"] = {"description": "snapshot, update and resync events",
                "content": {"text/event-stream": {"schema": {"type": "string"}}}}
            operation["responses"]["429"] = {"description": "Stream limit reached", **_openapi_json(error)}
        if method == "POST":
            operation["parameters"] = [{"$ref": "#/components/parameters/Origin"},
                                       {"$ref": "#/components/parameters/Csrf"}]
            operation["requestBody"] = {
                "required": True,
                "description": "JSON object with Content-Type application/json and a non-empty body",
                **_openapi_json(GUARDRAIL_REQUESTS.get(path.removeprefix("/api/observatory/"), {"type": "object"}))}
        paths.setdefault(path, {})[method.lower()] = operation
    return paths


def openapi_document(origin, local_origin, cookie_name):
    """OpenAPI 3.1 document: the declared routes plus the transport rules."""
    servers = [{"url": origin}]
    if local_origin != origin:
        # Both netlocs pass the Host allowlist; naming only the public origin
        # would leave a localhost client unable to tell which Host to send.
        servers.append({"url": local_origin})
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Adaptive RSI local API",
            "version": str(API_VERSION),
            "description": (
                "Every literal /api route this server dispatches. Prefix fallbacks (/api/, "
                "/api/auth/, /api/model-center/) are not individual routes. Every request needs a "
                "Host header from the server allowlist (the server origin or its local origin); "
                "any other Host is answered 403 before dispatch. Reads also need the session "
                "cookie from the URL printed by adaptive-rsi serve/open. Every write needs an "
                "Origin equal to the console origin, the " + CSRF_HEADER + " header holding the "
                "csrf token returned by GET /api/contract, and a JSON object body with "
                "Content-Type application/json; a missing or mismatched Origin/CSRF pair is "
                "answered 403 before the route runs. Errors are JSON objects whose error_code "
                "values are listed by GET /api/contract."),
        },
        "servers": servers,
        "paths": openapi_paths(),
        "security": [{"sessionCookie": []}],
        "components": {
            "securitySchemes": {"sessionCookie": {
                "type": "apiKey", "in": "cookie", "name": cookie_name,
                "description": "Console session cookie; open the URL printed by adaptive-rsi "
                               "serve/open, and send a Host header from the server allowlist"}},
            "parameters": {
                "Origin": {"name": "Origin", "in": "header", "required": True,
                           "description": "Console origin (the server origin or its local origin); "
                                          "any other value is answered 403",
                           "schema": {"type": "string"}},
                "Csrf": {"name": CSRF_HEADER, "in": "header", "required": True,
                         "description": "csrf token returned by GET /api/contract",
                         "schema": {"type": "string"}},
            },
            "schemas": {"Error": {
                "type": "object", "required": ["error"],
                "properties": {
                    "error": {"type": "string"},
                    "error_code": {"type": "string", "description":
                                   "Stable code; the authoritative list is descriptor().errors "
                                   "from GET /api/contract"},
                }}},
        },
    }


# POST body fields that reach SQLite bindings must be scalars. A dict/list
# raises sqlite3.ProgrammingError, which the error boundary keeps as a 500 bug
# signal; validate these fields once at the POST entry instead. Fields the
# callee validates itself (enum kinds, bools, ints, nested objects) stay out.
_POST_FIELD_TYPES = {
    "/api/operations/cancel": {"id": str},
    "/api/model-center/fetch": {"provider": str, "project": str},
    "/api/model-center/probe": {"provider": str, "model": str, "project": str},
    "/api/model-center/diagnose": {"provider": str, "model": str, "project": str},
    "/api/model-center/provider": {"provider": dict, "project": str},
    "/api/model-center/remove": {"provider": str, "project": str},
    "/api/model-center/model": {"provider": str, "project": str},
    "/api/model-center/routes": {"models": dict, "project": str, "inherit": list},
    "/api/model-center/resume": {"provider": str, "project": str},
    "/api/project/archive": {"project": str, "confirmation": str},
    "/api/project/restore": {"project": str, "confirmation": str},
    "/api/config": {"values": dict, "project": str, "inherit": list},
    "/api/config/undo": {"project": str, "revision": int, "expected": int},
    "/api/config/repair": {"project": str, "confirmation": str},
    "/api/config/repair-global": {"confirmation": str},
    "/api/release-retry": {"project": str, "run": str, "kind": str},
    "/api/release-resolve": {"project": str, "run": str, "kind": str, "target": str},
    "/api/release-abandon": {"project": str, "run": str, "kind": str, "reason": str, "target": str},
    "/api/release-authorize": {"project": str, "kind": str, "workflow": str},
    "/api/maintenance-review": {"project": str, "start": str, "token": str, "rules": list, "schedule": bool},
    "/api/goal": {"project": str, "text": str, "request_id": str, "run_once": bool},
    "/api/task/revise": {"task": str, "supplement": str, "reason": str, "request_id": str,
                         "expected_run_id": str, "task_revision": str},
    "/api/task/value-feedback": {"project": str, "task": str, "run": str, "rating": str, "note": str},
    "/api/tasks/batch": {"project": str, "tasks": list, "action": str, "request_id": str},
    "/api/task/schedule-time": {"task": str},
    "/api/task/schedule": {"task": str, "reason": str},
    "/api/request": {"project": str, "kind": str},
    "/api/pause": {"project": str, "paused": bool},
    "/api/retry": {"task": str, "reason": str, "force": bool, "candidate_review": str, "run_once": bool,
                   "expected_run_id": str, "task_revision": str, "request_id": str},
    "/api/task/settlement/resolve": {"task": str, "call_id": str, "expected_run_id": str, "resolution": str,
                                     "reason": str, "request_id": str, "run_once": bool},
    "/api/cancel": {"task": str, "cascade": bool, "reason": str},
    "/api/deliver": {"run": str, "reason": str, "revision": str},
    "/api/rollback": {"candidate": str},
    "/api/evolution/promote": {"candidate": str},
    "/api/revert-code": {"run": str},
    "/api/cases": {"project": str, "manifest": dict},
}


def maintenance_status(store, running=False, now=None):
    """Expose the maintenance pass as structured state instead of event history.

    只读 settings 的 ``maintenance-last`` / ``maintenance-retry``：缺失表示尚未
    跑过，损坏或类型不符退化为 null，状态记录本身出错不能把 /api/sys-metrics
    变成 500。字段形状固定，便于前端与运维脚本直接消费；不返回失败消息原文，
    避免把运行路径带进接口。
    """
    now = time.time() if now is None else now
    last = store.setting("maintenance-last", 0)
    # 只接受有限的正时间戳；超大整数转 float 会溢出，损坏值一律降级为 null。
    last_success = float(last) if type(last) in (int, float) and 0 < last <= 2 ** 62 else None

    retry = store.setting("maintenance-retry", {})
    failures, retry_at = None, None
    if retry is None or retry == {}:
        # 新装状态或成功一轮后清掉了退避记录：没有连续失败。
        failures = 0
    elif isinstance(retry, dict):
        count = retry.get("failures", 0)
        failures = count if type(count) is int and count >= 0 else None
        try:
            deadline = float(retry.get("retry_at", 0))
        except (TypeError, ValueError):
            deadline = 0.0
        # 已过期的退避不是「待重试」；下一次到期回落到常规周期。
        retry_at = deadline if 0 < deadline < float("inf") and deadline > now else None

    next_due = retry_at
    if next_due is None and last_success is not None:
        next_due = last_success + MAINTENANCE_INTERVAL
    return {"running": bool(running), "last_success": last_success, "next_due": next_due,
            "failures": failures, "retry_at": retry_at, "degraded": None}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32
    # 未认证的慢速连接不能无限占用线程；同时打开的连接数超过上限时直接拒绝。
    max_connections = 64

    def server_bind(self):
        # 本地控制台不需要反向 DNS；解析阻塞不能拖住更新后的启动。
        TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]

    def __init__(self, runtime, port=0, session=None, public_url=None):
        if public_url:
            parsed = urlparse(public_url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.path not in ["", "/"] or parsed.query or parsed.fragment:
                raise ValueError("Public URL must be an HTTPS origin without path, credentials or query")
        self.runtime = runtime
        self.assets = {p.name: p.read_bytes() for p in (Path(__file__).parent / "web").iterdir() if p.is_file()}
        self.token = secrets.token_urlsafe(32)
        self.csrf = secrets.token_urlsafe(32)
        self._connection_gate = threading.BoundedSemaphore(self.max_connections)
        self.desktop_root = Path(__file__).resolve().parents[1] / "desktop" / "ui" / "dist"
        self._request_slot = threading.local()
        self._stream_gate = threading.BoundedSemaphore(8)
        self._streams_closed = threading.Event()
        self._session_lock = threading.RLock()
        self._diagnostic_snapshots = {}
        self._storage_usage_gate = threading.Lock()
        self._backup_gate = threading.BoundedSemaphore(2)
        self._security_lock = threading.Lock()
        self._failure_window = 0.0
        self._failures = 0
        self._audit_after = 0.0
        self._audit_suppressed = 0
        super().__init__(("127.0.0.1", port), Handler)
        self.local_origin = "http://127.0.0.1:" + str(self.server_port)
        self.origin = (public_url or (session or {}).get("public_url") or self.local_origin).rstrip("/")
        self.allowed_hosts = {urlparse(self.origin).netloc, urlparse(self.local_origin).netloc}
        self.cookie = "rsi_" + str(self.server_port)
        self.url = self.origin + "/?token=" + self.token
        if session:
            if session["origin"] != self.origin or session["cookie"] != self.cookie:
                raise RuntimeError("Restart session does not match this listener")
            self.token, self.csrf, self.url = session["token"], session["csrf"], session["url"]

    def process_request(self, request, client_address):
        if not self._connection_gate.acquire(blocking=False):
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            # 线程未能启动时 process_request_thread 不会运行，须在此退还名额，
            # 否则反复失败会把 gate 耗尽并永久拒接新连接。
            self._connection_gate.release()
            raise

    def process_request_thread(self, request, client_address):
        self._request_slot.gate = self._connection_gate
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slot.gate.release()

    def server_close(self):
        self._streams_closed.set()
        super().server_close()

    def cookie_header(self, host):
        return (self.cookie + "=" + self.token + "; Path=/; HttpOnly; SameSite=Strict" +
                ("; Secure" if self.origin.startswith("https://") and host == urlparse(self.origin).netloc else ""))

    def security_failure(self, reason, authentication=False):
        """全监听器有界计数；不信任代理 IP 头，也不保留攻击者可扩展的键。"""
        now = time.monotonic()
        with self._security_lock:
            if now >= self._failure_window:
                self._failure_window, self._failures = now + 60, 0
            if authentication:
                self._failures += 1
            limited = authentication and self._failures > 30
            audit = now >= self._audit_after
            suppressed = self._audit_suppressed
            if audit:
                self._audit_after, self._audit_suppressed = now + 60, 0
            else:
                self._audit_suppressed += 1
        if audit:
            try:
                self.runtime.store.event("security_failure", "Console request rejected",
                                         data={"reason": reason, "suppressed": suppressed})
            except (OSError, RuntimeError, sqlite3.Error):
                pass  # 审计不可用不能改变认证判断或回显数据库异常。
        return max(1, int(self._failure_window - now) + 1) if limited else 0

    def rotate_session(self):
        """先私有原子落盘，成功后发布新会话；失败时保留现有登录。"""
        with self._session_lock:
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            url = self.origin + "/?token=" + token
            path = self.runtime.store.root / "server.json"
            # 不读取旧 session 文件，避免跟随链接读取任意文件；会话字段均由监听器生成。
            session = {"origin": self.origin, "local_origin": self.local_origin,
                       "public_url": self.origin if self.origin != self.local_origin else None,
                       "cookie": self.cookie, "token": token, "csrf": csrf,
                       "url": url, "pid": os.getpid()}
            atomic_json(path, session)
            self.token, self.csrf, self.url = token, csrf, url
            self._diagnostic_snapshots.clear()
            return {"url": url, "csrf": csrf}


    def diagnostic_snapshot(self, token, snapshot=None):
        if snapshot is None:
            from .storage_tools import diagnostic_preview
            body = json.dumps(diagnostic_preview(self.runtime.store), ensure_ascii=False,
                              sort_keys=True, indent=2, allow_nan=False)
        with self._session_lock:
            if not hmac.compare_digest(token, self.token):
                return None
            now = time.monotonic()
            if snapshot is not None:
                expiry, body = self._diagnostic_snapshots.get(snapshot, (0, None))
                return {"body": body} if expiry > now else None
            expired = [key for key, (expiry, _) in self._diagnostic_snapshots.items() if expiry <= now]
            for key in expired:
                del self._diagnostic_snapshots[key]
            if len(self._diagnostic_snapshots) >= 64:
                del self._diagnostic_snapshots[next(iter(self._diagnostic_snapshots))]
            snapshot = secrets.token_hex(16)
            self._diagnostic_snapshots[snapshot] = (now + 600, body)
            return {"snapshot": snapshot, "body": body}


def _start_response(handler, code, headers=None, content_type=None, length=None):
    """Send status, shared security headers and one response's fixed headers."""
    handler.send_response(code)
    handler.headers_common()
    for key, value in (headers or {}).items():
        handler.send_header(key, value)
    if getattr(handler, "_request_id", None):
        handler.send_header("X-RSI-Request-ID", handler._request_id)
    if content_type:
        handler.send_header("Content-Type", content_type)
    if length is not None:
        handler.send_header("Content-Length", str(length))
    handler.end_headers()


class Handler(BaseHTTPRequestHandler):
    # 慢速或悬挂的连接最多占用线程 30 秒；超时由 handle_one_request 关闭连接。
    timeout = 30

    def log_message(self, *args):
        pass

    def headers_common(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

    def respond(self, data, code=200, content_type="application/json; charset=utf-8", headers=None):
        self._response_status = code
        error = data.get("error_code", data.get("catalog_error")) if isinstance(data, dict) else None
        self._response_error_code = (error if isinstance(error, str) and re.fullmatch(r"[a-z0-9_]{1,100}", error)
                                     else "http_" + str(code)) if code >= 400 else ""
        payload = json.dumps(data, ensure_ascii=False).encode() if content_type.startswith("application/json") else data
        if isinstance(payload, str):
            payload = payload.encode()
        try:
            _start_response(self, code, headers=headers, content_type=content_type, length=len(payload))
            # HEAD shares GET's status and headers, including Content-Length,
            # but never transfers a representation body (RFC 9110 9.3.2).
            if getattr(self, "command", "") != "HEAD":
                self.wfile.write(payload)
        except OSError:
            # Aborted browser fetches are normal during navigation; socket write
            # timeouts on slow clients are OSError subclasses as well. Do not
            # retry a response to a dead socket, and mark the delivery as
            # interrupted so request_log does not record it as a real success.
            self.close_connection = True
            self._response_status = 500
            self._response_error_code = "response_interrupted"

    def redirect(self, location, headers=None):
        """A 303 is a real response: it must carry the shared headers and request id."""
        self._response_status, self._response_error_code = 303, ""
        try:
            _start_response(self, 303, headers={**(headers or {}), "Location": location}, length=0)
        except OSError:
            self.close_connection = True
            self._response_status = 500
            self._response_error_code = "response_interrupted"

    def method_not_allowed(self):
        # An unimplemented method on our own listener is not RFC 9110 501
        # ("method not recognized"); the method is known but not offered here.
        # The request body was never read, so the connection must not be reused.
        path = getattr(self, "path", "") or ""
        allowed = "GET, HEAD, POST, OPTIONS" if path.startswith("/api/") else "GET, HEAD, OPTIONS"
        self.close_connection = True
        self.respond({"error": "Method not allowed", "error_code": "http_405"}, 405,
                     headers={"Allow": allowed, "Connection": "close"})

    def send_error(self, code, message=None, explain=None):
        """Protocol errors bypass route dispatch; keep the same header contract.

        BaseHTTPRequestHandler answers unimplemented methods with 501 and other
        parse failures with an HTML page, none of which pass through respond().
        API callers get JSON, static callers keep the HTML page, and both get
        no-store/CSP/nosniff plus a request id.
        """
        if not getattr(self, "_request_id", None):
            self._request_id = secrets.token_hex(8)
        if int(code) == 501:
            return self.method_not_allowed()
        short, long = self.responses.get(code, ("???", "???"))
        detail = str(message or short)
        if str(getattr(self, "path", "")).startswith("/api/"):
            self.close_connection = True
            self.respond({"error": detail, "error_code": "http_" + str(int(code))}, int(code),
                         headers={"Connection": "close"})
            return
        payload = (self.error_message_format % {
            "code": int(code), "message": html.escape(detail, quote=False),
            "explain": html.escape(str(explain or long), quote=False)}).encode("utf-8", "replace")
        self._response_status, self._response_error_code = int(code), "http_" + str(int(code))
        self.close_connection = True
        try:
            _start_response(self, code, headers={"Connection": "close"},
                            content_type="text/html; charset=utf-8", length=len(payload))
            if getattr(self, "command", "") != "HEAD":
                self.wfile.write(payload)
        except OSError:
            self.close_connection = True

    def api_error(self, exc):
        if isinstance(exc, (candidate_artifacts.CandidateError, SettlementError, TaskRevisionConflict)):
            self.respond({"error": str(exc), "error_code": exc.code}, exc.status)
            return
        if isinstance(exc, RequestError):
            payload = {"error": str(exc)}
            code = getattr(exc, "code", None)
            if isinstance(code, str) and code in SAFE_ERROR_CODES:
                payload["error_code"] = code
            self.respond(payload, 400)
            return
        if isinstance(exc, StoreBusy):
            # 连接容量或写锁的瞬时争用不是服务端缺陷：给出可重试的 503。
            # 此时数据库仍然满载，写 request_log 会再等一轮容量预算，直接跳过。
            self._request_log_skipped = True
            self.respond({"error": "Database is busy; retry shortly", "error_code": "store_busy"},
                         503, headers={"Retry-After": "1"})
            return
        code = getattr(exc, "code", None)
        code = code if isinstance(code, str) and (code in SAFE_ERROR_CODES or
                    re.fullmatch(r"opencode_incompatible_[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", code)) else None
        if isinstance(exc, UpdateInProgress):
            self.respond({"error": "Software update in progress", "error_code": "update_in_progress"}, 503)
        elif code:
            key = "catalog_error" if isinstance(exc, (CenterError, CredentialError, CatalogError)) else "error_code"
            self.respond({"error": "Request failed: " + code, key: code},
                         409 if code == "auth_credentials_busy" else 400)
        elif isinstance(exc, ValueError) and str(exc) in SAFE_VALIDATION_MESSAGES:
            extra = {}
            if urlparse(self.path).path in {'/api/config', '/api/model-center/routes'}:
                from .error_details import detail
                extra = detail(exc)
            self.respond({"error": str(exc), "error_code": "validation_error", **extra}, 400)
        elif isinstance(exc, (ValueError, KeyError, TypeError)):
            path = urlparse(self.path).path
            if path in {"/api/config", "/api/model-center/routes"}:
                from .error_details import detail
                self.respond({"error": "Check configuration field names, types, model routes and timezone",
                              "error_code": "invalid_configuration", **detail(exc)}, 400)
            else:
                self.respond({"error": "Invalid request", "error_code": "invalid_request"}, 400)
        else:
            self.respond({"error": "Request could not be completed", "error_code": "internal_error"}, 500)

    def backup(self, path, params):
        if not self.server._backup_gate.acquire(blocking=False):
            self.respond({"error": "Backup downloads busy"}, 429, headers={"Retry-After": "1"})
            return
        try:
            # 同一个 fd 用于检查、长度和传输；不跟随符号链接，不打开 FIFO 阻塞线程。
            flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
            try:
                descriptor = os.open(path, flags)
            except FileNotFoundError:
                raise RequestError("Backup not found") from None
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise RequestError("Invalid backup file")
                size = info.st_size
                # Bound work by the size of the open snapshot and retain an idle socket timeout.
                minimum_rate = 512 * 1024
                transfer_budget = 120 + (size + minimum_rate - 1) // minimum_rate
                if params.get("format", [""])[0] == "manifest":
                    from .storage_tools import verify_backup
                    import hashlib
                    deadline = time.monotonic() + transfer_budget
                    try:
                        verification = verify_backup(path, deadline=deadline)
                    except (ValueError, OSError, sqlite3.Error):
                        raise RequestError("Backup verification failed") from None
                    if verification["bytes"] != size:
                        raise RequestError("Backup size changed")
                    digest = hashlib.sha256()
                    remaining = size
                    while remaining:
                        if time.monotonic() >= deadline:
                            raise RequestError("Backup verification timed out")
                        chunk = stream.read(min(64 * 1024, remaining))
                        if not chunk:
                            raise RequestError("Backup size changed")
                        digest.update(chunk)
                        remaining -= len(chunk)
                    self.respond({
                        "format": 1,
                        "backup": {"id": path.stem, "bytes": size,
                                   "schema_version": verification["schema_version"],
                                   "sha256": digest.hexdigest()},
                        "restore": {"artifacts_restored": False, "projects_paused": True,
                                    "credentials_require_reconnect": True},
                        "instructions": "adaptive-rsi --state-dir /NEW/STATE restore /PATH/" + path.name,
                    })
                    return
                if params.get("format", [""])[0] == "json":
                    import base64
                    try:
                        offset = int(params.get("offset", [0])[0])
                    except (ValueError, TypeError):
                        raise RequestError("Invalid backup offset")
                    if not 0 <= offset <= size:
                        raise RequestError("Invalid backup offset")
                    stream.seek(offset)
                    chunk = stream.read(min(512 * 1024, size - offset))
                    self.respond({"data": base64.b64encode(chunk).decode("ascii"),
                                  "size": size, "offset": offset, "length": len(chunk)})
                    return
                self._response_status = 500
                self._response_error_code = "download_interrupted"
                self.send_response(200)
                self.headers_common()
                self.send_header("Content-Type", "application/vnd.sqlite3")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                if getattr(self, "command", "") == "HEAD":
                    # HEAD 只发送与 GET 相同的头，不传输整库内容。
                    self._response_status, self._response_error_code = 200, ""
                    self.close_connection = True
                    return
                remaining = size
                deadline = time.monotonic() + transfer_budget
                try:
                    while remaining:
                        budget = deadline - time.monotonic()
                        if budget <= 0:
                            break
                        self.connection.settimeout(min(self.timeout, budget))
                        chunk = stream.read(min(64 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                    if not remaining:
                        self.wfile.flush()
                        self._response_status = 200
                        self._response_error_code = ""
                except OSError:
                    pass  # 响应头已发出；断线或磁盘错误时只关闭连接，不再追加 JSON。
                finally:
                    self.close_connection = True
        finally:
            self.server._backup_gate.release()

    def authentication_failure(self):
        retry = self.server.security_failure("session_required", authentication=True)
        login_page = self.command in ("GET", "HEAD") and urlparse(self.path).path in ["/", "/index.html"]
        if retry and login_page:
            # 登录页是唯一的恢复入口：限流期间也要正常渲染，不能被第三方坏请求换成 JSON。
            self.respond(self.server.assets["login.html"], 429, "text/html; charset=utf-8",
                         headers={"Retry-After": str(retry)})
        elif retry:
            # 429 只抑制 API 请求，并用独立错误码与 401 的会话失效区分。
            self.respond({"error": "Too many authentication failures",
                          "error_code": "session_required_rate_limited"},
                         429, headers={"Retry-After": str(retry)})
        elif login_page:
            # HEAD 与 GET 共享登录页的 401 表示与头；respond() 负责不发送 body。
            self.respond(self.server.assets["login.html"], 401, "text/html; charset=utf-8")
        else:
            self.respond({"error": "Open the authenticated URL printed by adaptive-rsi serve/open", "error_code": "session_required"}, 401)
        return False

    @staticmethod
    def _token_matches(received, expected):
        """常量时间比较；非 ASCII 输入按不匹配处理而不是抛 TypeError 重置连接。"""
        try:
            return hmac.compare_digest(received.encode("utf-8", "surrogatepass"),
                                       expected.encode("utf-8", "surrogatepass"))
        except (AttributeError, ValueError):
            return False

    def authenticated(self):
        if self.headers.get("Host") not in self.server.allowed_hosts:
            self.server.security_failure("invalid_host")
            self.respond({"error": "Invalid Host"}, 403)
            return False
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            token = cookie[self.server.cookie].value if self.server.cookie in cookie else ""
        except Exception:
            token = ""
        if not self._token_matches(token, self.server.token):
            return self.authentication_failure()
        self._authenticated_token = token
        return True

    def desktop_asset(self, path):
        root = self.server.desktop_root
        try:
            if not (root / "index.html").is_file() or root.is_symlink():
                raise ValueError
            if path == "/desktop":
                return self.redirect("/desktop/")
            relative = unquote(path[len("/desktop/"):], errors="strict") or "index.html"
            parts = relative.split("/")
            if any(not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part) for part in parts):
                raise ValueError
            asset = root.joinpath(*parts).resolve(strict=True)
            if not asset.is_relative_to(root.resolve(strict=True)) or not asset.is_file():
                raise ValueError
            data = asset.read_bytes()
        except (OSError, RuntimeError, ValueError):
            return self.respond({"error": "Not found"}, 404)
        mime = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
        self.respond(data, content_type=mime)

    def event_stream(self, params):
        server = self.server
        origin = self.headers.get("Origin")
        if origin is not None and origin not in (server.origin, server.local_origin):
            return self.respond({"error": "Invalid origin"}, 403)
        project = params.get("project", [""])[0]
        resume = self.headers.get("Last-Event-ID") or params.get("since", [None])[0]
        epoch = params.get("runtime_epoch", [None])[0]
        if (project and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", project)) or (
                resume is not None and (not re.fullmatch("[0-9]{1,19}", resume) or int(resume) >= 2**63)):
            raise RequestError("Invalid stream cursor or project")
        if self.command == "HEAD":
            return self.respond(b"", content_type="text/event-stream")
        if not server._stream_gate.acquire(blocking=False):
            return self.respond({"error": "Too many streams"}, 429, headers={"Retry-After": "3"})
        # Transfer ownership only after authentication and stream admission.
        # The request thread releases its current semaphore on every exit path.
        server._request_slot.gate = server._stream_gate
        server._connection_gate.release()
        # A closing stream must not wait for a request-log write lock.
        self._request_log_skipped = True
        store = server.runtime.store
        bounds = store.event_bounds()
        cursor = int(resume) if resume is not None else bounds["latest"]
        current = store.runtime_epoch
        self.close_connection = True
        self._response_status, self._response_error_code = 200, ""

        def send(event, data, seq=None):
            prefix = f"id: {seq}\n" if seq is not None else ""
            self.wfile.write((prefix + "event: " + event + "\ndata: " + json.dumps(data) + "\n\n").encode())
            self.wfile.flush()

        def snapshot():
            return {"project": project, "runtime_epoch": store.runtime_epoch, "latest_seq": bounds["latest"]}

        try:
            _start_response(self, 200, {"X-Accel-Buffering": "no", "Connection": "close"},
                            "text/event-stream; charset=utf-8")
            send("snapshot", snapshot())
            heartbeat = time.monotonic() + STREAM_HEARTBEAT
            while not server._streams_closed.is_set() and self._authenticated_token == server.token:
                oldest = bounds["oldest"] or bounds["latest"] + 1
                if (epoch is not None and epoch != current or store.runtime_epoch != current
                        or cursor > bounds["latest"] or cursor < oldest - 1):
                    current = store.runtime_epoch
                    epoch = current
                    cursor = bounds["latest"]
                    send("resync", snapshot(), cursor)
                rows = store.events_since(cursor, project) if bounds["latest"] > cursor else []
                # Only state invalidations are replaceable. Keep every tool
                # boundary, and emit the surviving seqs in ascending order.
                pending = {}
                for row in rows:
                    key = (row["kind"], row.get("run"), row.get("stage"), row.get("status"))
                    if row["kind"] == "native_tool":
                        key = row["seq"]
                    pending[key] = row
                for row in sorted(pending.values(), key=lambda item: item["seq"]):
                    if self._authenticated_token != server.token:
                        return
                    cursor = row["seq"]
                    send("update", {**row, "runtime_epoch": current, "project": project}, cursor)
                if len(rows) < 128:
                    # Do not repeatedly scan other projects while this one is idle.
                    cursor = max(cursor, bounds["latest"])
                now = time.monotonic()
                if now >= heartbeat:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    heartbeat = now + STREAM_HEARTBEAT
                # EOF is readable even when there are no events to write.
                if select.select([self.connection], [], [], 0 if len(rows) == 128 else .1)[0]:
                    return
                bounds = store.event_bounds()
        except (OSError, sqlite3.Error, ValueError):
            # Headers already went out. Let clients recover via Last-Event-ID.
            return

    def _dispatch_GET(self):
        self._request_id = secrets.token_hex(8)
        self._request_log_skipped = False
        # The shutdown probe must stay readable while the runtime closes its
        # store; it only reads in-memory phase and counters.
        if urlparse(self.path).path == "/api/shutdown-status":
            return self._do_GET()
        with self.server.runtime.store.query_scope(request=self._request_id):
            return self._do_GET()

    def do_GET(self):
        return self._dispatch_GET()

    def do_HEAD(self):
        # Same status, headers and Content-Length as GET, without the body.
        return self._dispatch_GET()

    def do_OPTIONS(self):
        self._request_id = secrets.token_hex(8)
        path = urlparse(self.path).path
        allowed = "GET, HEAD, POST, OPTIONS" if path.startswith("/api/") else "GET, HEAD, OPTIONS"
        self._response_status, self._response_error_code = 204, ""
        try:
            _start_response(self, 204, headers={"Allow": allowed})
        except OSError:
            self.close_connection = True
            self._response_status, self._response_error_code = 500, "response_interrupted"

    def _record_get(self, request_id, started, error_code=""):
        """Record only the route shape, never query values, bodies or headers."""
        try:
            self.server.runtime.store.record_request(
                request_id, getattr(self, "command", "GET") or "GET", urlparse(self.path).path[:300],
                getattr(self, "_response_status", 500), started, time.time(),
                getattr(self, "_response_error_code", error_code)[:100])
        except Exception:
            pass

    def _do_GET(self):
        request_id = self._request_id
        started = time.time()
        error_code = ""
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        if parsed.path == "/login.css" and self.headers.get("Host") in self.server.allowed_hosts:
            self.respond(self.server.assets["login.css"], content_type="text/css; charset=utf-8")
            return
        if parsed.path in ["/install", "/install.js", "/install.css", "/i18n.js", "/manifest.webmanifest", "/sw.js", "/icon-192.png", "/icon-512.png", "/favicon.svg"]:
            if self.headers.get("Host") not in self.server.allowed_hosts:
                self.server.security_failure("invalid_host")
                self.respond({"error": "Invalid Host"}, 403)
                return
            name = "install.html" if parsed.path == "/install" else parsed.path[1:]
            self.respond(self.server.assets[name], content_type=mimetypes.guess_type(name)[0] or "application/octet-stream")
            return
        if parsed.path in ("/", "/desktop", "/desktop/") and "token" in params:
            valid = self.headers.get("Host") in self.server.allowed_hosts and self._token_matches(params["token"][0], self.server.token)
            if not valid:
                # 旧启动地址携带的 token 可能已轮换；已持有有效会话时仍直接回到控制台。
                if not self.authenticated():
                    return
            target = "/" if parsed.path == "/" else "/desktop/"
            headers = {"Location": target}
            if valid:
                headers["Set-Cookie"] = self.server.cookie_header(self.headers.get("Host"))
            # 登录跳转也要走统一响应路径：带请求标识，并进入 request_log。
            # 先记录再发送，避免浏览器已跳转而日志行尚未落库的竞态。
            self._response_status, self._response_error_code = 303, ""
            self._record_get(request_id, started)
            self.redirect(target, headers=headers)
            return
        if not self.authenticated():
            return
        try:
            runtime = self.server.runtime
            store = runtime.store
            if parsed.path == "/api/health":
                self.respond({"version": __version__, "build": BUILD_ID, "pid": os.getpid(),
                              **descriptor()})
            elif parsed.path == "/api/operations":
                self.respond({"operations": runtime.operations.recent_backups()})
            elif parsed.path == "/api/operation":
                try:
                    operation = runtime.operations.get(params.get("id", [""])[0])
                except OperationNotFound:
                    self.respond({"error": "Operation not found", "error_code": "operation_not_found"}, 404)
                else:
                    self.respond(operation)
            elif parsed.path == "/api/contract":
                if params.get("format", [""])[0] == "openapi":
                    self.respond(openapi_document(self.server.origin, self.server.local_origin,
                                                  self.server.cookie))
                    return
                self.respond({
                    "descriptor": descriptor(),
                    "csrf": self.server.csrf,
                    "state_schema": json.loads((Path(__file__).parent / "schemas/api-state-v2.schema.json").read_text())
                })
            elif parsed.path in ("/api/observatory/summary", "/api/observatory/lineage",
                                 "/api/observatory/repo-map", "/api/observatory/learning"):
                from .observatory import read
                # The lineage and decision ledgers share one authenticated project snapshot.
                params = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=4)
                self.respond(read(runtime, parsed.path.rsplit("/", 1)[1], params))
            elif parsed.path == "/api/usage":
                from .usage_report import report
                self.respond(report(store, params))
            elif parsed.path == "/api/events/stream":
                self.event_stream(params)
            elif parsed.path == "/api/models/discover":
                self._request_log_skipped = True
                self.respond(model_center.discover(store, runtime.config(), force=params.get("force") == ["1"]))
            elif parsed.path == "/api/events":
                if params.get("cursor") == ["1"]:
                    self._request_log_skipped = True
                    self.respond(store.event_cursor(params.get("project", [""])[0]))
                    return
                try:
                    before = int(params.get("before", [str(2**63 - 1)])[0])
                    limit = int(params.get("limit", ["100"])[0])
                except (ValueError, TypeError):
                    raise RequestError("Invalid event pagination") from None
                project = params.get("project", [""])[0]
                if not 0 < before <= 2**63 - 1 or not 1 <= limit <= 200:
                    raise RequestError("Invalid event pagination")
                rows = store.query("SELECT * FROM events WHERE seq<?" +
                                   (" AND (project=? OR project IS NULL OR project='' OR "
                                    "(project='global' AND kind IN ('config','models')))" if project else "") +
                                   " ORDER BY seq DESC LIMIT ?", (before, project, limit + 1) if project else (before, limit + 1))
                from .config_history import public_events
                self.respond({"events": public_events(rows[:limit]), "has_more": len(rows) > limit,
                              "next_before": rows[limit - 1]["seq"] if len(rows) > limit else None})
            elif parsed.path == "/api/mobile":
                self.respond({"install_url": self.server.origin + "/install", "remote": self.server.origin.startswith("https://")})
            elif parsed.path == "/api/attention":
                data = records(store, group="attention", include_system=False, limit=200)
                data["projects"] = store.query("SELECT id,name,path FROM projects ORDER BY created")
                for project in data["projects"]:
                    project["name"] = project_display_name(project["name"], project["path"])
                data["instance"] = store.setting("instance-id")
                from .dashboard import TASKS
                data["notifications"] = store.query("SELECT t.id,t.project,t.title,t.state,t.display_state,t.updated,r.id AS run,r.result FROM " + TASKS + " t LEFT JOIN runs r ON r.id=(SELECT id FROM runs WHERE task=t.id ORDER BY started DESC,rowid DESC LIMIT 1) WHERE t.source NOT LIKE 'system_%' ORDER BY t.updated DESC LIMIT 200")
                self.respond(data)
            elif parsed.path == "/api/storage":
                from .storage_tools import overview, storage_summary, storage_usage
                refresh = params.get("refresh") == ["true"]
                if params.get("summary") == ["true"]:
                    self.respond(storage_summary(store))
                elif params.get("usage") == ["true"]:
                    if not self.server._storage_usage_gate.acquire(blocking=False):
                        self.respond({"error": "Storage scan in progress", "error_code": "storage_scan_in_progress"}, 503)
                    else:
                        try:
                            self.respond(storage_usage(store, refresh=refresh))
                        finally:
                            self.server._storage_usage_gate.release()
                else:
                    self.respond(overview(store, refresh=refresh))
            elif parsed.path == "/api/diagnostics":
                from .storage_tools import diagnostics
                self.respond(diagnostics(store))
            elif parsed.path == "/api/diagnostics/preview":
                from .storage_tools import diagnostic_preview
                if params.get("snapshot") == ["true"]:
                    preview = self.server.diagnostic_snapshot(self._authenticated_token)
                    self.respond(preview if preview is not None else {"error": "Session changed"},
                                 200 if preview is not None else 401)
                else:
                    self.respond(diagnostic_preview(store))
            elif parsed.path == "/api/shutdown-status":
                self.respond(runtime.shutdown_status())
            elif parsed.path == "/api/backup":
                identifier = params.get("id", [""])[0]
                if len(identifier) != 16 or any(c not in "0123456789abcdef" for c in identifier):
                    raise RequestError("Invalid backup ID")
                path = store.root / "backups" / (identifier + ".sqlite3")
                self.backup(path, params)
            elif parsed.path in ("/api/rehearse-restore", "/api/rehearsal"):
                identifier = params.get("id", [""])[0]
                reports_dir = store.root / "reports"
                if identifier:
                    if len(identifier) != 16 or any(c not in "0123456789abcdef" for c in identifier):
                        raise RequestError("Invalid backup ID")
                    report_file = reports_dir / f"rehearsal-{identifier}.json"
                    # 报告必须是状态目录 reports/ 内的常规文件：reports/ 不得为
                    # 符号链接，打开末级文件也不跟随链接，避免把状态目录外的
                    # 任意文件读进控制台。
                    try:
                        confined = (not report_file.is_symlink()
                                    and report_file.resolve().parent == store.root.resolve() / "reports")
                    except (OSError, RuntimeError):
                        confined = False
                    if not confined:
                        raise RequestError("Rehearsal report not found")
                    try:
                        handle = os.open(report_file, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                    except OSError:
                        raise RequestError("Rehearsal report not found") from None
                    with os.fdopen(handle, "r", encoding="utf-8") as stream:
                        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                            raise RequestError("Rehearsal report not found")
                        report = json.load(stream)
                    self.respond(report)
                else:
                    reports = sorted((p for p in reports_dir.glob("rehearsal-*.json")
                                      if p.is_file() and not p.is_symlink()),
                                     key=lambda p: p.stat().st_mtime, reverse=True) if reports_dir.exists() else []
                    latest = None
                    if reports:
                        try:
                            latest = json.loads(reports[0].read_text(encoding="utf-8"))
                        except Exception:
                            pass
                    self.respond({"reports": [p.name for p in reports[:20]], "latest": latest})
            elif parsed.path == "/api/tasks/batch":
                project = params.get("project", [""])[0]
                runtime.project(project)
                request = params.get("id", [""])[0]
                if not isinstance(request, str) or not 1 <= len(request) <= 100:
                    raise RequestError("Batch requires a request ID")
                self.respond({"receipt": store.setting("batch:" + project + ":" + request)})
            elif parsed.path == "/api/tasks/batches":
                project = params.get("project", [""])[0]
                runtime.project(project)
                prefix = "batch:" + project + ":"
                found = store.query("SELECT value FROM settings WHERE key LIKE ? AND json_valid(value) "
                                    "AND json_extract(value,'$.signature') IS NOT NULL "
                                    "ORDER BY json_extract(value,'$.created') DESC,key DESC LIMIT 50", (prefix + "%",))
                self.respond({"batches": [decode_object(row["value"]) for row in found], "limit": 50})
            elif parsed.path == "/api/config-history":
                from .config_history import page
                try:
                    before = int(params.get("before", [str(2**63 - 1)])[0])
                except (ValueError, TypeError):
                    raise RequestError("Invalid revision pagination") from None
                self.respond(page(runtime, params.get("project", [""])[0] or None, before))
            elif parsed.path == "/api/candidate":
                from .experiment_report import comparison
                from .evolution import planned_repeats
                from .observation import strategy_policy, strategy_view
                candidate = store.one("SELECT id,project,status,content,evidence,created,promoted FROM candidates WHERE id=? AND project=?",
                                      (params.get("id", [""])[0], params.get("project", [""])[0]))
                if not candidate:
                    raise RequestError("Candidate not found")
                evidence = decode_evidence(candidate.pop("evidence"))
                observation = evidence.get('observation_window')
                if not observation and candidate['status'] == 'stable':
                    observation = strategy_policy(candidate, runtime.config(candidate['project']))
                candidate.update(content=decode_object(candidate["content"]), evidence=evidence,
                                 observation=strategy_view(observation, time.time()),
                                 comparison=comparison(evidence.get("trials", []), planned_repeats(evidence)))
                self.respond(candidate)
            elif parsed.path == "/api/monitoring-feedback":
                from .evolution import feedback_overview
                self.respond(feedback_overview(store, params.get("project", [""])[0] or None))
            elif parsed.path == "/api/task-groups":
                from .task_groups import lineage
                try:
                    before = int(params.get("before", [str(2**63 - 1)])[0])
                except (TypeError, ValueError):
                    raise RequestError("Invalid event pagination") from None
                self.respond(lineage(store, params.get("id", [""])[0], params.get("project", [""])[0], before))
            elif parsed.path == "/api/task-interventions":
                from .task_lifecycle import intervention_history
                try:
                    before = int(params.get("before", [str(2**63 - 1)])[0])
                except (TypeError, ValueError):
                    raise RequestError("Invalid event pagination") from None
                self.respond(intervention_history(store, params.get("id", [""])[0],
                                                   params.get("project", [""])[0], before))
            elif parsed.path == "/api/task-revisions":
                from .task_revisions import revision_page
                try:
                    before = int(params.get("before", [str(2**63 - 1)])[0])
                except (TypeError, ValueError):
                    raise RequestError("Invalid revision pagination") from None
                self.respond(revision_page(store, params.get("id", [""])[0], params.get("project", [""])[0], before))
            elif parsed.path == "/api/task-revision":
                from .task_revisions import revision_detail
                self.respond(revision_detail(store, params.get("id", [""])[0], params.get("project", [""])[0]))
            elif parsed.path == "/api/task-cancel-preview":
                from .task_lifecycle import cancellation_preview
                task_id = params.get("id", [""])[0]
                if not store.one("SELECT 1 FROM tasks WHERE id=? AND project=?",
                                 (task_id, params.get("project", [""])[0])):
                    raise RequestError("Task not found")
                with store.connect() as db:
                    db.execute("BEGIN")
                    preview = cancellation_preview(db, task_id)
                self.respond(preview)
            elif parsed.path == "/api/task-blockers":
                from .blocking import explain
                self.respond(explain(runtime, params.get('project', [''])[0], params.get('id', [''])[0]))
            elif parsed.path == "/api/task":
                with store.snapshot() as db:
                    task = store.one("SELECT * FROM tasks WHERE id=? AND project=?", (params.get("id", [""])[0], params.get("project", [""])[0]))
                    if not task:
                        raise RequestError("Task not found")
                    task.update(task_revision=task_version(task), expected_run_id=latest_run_id(db, task["id"]))
                    from .task_revisions import revision_page
                    revisions = revision_page(store, task["id"], task["project"])
                    task.update(revisions=revisions["revisions"], revisions_has_more=revisions["has_more"],
                                revisions_next_before=revisions["next_before"])
                    task["revision_pending"] = bool(store.one(
                        "SELECT 1 FROM runs r JOIN settings s ON s.key='revision-pending:' || r.id "
                        "WHERE r.task=? AND r.ended IS NULL", (task["id"],)))
                    task["decision"] = store.one("SELECT data,created FROM task_decisions WHERE task=?", (task["id"],))
                    task["dependencies"] = store.query("SELECT dependency FROM task_dependencies WHERE task=? ORDER BY dependency", (task["id"],))
                    task["dependency"] = task["dependencies"][0] if task["dependencies"] else None
                    from .task_groups import lineage
                    task["group_lineage"] = lineage(store, task["id"], task["project"])
                    from .recovery import task_recovery
                    task["recovery"] = task_recovery(store, task)
                    task["settlement"] = settlement_summary(store, task["id"])
                    task["project_paused"] = bool(runtime.project(task["project"])["paused"])
                    from .maintenance_evidence import task_observations
                    task["inspection_observations"] = task_observations(store, task["id"])
                self.respond(task)
            elif parsed.path == "/api/maintenance-review":
                from .maintenance_evidence import maintenance_summary, retrospective_preview
                project = runtime.project(params.get("project", [""])[0])
                if params.get("preview", [""])[0] == "1":
                    self.respond(retrospective_preview(store, project, params.get("start", [None])[0]))
                else:
                    self.respond(maintenance_summary(store, project, runtime.config(project["id"])["github"]["repository"]))
            elif parsed.path == "/api/workflow-metrics":
                from .telemetry import workflow_metrics
                self.respond(workflow_metrics(store, params.get("project", [None])[0]))
            elif parsed.path == "/api/sys-metrics":
                import shutil
                metrics = {"ts": time.time()}
                # Worker 并发状态
                concurrency = 4
                try:
                    concurrency = runtime.config().get("limits", {}).get("concurrency", 4)
                except Exception:
                    pass
                active_runs = store.one("SELECT count(*) AS n FROM runs WHERE ended IS NULL")["n"]
                metrics["workers"] = {"active": active_runs, "capacity": concurrency}
                # 内存
                try:
                    from .resource_pressure import available_memory
                    mem_bytes, mem_basis = available_memory()
                    metrics["memory"] = {"available_bytes": mem_bytes, "basis": mem_basis}
                except Exception:
                    metrics["memory"] = {"available_bytes": None, "basis": "unavailable"}
                # 磁盘（state 目录）
                try:
                    disk = shutil.disk_usage(store.root)
                    metrics["disk"] = {"free_bytes": disk.free, "total_bytes": disk.total}
                except Exception:
                    metrics["disk"] = {"free_bytes": None, "total_bytes": None}
                # 资源准入（任一项目未准入即提示）
                pressure = getattr(runtime, "resource_pressure", None)
                reports = list(pressure.projects.values()) if pressure else []
                blocked = [r for r in reports if not r.get("admitted", True)]
                metrics["resource_pressure"] = {"admitted": not blocked,
                                                "reasons": blocked[0].get("reasons", []) if blocked else []}
                # 维护轮状态：上次成功 / 下次到期 / 连续失败 / 退避截止，不必再翻
                # events 或直接查 settings 才能判断保留清理是否健康。
                try:
                    maintenance_running = bool(runtime.shutdown_status().get("maintenance_running"))
                except Exception:
                    maintenance_running = False
                try:
                    metrics["maintenance"] = maintenance_status(store, maintenance_running)
                except Exception:
                    metrics["maintenance"] = {"running": maintenance_running, "last_success": None,
                                              "next_due": None, "failures": None,
                                              "retry_at": None, "degraded": None}
                self.respond(metrics)
            elif parsed.path == "/api/state":
                legacy = "sections" not in params
                requested = {part.strip() for value in params.get("sections", []) for part in value.split(",") if part.strip()}
                unknown = requested - {"core", "candidates", "analytics"}
                if unknown:
                    raise RequestError("Unknown state section; expected core, candidates or analytics")
                # 更新视图在 SQLite 快照外组装：旧的 is_busy() 要等全局 dispatch_lock，
                # 在读事务内等待会占住连接许可，慢写端点会拖垮每一个控制台轮询。
                update = runtime.updates.console_snapshot()
                with store.snapshot():
                    try:
                        global_config = runtime.config()
                    except (ValueError, TypeError, KeyError, AttributeError, json.JSONDecodeError) as exc:
                        self.respond({"error": "Global configuration is invalid",
                                      "error_code": "invalid_global_configuration",
                                      "raw": (store.one("SELECT value FROM settings WHERE key='config'") or {}).get("value", "")[:10000]}, 400)
                        return
                    archived = {row["key"].split(":", 1)[1] for row in store.query(
                        "SELECT key FROM settings WHERE key LIKE 'project-archived:%'")}
                    projects = [row for row in store.query("SELECT * FROM projects ORDER BY created")
                                if row["id"] not in archived]
                    raw_project_configs = {}
                    for project in projects:
                        project["name"] = project_display_name(project["name"], project["path"])
                        raw_config = project["config"]
                        raw_project_configs[project["id"]] = raw_config
                        overrides = None
                        try:
                            overrides = json.loads(raw_config or "{}")
                            if not isinstance(overrides, dict):
                                raise ValueError("Project configuration must be a JSON object")
                            project["overrides"] = overrides
                            project["config"] = runtime.config(project["id"])
                        except (ValueError, TypeError, KeyError, AttributeError, json.JSONDecodeError) as exc:
                            project["configuration_error"] = configuration_error(exc, raw_config)
                            project["configured_paused"] = bool(project["paused"])
                            project["paused"] = True
                            project["overrides"] = overrides
                            project["raw_overrides"] = raw_config
                            project["config"] = global_config
                    selected = params.get("project", [None])[0] or (projects[0]["id"] if projects else None)
                    if selected not in {p["id"] for p in projects}:
                        selected = projects[0]["id"] if projects else None
                    rows = records(store, selected, params.get("limit", [50])[0], params.get("offset", [0])[0],
                                   params.get("filter", ["all"])[0], params.get("system", ["true"])[0] == "true")
                    capacity = store.one("SELECT count(*) AS n FROM runs WHERE ended IS NULL")["n"] >= global_config["limits"]["concurrency"]
                    opening = None
                    pressure = getattr(runtime, 'resource_pressure', None)
                    pressure = pressure.projects.get(selected) if pressure else None
                    selected_config = next((p['config'] for p in projects if p['id'] == selected), global_config)
                    pressure_active = (pressure and time.time() - pressure['checked_at'] < 60 and not pressure['admitted'] and
                                       pressure['min_free_disk_bytes'] == selected_config['limits']['min_free_disk_mb'] * 1048576 and
                                       pressure['min_available_memory_bytes'] == selected_config['limits']['min_available_memory_mb'] * 1048576)
                    for task in rows["tasks"]:
                        if task.get('wait_reason') == 'ready' and pressure_active:
                            task['wait_reason'] = 'resource_pressure'
                        if task.get("wait_reason") == "ready" and capacity:
                            task["wait_reason"] = "capacity"
                        if task.get("wait_reason") in ["ready", "running"] and selected:
                            # 同一请求内项目相同，工作时段开头只需计算一次；
                            # 配置异常时跳过标注，控制台仍需返回以展示修复入口。
                            try:
                                if opening is None:
                                    opening = runtime.next_effective_schedule(selected, time.time())
                            except (AttributeError, ValueError, TypeError, KeyError):
                                break
                            if opening > time.time() + 1:
                                task.update(wait_reason="working_hours", available=opening)
                    schedules = store.query("SELECT * FROM schedules")
                    task_schedules = {}
                    for row in store.query("SELECT key,value FROM settings WHERE key LIKE 'task-schedule:%'"):
                        data = decode_object(row["value"])
                        if isinstance(data, dict) and data.get("at") is not None:
                            task_schedules[row["key"].split(":", 1)[1]] = data
                    for task in rows["tasks"]:
                        schedule = task_schedules.get(task["id"])
                        if (schedule and task.get("state") == "queued"
                                and (task.get("available") or 0) > 0
                                and abs((task.get("available") or 0) - schedule.get("at", 0)) < 1e-4
                                and schedule.get("at") > time.time()):
                            task["schedule"] = schedule
                    project_by_id = {project["id"]: project for project in projects}
                    for schedule in schedules:
                        project = project_by_id.get(schedule["project"])
                        if project and project.get("configuration_error"):
                            schedule["next_effective"] = None
                            continue
                        try:
                            schedule["next_effective"] = runtime.next_effective_schedule(schedule["project"], schedule["due"])
                        except (ValueError, TypeError, KeyError, AttributeError) as exc:
                            if project:
                                project["configuration_error"] = configuration_error(exc, raw_project_configs.get(project["id"]))
                                project["configured_paused"] = bool(project["paused"])
                                project["paused"] = True
                                project["raw_overrides"] = raw_project_configs.get(project["id"])
                                project["config"] = global_config
                            schedule["next_effective"] = None
                    data = {"version": __version__, "build": BUILD_ID, "selected_project": selected,
                            "csrf": self.server.csrf, "instance": store.setting("instance-id"),
                            "projects": projects, **rows, "config": global_config,
                            "config_revision": store.config_revision(selected if selected else None),
                            "global_config_revision": store.config_revision(),
                            "update": update, "schedules": schedules,
                            "resource_admission": pressure}
                    if params.get("desktop") == ["1"]:
                        data["event_cursor"] = store.event_cursor(selected)
                    include_candidates = legacy or "candidates" in requested
                    include_analytics = legacy or "analytics" in requested
                    if include_candidates:
                        candidates = store.query("SELECT * FROM candidates " + ("WHERE project=? " if selected else "") + "ORDER BY created DESC LIMIT 100", (selected,) if selected else ())
                        for candidate in candidates:
                            evidence = decode_evidence(candidate.pop("evidence"))
                            candidate["content"] = decode_object(candidate["content"])
                            candidate["evidence_error"] = evidence.get("evidence_error") or candidate["content"].get("evidence_error")
                            candidate["content"].setdefault("guidance", "")
                            candidate["reason"] = evidence.get("reason", "")
                            trials = evidence.get("trials", [])
                            # trial_count 是配对运行次数（用例 × 重复）；独立样本按用例去重，
                            # 与文档“重复运行不作为独立样本”的晋升语义一致。
                            candidate["trial_count"] = len(trials)
                            # 没有 case 标识的旧证据无法证明独立性，只统计明确去重后的用例。
                            candidate["independent_cases"] = len({trial.get("case") for trial in trials
                                                                  if trial.get("case")})
                            candidate["monitor"] = evidence.get("monitor", {})
                            from .experiment_report import comparison
                            from .evolution import planned_repeats
                            candidate["comparison"] = comparison(trials, planned_repeats(evidence))
                        data["candidates"] = candidates
                    if include_analytics:
                        from .task_feedback import dashboard_usage
                        from .evolution import case_counts
                        data.update({
                            "cases": case_counts(store),
                            "quality": quality_summary(store, selected),
                            **dashboard_usage(store)})
                    if not legacy:
                        data["sections"] = ["core", *sorted(requested - {"core"})]
                    self.respond(data)
            elif parsed.path in ("/api/desktop/queue", "/api/observatory/inbox"):
                from .desktop_workflows import task_queue
                from .observatory import _priorities
                params = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
                allowed = {"project", "offset"}
                if parsed.path == "/api/desktop/queue":
                    allowed.update(("cursor", "head"))
                if set(params) - allowed or not params.get("project") or any(len(v) != 1 for v in params.values()):
                    raise RequestError("Invalid pagination")
                project = params["project"][0]
                raw_offset = params.get("offset", ["0"])[0]
                if not re.fullmatch("[0-9]{1,9}", raw_offset):
                    raise RequestError("Invalid offset")
                if parsed.path == "/api/desktop/queue":
                    if "head" in params and params["head"] != ["1"]:
                        raise RequestError("Invalid queue head")
                    self.respond(task_queue(runtime, project, int(raw_offset), params.get("cursor", [None])[0],
                                            head_only="head" in params))
                else:
                    with store.snapshot():
                        runtime.project(project)
                        items, _ = _priorities(store, project, int(raw_offset))
                    self.respond({"project": project, "priorities": items})
            elif parsed.path == "/api/run-tools":
                identifier = params.get("id", [""])[0]
                before = params.get("before", [""])[0]
                if not re.fullmatch("[0-9]{1,18}", before) or not store.one(
                        "SELECT 1 FROM runs WHERE id=? AND project=?", (identifier, params.get("project", [""])[0])):
                    raise RequestError("Invalid tool pagination")
                self.respond(store.tool_history(identifier, int(before)))
            elif parsed.path == "/api/readiness":
                from .readiness import inspect
                project = runtime.project(params.get("project", [""])[0])
                report = inspect(runtime, project)
                if params.get("desktop") == ["1"]:
                    from .gitops import git
                    try:
                        report["repository"] = bool(git(project["path"], "rev-parse", "--verify", "HEAD", local_only=True))
                    except (OSError, ValueError, RuntimeError):
                        report["repository"] = False
                self.respond(report)
            elif parsed.path == "/api/auth/status":
                self.respond(runtime.auth_sessions.snapshot())
            elif parsed.path == "/api/auth/providers":
                self.respond(runtime.auth_sessions.providers(params.get("backend", ["opencode"])[0]))
            elif parsed.path == "/api/auth/session":
                self.respond(runtime.auth_sessions.status(params.get("id", [""])[0]))
            elif parsed.path == "/api/release-status":
                self.respond(runtime.release_status(params.get("project", [""])[0], params.get("run", [""])[0]))
            elif parsed.path == "/api/release-candidates":
                try:
                    self.respond(runtime.release_candidates(
                        params.get("project", [""])[0], params.get("run", [""])[0],
                        params.get("kind", [""])[0], params.get("target", ["operation"])[0]))
                except ReconciliationRejected as exc:
                    raise RequestError(str(exc)) from None
            elif parsed.path == "/api/release-workflows":
                refresh = params.get("refresh", [""])[0] == "true"
                self.respond(runtime.workflow_choices(params.get("project", [""])[0], refresh=refresh))
            elif parsed.path == "/api/task-runs":
                task = store.one("SELECT project FROM tasks WHERE id=?", (params.get("task", [""])[0],))
                if not task or task["project"] != params.get("project", [""])[0]:
                    raise RequestError("Task not found")
                try:
                    before = params.get("before", [None])[0]
                    limit = int(params.get("limit", ["50"])[0])
                except (TypeError, ValueError):
                    raise RequestError("Invalid run pagination") from None
                if not 1 <= limit <= 100:
                    raise RequestError("Invalid run pagination")
                query = ("SELECT id,project,task,state,started,ended FROM runs WHERE task=?" +
                         (" AND (started<? OR (started=? AND rowid<(SELECT rowid FROM runs WHERE id=?)))" if before else "") +
                         " ORDER BY started DESC,rowid DESC LIMIT ?")
                if before:
                    timestamp, separator, identifier = before.partition(":")
                    try:
                        timestamp = float(timestamp)
                    except ValueError:
                        raise RequestError("Invalid run pagination") from None
                    if not separator or not identifier:
                        raise RequestError("Invalid run pagination")
                    args = (params["task"][0], timestamp, timestamp, identifier, limit + 1)
                else:
                    args = (params["task"][0], limit + 1)
                rows = store.query(query, args)
                page = rows[:limit]
                has_more = len(rows) > limit
                self.respond({"runs": page, "has_more": has_more,
                              "next_before": "%s:%s" % (page[-1]["started"], page[-1]["id"]) if has_more else None})
            elif parsed.path == "/api/capabilities":
                project = runtime.project(params.get("project", [""])[0])
                data = detect(project["path"])
                from .readiness import verified_check_proof

                proof = verified_check_proof(store, project, runtime.config(project["id"]))
                if proof:
                    verified = {(c.get("cwd", "."), tuple(c["argv"])) for c in proof["checks"]}
                    for module in data["modules"]:
                        if module["checks"] and all((c.get("cwd", "."), tuple(c["argv"])) in verified for c in module["checks"]):
                            module["status"] = "executable"
                            module["verified_at"] = proof["at"]
                self.respond(data)
            elif parsed.path == "/api/model-center":
                project = params.get("project", [None])[0] or None
                snapshot = runtime.model_center.snapshot(project)
                config = runtime.config(project)
                # 角色级能力必须与目录/诊断共用同一覆盖解析，不能绕过人工核对值。
                snapshot["capabilities"] = {
                    role: runtime.model_center.capabilities(
                        route.get("provider", "openai"), route["model"], project)
                    for role, route in config["models"].items()
                }
                self.respond(snapshot)
            elif parsed.path == "/api/run":
                with store.snapshot():
                    candidate = candidate_artifacts.snapshot(runtime, params.get("id", [""])[0])
                    run = dict(candidate.run)
                    from .desktop_workflows import run_task_context
                    run.update(run_task_context(store, run, candidate.task))
                    from .observation import delivery_window
                    from .review import risk_review_evidence_requests
                    from .graph_engine import summary as graph_summary
                    project_exists = store.one('SELECT 1 FROM projects WHERE id=?', (run['project'],))
                    config = runtime.config(run['project'] if project_exists else None)
                    run.update(graph_summary(store, run["id"]))
                    run["delivery_record"] = candidate.delivery_record
                    run["candidate_review"] = candidate.review()
                    run["result"] = candidate.project_result()
                    run["delivery_observation"] = delivery_window(run["result"], config, time.time(),
                        store.setting("feedback-polled:" + run["id"]) if run["result"].get("merged_sha") else None)
                    run["risk_review_evidence_requests"] = risk_review_evidence_requests(run["result"].get("risk_review"))
                    run["config"] = decode_object(run["config"])
                    if params.get("tools") == ["1"]:
                        run.update(store.tool_history(run["id"]), observed_at=time.time())
                    run["stages"] = store.query("SELECT stage,created,data FROM stages WHERE run=? ORDER BY created", (run["id"],))
                    phase_fields = "phase,started,ended,duration" if params.get("tools") == ["1"] else "phase,started,ended"
                    run["phases"] = store.query("SELECT " + phase_fields + " FROM phase_times WHERE run=? ORDER BY id", (run["id"],))
                    from .task_feedback import summary as task_evidence_summary
                    run["evidence_summary"] = task_evidence_summary(store, run["id"], result=run["result"])
                    if params.get("desktop") == ["1"]:
                        from .desktop_workflows import run_evidence, stage_summary
                        run.update(run_evidence(store, run, config))
                        for stage in run["stages"]:
                            stage_summary(stage)
                    else:
                        for stage in run["stages"]:
                            stage["decision"] = decode_object(stage.pop("data")).get("decision")
                self.respond(run)
            elif parsed.path in ("/api/patch", "/api/diff-files"):
                from .storage_tools import patch_chunk
                from .gitops import diff_path
                chunks = parsed.path == "/api/patch" and "offset" in params
                revisions = params.get("revision", [None])
                if len(revisions) != 1:
                    raise candidate_artifacts.CandidateError("candidate_revision_conflict")
                candidate, payload = candidate_artifacts.read_patch(
                    runtime, params.get("id", [""])[0], revisions[0], download=chunks)
                if chunks:
                    self.respond(patch_chunk(payload, params["offset"][0], candidate.revision))
                    return
                if parsed.path == "/api/patch":
                    self.respond(payload, content_type="text/plain; charset=utf-8")
                    return
                files, current, hunk = [], None, False
                for number, line in enumerate(payload.decode("utf-8", errors="replace").splitlines(), 1):
                    if line.startswith("diff --git "):
                        current = {"path": None, "line": number, "additions": 0, "deletions": 0}
                        files.append(current)
                        hunk = False
                    if current and line.startswith("@@"):
                        hunk = True
                    if current and not hunk and line.startswith(("+++ ", "--- ")):
                        path_value = line[4:]
                        if path_value != "/dev/null":
                            current["path"] = diff_path(path_value)
                    elif current and hunk and line.startswith("+"):
                        current["additions"] += 1
                    elif current and hunk and line.startswith("-"):
                        current["deletions"] += 1
                self.respond([{**item, "path": item["path"] or "unknown"} for item in files])
            elif parsed.path == "/desktop" or parsed.path.startswith("/desktop/"):
                self.desktop_asset(parsed.path)
            elif parsed.path in ["/", "/index.html", "/app.js", "/experience.js", "/native-update.js", "/batch.js", "/model-center.js", "/auth.js", "/desktop.js", "/usage.js", "/i18n.js", "/lang-bootstrap.js", "/style.css", "/model-center.css", "/workspace.css",
                                 "/observatory.css", "/visualizations.js", "/observatory.js", "/favicon.svg"]:
                name = "index.html" if parsed.path == "/" else parsed.path[1:]
                path = Path(__file__).parent / "web" / name
                payload = self.server.assets[name]
                if name == "index.html":
                    payload = payload.replace(b'<html lang=', ('<html data-build="' + BUILD_ID + '" lang=').encode(), 1)
                self.respond(payload, content_type=(mimetypes.guess_type(str(path))[0] or "application/octet-stream") + "; charset=utf-8")
            else:
                self.respond({"error": "Not found"}, 404)
        except Exception as exc:
            error_code = getattr(exc, "code", "") or "internal_error"
            if not isinstance(error_code, str):
                error_code = "internal_error"
            self.api_error(exc)
        finally:
            if urlparse(self.path).path.startswith("/api/") and not getattr(self, "_request_log_skipped", False):
                self._record_get(request_id, started, error_code)

    def do_POST(self):
        self._request_id = secrets.token_hex(8)
        self._request_log_skipped = False
        with self.server.runtime.store.query_scope(request=self._request_id):
            return self._do_POST()

    def _do_POST(self):
        started = time.time()
        response_lock = None
        if not self.authenticated():
            return
        if self.headers.get("Origin") not in {self.server.origin, self.server.local_origin} or not self._token_matches(self.headers.get(CSRF_HEADER, ""), self.server.csrf):
            self.server.security_failure("origin_or_csrf")
            self.respond({"error": "Invalid origin or CSRF token"}, 403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 100000:
                raise RequestError("Invalid request size")
            if self.headers.get_content_type() != "application/json":
                raise RequestError("Expected application/json")
            parsed = urlparse(self.path)
            observatory_write = parsed.path in ("/api/observatory/learning/decide", "/api/observatory/knowledge/revoke",
                                                "/api/observatory/guardrails/compile", "/api/observatory/guardrails/replay",
                                                "/api/observatory/guardrails/promote", "/api/observatory/guardrails/retire")
            if observatory_write:
                from .observatory import unique_fields, write
                if parsed.query:
                    raise ValueError("Unexpected query parameters")
                body = json.loads(self.rfile.read(length), object_pairs_hook=unique_fields)
            else:
                body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise RequestError("Expected an object")
            runtime = self.server.runtime
            path = urlparse(self.path).path
            # JSON body values arrive unchecked; a dict/list bound into a SQLite
            # parameter raises ProgrammingError, which correctly stays a 500 bug
            # signal. Reject non-scalar values for the identifier fields each
            # endpoint actually uses before dispatch reaches any SQL binding.
            for field, expected in _POST_FIELD_TYPES.get(path, {}).items():
                value = body.get(field)
                if value is not None and not isinstance(value, expected):
                    name = {str: "a string", bool: "a boolean", int: "an integer",
                            dict: "an object", list: "a list"}.get(expected, "a scalar")
                    raise RequestError(field + " must be " + name)
            if path in ("/api/task/revise", "/api/retry"):
                write_options = {k: body[k] for k in ("expected_run_id", "task_revision", "request_id") if k in body}
                for key, value in write_options.items():
                    if value is None or len(value) > 100 or (key != "expected_run_id" and not value.strip()):
                        raise RequestError(key + " must contain 1..100 characters")
            response_code, response_headers, response_lock = 200, None, None
            if observatory_write:
                action = path.split("/", 3)[-1]
                if action in GUARDRAIL_REQUESTS:
                    with runtime.dispatch_lock:
                        runtime.updates.require_ready()
                        result = write(runtime, action, body)
                else:
                    with runtime.operations.guard("observatory"):
                        result = write(runtime, action, body)
                self.respond(result)
                return
            if path == "/api/maintenance-review":
                from .maintenance_evidence import configure_retrospective, confirm_retrospective
                with runtime.operations.guard("maintenance-review"):
                    project = runtime.require_active_project(body.get("project", ""))
                    if "schedule" in body:
                        if set(body) - {"project", "schedule", "start"}:
                            raise RequestError("Weekly settings must be saved separately from review confirmation")
                        result = configure_retrospective(runtime.store, project, body["schedule"], body.get("start"))
                        runtime.wake.set()
                    else:
                        result = confirm_retrospective(runtime.store, project, body.get("start"),
                                                       body.get("token"), body.get("rules"))
                self.respond(result)
                return
            if path == "/api/operations":
                options = {"reuse_active": True} if body.get("reuse_active") is True else {}
                self.respond(runtime.operations.start(body.get("kind"), body.get("parameters", {}), **options))
                return
            if path == "/api/operations/cancel":
                self.respond(runtime.operations.cancel(body.get("id")))
                return
            if path == "/api/diagnostics/export":
                if body.get("consent") is not True or set(body) not in ({"consent"}, {"consent", "snapshot"}):
                    raise RequestError("Diagnostic export requires explicit consent")
                if "snapshot" in body:
                    key = body["snapshot"]
                    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
                        raise RequestError("Invalid diagnostic preview")
                    preview = self.server.diagnostic_snapshot(self._authenticated_token, key)
                    if preview is None:
                        self.respond({"error": "Diagnostic preview unavailable",
                                      "error_code": "diagnostic_preview_expired"}, 409)
                        return
                    encoded = preview["body"]
                else:
                    # The original export contract still supports consent-only clients.
                    from .storage_tools import diagnostic_preview
                    encoded = json.dumps(diagnostic_preview(runtime.store), ensure_ascii=False,
                                         sort_keys=True, allow_nan=False)
                self.respond({"format": 1, "filename": "adaptive-rsi-diagnostics.json",
                              "body": encoded, "bytes": len(encoded.encode("utf-8"))})
                return
            if path == "/api/desktop-update":
                from .lifecycle import readiness
                self.respond(readiness(runtime, body.get("action", "status"), body.get("version"), body.get("lease")))
                return
            if path.startswith("/api/auth/"):
                # AuthSessions 自带会话锁与凭据锁，且 GET 路径本就在 dispatch_lock 外
                # 调用同一批方法；这里只把更新就绪门禁留在锁内，避免认证端点在
                # 等待 worker 启动（最长 25s）或凭据写入时阻塞任务领取与全部写端点。
                auth = runtime.auth_sessions
                if path == "/api/auth/start":
                    # 更新准入与会话登记必须在同一段 dispatch_lock 临界区内原子完成：
                    # require_ready 放行后、登记前若出现窗口，桌面更新可以在
                    # busy==0 期间 commit，随后请求又创建出 starting 会话。
                    # worker 启动/握手与后续状态轮询仍在锁外进行。
                    with runtime.dispatch_lock:
                        runtime.updates.require_ready()
                        session = auth.reserve(body.get("backend"), body.get("provider"),
                                               body.get("method", 0), body.get("inputs"))
                    result = auth.launch(session["id"], body.get("method", 0), body.get("inputs"))
                else:
                    with runtime.dispatch_lock:
                        if path != "/api/auth/cancel":
                            runtime.updates.require_ready()
                    if path == "/api/auth/complete":
                        result = auth.complete(body.get("id"), body.get("code", ""), body.get("attempt_generation"))
                    elif path == "/api/auth/cancel":
                        result = auth.cancel(body.get("id"))
                    elif path == "/api/auth/logout":
                        result = auth.logout(body.get("backend"), body.get("provider"))
                    elif path == "/api/auth/key":
                        result = auth.set_api_key(body.get("backend"), body.get("provider"), body.get("key"))
                    else:
                        self.respond({"error": "Not found"}, 404)
                        return
                self.respond(result)
                return
            if path == "/api/models/preset/preview":
                self._request_log_skipped = True
                project = body.get("project") or None
                if project is not None and not isinstance(project, str):
                    raise RequestError("Invalid project")
                with runtime.store.snapshot():
                    result = model_center.preview(runtime.store, runtime.config(project), body)
                self.respond(result)
                return
            if path == "/api/projects/preview":
                if not isinstance(body.get("path"), str) or not body["path"].strip():
                    raise RequestError("Invalid project path")
                self.respond(runtime.preview_project(body["path"]))
                return
            if path.startswith("/api/model-center/"):
                center = runtime.model_center
                project = body.get("project") or None
                response_code = 200
                if path == "/api/model-center/fetch":
                    result = center.fetch(body.get("provider"), project)
                elif path == "/api/model-center/probe":
                    result = center.probe(body.get("provider"), body.get("model"), body.get("effort", "default"), project)
                elif path == "/api/model-center/diagnose":
                    result = center.diagnose(body.get("provider"), body.get("model"), project)
                else:
                    with runtime.dispatch_lock:
                        runtime.updates.require_ready()
                        if path == "/api/model-center/provider":
                            result = center.save_provider(body.get("provider"), body.get("authentication", {}), project)
                        elif path == "/api/model-center/remove":
                            result = center.remove_provider(body.get("provider"), project)
                        elif path == "/api/model-center/model":
                            result = center.edit_model(body.get("provider"), body.get("model"), project)
                        elif path == "/api/model-center/routes":
                            expected = body.get("revision")
                            try:
                                expected = int(expected) if expected is not None else None
                            except (TypeError, ValueError):
                                raise RequestError("Invalid revision") from None
                            if expected is not None and expected != runtime.store.config_revision(body.get("project")):
                                # 与 runtime._configure 抛同一类型，才能经 api_error 补上 config_revision_conflict；
                                # 该文案同时受 SAFE_VALIDATION_MESSAGES 约束。
                                raise ValueError("Configuration changed in another window; reload before saving")
                            result = center.save_routes(body.get("models"), project,
                                                        **({"inherit": body["inherit"]} if "inherit" in body else {}))
                        elif path == "/api/model-center/resume":
                            result = center.resume_provider(body.get("provider"), project)
                        else:
                            result, response_code = {"error": "Not found"}, 404
                self.respond(result, response_code)
                return
            if urlparse(self.path).path == "/api/models":
                try:
                    self.respond(list_models(body.get("provider")))
                except CatalogError as exc:
                    self.api_error(exc)
                return
            if path == "/api/projects/import":
                runtime.updates.require_ready()
                self.respond({"id": runtime.import_project(body["url"], body.get("directory"))})
                return
            if path in ("/api/backup", "/api/rehearse-restore", "/api/rehearsal"):
                # 整库页拷贝与恢复演练在几十万任务的库上可持续数十秒。dispatch_lock 只用于
                # 更新准入检查：backup() 通过 SQLite 在线备份 API 自取一致性快照，不依赖
                # 应用层锁；若把拷贝留在锁内，调度循环的 claim 与 /api/pause 等请求会被
                # 一并冻结，直到拷贝结束。guard() 在同一临界区内登记这段锁外拷贝，使
                # lifecycle.readiness() 与 Updates.work_busy() 在拷贝期间仍能看到它。
                with runtime.operations.guard("backup" if path == "/api/backup" else "rehearsal"):
                    if path == "/api/backup":
                        from .storage_tools import backup
                        result = backup(runtime.store)
                    else:
                        from .storage_tools import rehearse_restore, rehearsal_report_path
                        identifier = body.get("id")
                        if identifier:
                            if not isinstance(identifier, str) or len(identifier) != 16 or any(
                                    char not in "0123456789abcdef" for char in identifier):
                                raise RequestError("Invalid backup ID")
                            source = runtime.store.root / "backups" / (identifier + ".sqlite3")
                        elif body.get("path") or body.get("file"):
                            raw_path = body.get("path") or body.get("file")
                            source = Path(str(raw_path))
                        else:
                            backups = sorted((p for p in (runtime.store.root / "backups").glob("*.sqlite3")
                                              if p.is_file() and not p.is_symlink()),
                                             key=lambda p: p.stat().st_mtime, reverse=True)
                            if not backups:
                                raise RequestError("No backup available for rehearsal")
                            source = backups[0]
                        try:
                            # API 请求只允许把演练报告写进状态目录；CLI 才保留任意路径。
                            report_file = rehearsal_report_path(source, store=runtime.store,
                                                                report_path=body.get("report"),
                                                                within=runtime.store.root)
                            result = rehearse_restore(source, report_path=report_file, store=runtime.store)
                        except ValueError as exc:
                            if "conflicts with database" in str(exc):
                                raise RequestError("report_conflicts_with_database") from exc
                            if "must stay inside the state directory" in str(exc):
                                raise RequestError("report_outside_state_directory") from exc
                            raise RequestError(str(exc)) from exc
                self.respond(result)
                return
            path = urlparse(self.path).path
            if path == "/api/deliver":
                # Verify external evidence before taking the dispatch and SQLite write locks.
                task = runtime.deliver(body["run"], reason=body.get("reason"), revision=body.get("revision"), console=True)
                self.respond({"id": task})
                return
            if path == "/api/session/rotate":
                # 先等会话锁再拿 dispatch_lock。轮换响应需持有会话锁直至新 cookie
                # 发出；若反向等待，会让第二个轮换请求在 dispatch_lock 内排队，
                # 连带阻塞所有写端点。
                response_lock = self.server._session_lock
                response_lock.acquire()
            with runtime.dispatch_lock:
                path = urlparse(self.path).path
                if path != "/api/cancel":
                    runtime.updates.require_ready()
                if path == "/api/project/archive":
                    result = runtime.archive_project(body["project"], body.get("confirmation"))
                elif path == "/api/project/restore":
                    result = runtime.restore_project(body["project"], body.get("confirmation"))
                elif path == "/api/projects":
                    # id 保持兼容旧客户端；新客户端读取 existing/name/paused 准确提示重复路径。
                    result = runtime.add_project(body["path"], body.get("name"), body.get("enabled", False), details=True)
                elif path == "/api/updates/check":
                    started = runtime.updates.check_async()
                    result = {"started": started, "update": runtime.updates.snapshot()}
                elif path == "/api/updates/apply":
                    if body.get("confirm") is not True:
                        raise RequestError("Confirm installation and idle restart")
                    runtime.updates.apply_async()
                    result = {"started": True}
                elif path == "/api/config":
                    configured = runtime.configure(body["values"], body.get("project"), body.get("inherit"),
                                                   body.get("revision"), source="console")
                    result = {**configured, "config": runtime.config(body.get("project"))}
                elif path == "/api/config/undo":
                    from .config_history import undo
                    result = undo(runtime, body.get("project") or None, body.get("revision"), body.get("expected"))
                elif path == "/api/config/repair":
                    result = runtime.repair_project_config(body["project"], body.get("confirmation"))
                elif path == "/api/config/repair-global":
                    result = runtime.repair_global_config(body.get("confirmation"))
                elif path == "/api/release-retry":
                    try:
                        result = runtime.retry_release(body.get("project"), body.get("run"), body.get("kind"))
                    except ReconciliationRejected as exc:
                        raise RequestError(str(exc)) from None
                elif path == "/api/release-resolve":
                    try:
                        result = runtime.resolve_release(body.get("project"), body.get("run"), body.get("kind"),
                                                         body.get("workflow_run_id"), body.get("target", "operation"))
                    except ReconciliationRejected as exc:
                        raise RequestError(str(exc)) from None
                elif path == "/api/release-abandon":
                    from .release import abandon
                    try:
                        result = abandon(runtime, body.get("project"), body.get("run"), body.get("kind"),
                                         body.get("reason"), body.get("target", "operation"), source="console")
                    except ReconciliationRejected as exc:
                        raise RequestError(str(exc)) from None
                elif path == "/api/release-authorize":
                    result = runtime.authorize_workflow(body.get("project"), body.get("kind"), body.get("workflow"))
                elif path == "/api/goal":
                    options = {"run_once": body["run_once"]} if "run_once" in body else {}
                    result = {"id": runtime.goal(body["project"], body["text"], body.get("overrides"),
                                                 body.get("request_id"), **options)}
                elif path == "/api/task/revise":
                    result = runtime.revise_task(body["task"], body["supplement"], body.get("reason"), **write_options)
                elif path == "/api/task/value-feedback":
                    from .task_feedback import save as save_value_feedback
                    result = save_value_feedback(runtime.store, body.get("project"), body.get("task"),
                                                 body.get("run"), body.get("rating"), body.get("note", ""))
                elif path == "/api/tasks/batch":
                    from .batching import execute
                    result = execute(runtime, body.get("project"), body.get("tasks"), body.get("action"),
                                     body.get("request_id"), preview=body.get("preview", True) is not False,
                                     expected=body.get("revision"))
                elif path == "/api/task/schedule-time":
                    # 预约是授权一个绝对时刻：DST 缺失小时、重复小时与过去时间
                    # 都在这里以固定文案拒绝，不静默移动授权时间。
                    if not isinstance(body.get("local_time"), str) or not isinstance(body.get("timezone"), str):
                        raise ValueError("Use a naive local time and fold 0 or 1")
                    result = runtime.schedule_task(body.get("task"), body["local_time"],
                                                   body["timezone"], body.get("fold"))
                elif path == "/api/task/schedule":
                    runtime.set_dependency(body["task"], body.get("dependencies", body.get("dependency")), body.get("urgency", 0), body.get("reason"))
                    result = {"saved": True}
                elif path == "/api/request":
                    result = {"id": runtime.request(body["project"], body["kind"])}
                elif path == "/api/pause":
                    runtime.pause(body["project"], body["paused"])
                    result = {"saved": True}
                elif path == "/api/task/settlement/resolve":
                    result = runtime.resolve_settlement(**body)
                elif path == "/api/retry":
                    review = {}
                    if "candidate_review" in body:
                        revisions = parse_qs(parsed.query, keep_blank_values=True).get("revision", [None])
                        if len(revisions) != 1 or not body["candidate_review"]:
                            raise candidate_artifacts.CandidateError("candidate_revision_conflict")
                        review = {"candidate_review": body["candidate_review"], "review_revision": revisions[0]}
                    if "run_once" in body:
                        review["run_once"] = body["run_once"]
                    runtime.retry(body["task"], body.get("reason"), force=body.get("force", False),
                                  **review, **write_options)
                    result = {"saved": True}
                elif path == "/api/cancel":
                    result = runtime.cancel_task(body["task"], body.get("cascade", False), body.get("revision"), body.get("reason"))
                elif path == "/api/rollback":
                    runtime.rollback_strategy(body["candidate"])
                    result = {"saved": True}
                elif path == "/api/evolution/promote":
                    result = runtime.promote_strategy(body["candidate"])
                elif path == "/api/revert-code":
                    result = {"id": runtime.revert_code(body["run"])}
                elif path == "/api/cases":
                    result = {"id": Evolution(runtime).import_case(body["project"], body["manifest"])}
                elif path == "/api/session/rotate":
                    # 轮换后旧链接立即失效；响应携带新 cookie，当前浏览器保持登录。
                    result = self.server.rotate_session()
                    response_headers = {"Set-Cookie": self.server.cookie_header(self.headers.get("Host"))}
                else:
                    result, response_code = {"error": "Not found"}, 404
            self.respond(result, response_code, headers=response_headers)
        except Exception as exc:
            self.api_error(exc)
        finally:
            if response_lock is not None:
                response_lock.release()
            if urlparse(self.path).path.startswith("/api/") and not getattr(self, "_request_log_skipped", False):
                try:
                    status = getattr(self, "_response_status", 500)
                    self.server.runtime.store.record_request(
                        self._request_id, "POST", urlparse(self.path).path[:300], status,
                         started, time.time(), getattr(self, "_response_error_code", "internal_error"))
                except Exception:
                    pass
