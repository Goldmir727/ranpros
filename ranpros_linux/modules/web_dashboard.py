"""Dashboard web del radar (HTTP + estáticos, sin dependencias externas).

- Login con usuario/contraseña (DASHBOARD_USER / DASHBOARD_PASSWORD).
- Cookie de sesión HttpOnly + SameSite=Strict.
- Endpoints:
  - GET  /healthz
  - POST /api/login
  - POST /api/logout
  - GET  /api/state
  - POST /api/signals/<id>/confirm
  - POST /api/signals/<id>/reject
- Las mutaciones exigen la cabecera `X-Requested-With: ranpros-dashboard`.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
import sqlite3


ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
SESSION_COOKIE = "ranpros_session"
LOGIN_WINDOW_SECONDS = 60.0
LOGIN_MAX_ATTEMPTS = 8
MAX_BODY_BYTES = 4096

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}


class DashboardServer:
    """Servidor HTTP en hilo aparte para el dashboard."""

    def __init__(
        self,
        *,
        state: Any,
        manager: Any,
        journal: Any = None,
        push_devices: Any = None,
        volatility_shadow: Any = None,
        path_audit: Any = None,
        loop: asyncio.AbstractEventLoop,
        host: str = "0.0.0.0",
        port: int = 8080,
        username: str = "admin",
        password: str = "",
        manual_execution_enabled: bool = False,
        allow_real: bool = False,
        environment: str = "demo",
        confirm_ttl_seconds: int = 120,
        force_secure_cookie: bool = False,
        logger: logging.Logger | None = None,
    ) -> None:
        self.state = state
        self.manager = manager
        self.journal = journal
        # Catálogo completo: permite consultar índices fuera del escaneo actual.
        self.feed_symbols = [s["symbol"] for s in json.loads(
            (ROOT / "config" / "radar_symbols.json").read_bytes())["symbols"]] if journal else []
        self.push_devices = push_devices
        self.volatility_shadow = volatility_shadow
        self.path_audit = path_audit
        self.loop = loop
        self.host = host
        self.port = int(port)
        self.username = username or "admin"
        self.password = password or ""
        self.manual_execution_enabled = bool(manual_execution_enabled)
        self.allow_real = bool(allow_real)
        self.environment = environment
        self.confirm_ttl_seconds = int(confirm_ttl_seconds)
        self.force_secure_cookie = bool(force_secure_cookie)
        self.logger = logger or logging.getLogger("web_dashboard")
        self._sessions: dict[str, dict[str, Any]] = {}
        self._sessions_lock = threading.Lock()
        self._login_attempts: dict[str, deque[float]] = defaultdict(deque)
        self._login_lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> bool:
        if not self.password:
            self.logger.error(
                "DASHBOARD_PASSWORD no configurada: dashboard deshabilitado"
            )
            return False
        ctx = self
        try:
            httpd = ThreadingHTTPServer((self.host, self.port), _make_handler(ctx))
            httpd.daemon_threads = True
        except OSError as exc:
            self.logger.error(
                "No se pudo iniciar dashboard en %s:%s: %s", self.host, self.port, exc
            )
            return False
        # Si se pidió puerto 0 (pruebas), reflejar el puerto real asignado.
        self.port = int(httpd.server_address[1])
        self._httpd = httpd
        self._thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="ranpros-dashboard",
            daemon=True,
        )
        self._thread.start()
        self.logger.info(
            "Dashboard web activo en http://%s:%d (usuario=%s, ejecución manual=%s)",
            self.host, self.port, self.username,
            "ON" if self.manual_execution_enabled else "OFF",
        )
        return True

    def stop(self) -> None:
        httpd = self._httpd
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
            self._httpd = None
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        self._thread = None

    # ------------------------------------------------------------------ auth
    def authenticate(self, username: str, password: str) -> str | None:
        user_ok = hmac.compare_digest(
            (username or "").encode("utf-8"), self.username.encode("utf-8")
        )
        pass_ok = hmac.compare_digest(
            (password or "").encode("utf-8"), self.password.encode("utf-8")
        )
        if not (user_ok and pass_ok):
            return None
        token = secrets.token_urlsafe(32)
        with self._sessions_lock:
            now = time.time()
            # Limpiar sesiones caducadas
            for key in list(self._sessions):
                if self._sessions[key]["expires"] <= now:
                    self._sessions.pop(key, None)
            self._sessions[token] = {"user": self.username, "expires": now + 8 * 3600}
        return token

    def session_user(self, token: str | None) -> str | None:
        if not token:
            return None
        with self._sessions_lock:
            sess = self._sessions.get(token)
            if sess is None:
                return None
            if sess["expires"] <= time.time():
                self._sessions.pop(token, None)
                return None
            return str(sess["user"])

    def end_session(self, token: str | None) -> None:
        if not token:
            return
        with self._sessions_lock:
            self._sessions.pop(token, None)

    def login_allowed(self, ip: str) -> bool:
        now = time.time()
        with self._login_lock:
            q = self._login_attempts[ip]
            while q and now - q[0] > LOGIN_WINDOW_SECONDS:
                q.popleft()
            if len(q) >= LOGIN_MAX_ATTEMPTS:
                return False
            q.append(now)
            return True

    # ------------------------------------------------------------------ helpers
    def snapshot_payload(self, username: str) -> dict[str, Any]:
        return {
            "ok": True,
            "username": username,
            "state": self.state.snapshot(),
            "capabilities": {
                "manual_execution_enabled": self.manual_execution_enabled,
                "allow_real": self.allow_real,
                "environment": self.environment,
                "confirm_ttl_seconds": self.confirm_ttl_seconds,
            },
        }


def _make_handler(ctx: DashboardServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "RanProSDashboard/1.0"
        protocol_version = "HTTP/1.1"

        # -------------------------------------------------------------- utilities
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            if self.path.startswith("/api/") and self.command != "GET":
                ctx.logger.debug("HTTP %s %s - %s", self.command, self.path, fmt % args)
            elif not self.path.startswith("/api/") and not self.path.startswith("/static"):
                ctx.logger.debug("HTTP %s %s - %s", self.command, self.path, fmt % args)

        def _security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
                "form-action 'self'; frame-ancestors 'none'",
            )

        def _send_json(self, status: int, payload: dict[str, Any], *, extra_headers: list[tuple[str, str]] | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._security_headers()
            for key, value in extra_headers or []:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, filename: str, content_type: str) -> None:
            path = (WEB_DIR / filename).resolve()
            if path.parent != WEB_DIR.resolve() or not path.is_file():
                self._send_json(404, {"ok": False, "error": "not found"})
                return
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                return None
            if length <= 0 or length > MAX_BODY_BYTES:
                return None
            try:
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                return None
            return data if isinstance(data, dict) else None

        def _session_token(self) -> str | None:
            raw_cookie = self.headers.get("Cookie")
            if not raw_cookie:
                return None
            try:
                jar = cookies.SimpleCookie()
                jar.load(raw_cookie)
            except cookies.CookieError:
                return None
            morsel = jar.get(SESSION_COOKIE)
            return morsel.value if morsel is not None else None

        def _current_user(self) -> str | None:
            return ctx.session_user(self._session_token())

        def _cookie_header(self, token: str, *, max_age: int) -> str:
            parts = [
                f"{SESSION_COOKIE}={token}",
                "Path=/",
                "HttpOnly",
                "SameSite=Strict",
                f"Max-Age={max_age}",
            ]
            proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
            if ctx.force_secure_cookie or proto == "https":
                parts.append("Secure")
            return "; ".join(parts)

        def _require_auth(self) -> str | None:
            user = self._current_user()
            if user is None:
                self._send_json(401, {"ok": False, "error": "auth_required"})
            return user

        def _require_post_header(self) -> bool:
            if (self.headers.get("X-Requested-With") or "").strip() != "ranpros-dashboard":
                self._send_json(403, {"ok": False, "error": "cabecera X-Requested-With inválida"})
                return False
            return True

        # -------------------------------------------------------------- GET
        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/healthz":
                self._send_json(200, {"ok": True})
                return
            if path in STATIC_FILES:
                filename, content_type = STATIC_FILES[path]
                self._send_file(filename, content_type)
                return
            if path == "/api/avisador":
                self._journal(False)
                return
            if path == "/api/state":
                user = self._require_auth()
                if user is None:
                    return
                self._send_json(200, ctx.snapshot_payload(user))
                return
            if path.startswith("/api/"):
                self._send_json(404, {"ok": False, "error": "not found"})
                return
            self._send_json(404, {"ok": False, "error": "not found"})

        # -------------------------------------------------------------- POST
        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/api/avisador/push":
                self._journal(True, push=True)
                return
            if path == "/api/avisador":
                self._journal(True)
                return
            if path == "/api/login":
                self._handle_login()
                return
            if path == "/api/logout":
                self.close_connection = True
                token = self._session_token()
                ctx.end_session(token)
                self._send_json(
                    200,
                    {"ok": True},
                    extra_headers=[("Set-Cookie", self._cookie_header("", max_age=0))],
                )
                return
            if path == "/api/signals/confirm" or path == "/api/signals/reject":
                self._send_json(404, {"ok": False, "error": "not found"})
                return
            if path.startswith("/api/signals/") and path.endswith(("/confirm", "/reject")):
                user = self._require_auth()
                if user is None:
                    return
                if not self._require_post_header():
                    return
                parts = [p for p in path.split("/") if p]
                # ["api", "signals", "<id>", "confirm"|"reject"]
                if len(parts) != 4:
                    self._send_json(404, {"ok": False, "error": "not found"})
                    return
                signal_id = parts[2]
                action = parts[3]
                if action == "reject":
                    result = ctx.manager.reject(signal_id)
                    self._send_json(200, result)
                    return
                self._handle_confirm(signal_id)
                return
            if path.startswith("/api/"):
                user = self._require_auth()
                if user is None:
                    return
                self._send_json(404, {"ok": False, "error": "not found"})
                return
            self._send_json(404, {"ok": False, "error": "not found"})

        def _journal(self, write, *, push=False):
            if write:
                self.close_connection = True
            if not self._require_auth() or (write and not self._require_post_header()):
                return
            conn = ctx.state.snapshot()["connection"]
            account = conn.get("account_id")
            if not ctx.journal or ctx.environment != "demo" or conn.get("mode") != "demo" or not account:
                self._send_json(503, {"error": "Avisador requiere medición activa y cuenta Options demo."})
                return
            try:
                if push:
                    if ctx.push_devices is None:
                        self._send_json(503, {"error": "Firebase no está configurado en el servidor."})
                        return
                    settings = ctx.push_devices.settings(account, self._read_json_body())
                    self._send_json(200, dict(ok=True, **settings))
                elif write:
                    if not ctx.journal.save(account, self._read_json_body()):
                        self._send_json(409, {"error": "El registro cambió. Vuelve a abrirlo para editarlo."})
                        return
                    self._send_json(200, {"ok": True})
                else:
                    q = parse_qs(urlparse(self.path).query)
                    if "signal" in q:
                        item = ctx.journal.signal(account, json.loads(q["signal"][0]))
                        self._send_json(200, dict(ok=True, item=item))
                        return
                    view = q.get("view", ["all"])[0]
                    before = int(q["before"][0]) if "before" in q else None
                    symbols = q.get("symbol", [])
                    if len(symbols) > 1 or (symbols and symbols[0] not in ctx.feed_symbols):
                        raise ValueError
                    symbol = symbols[0] if symbols else None
                    if view == "paths":
                        if not ctx.path_audit:
                            self._send_json(503, {"error": "Spikes y trayectos no está activo en esta medición."})
                            return
                        page = ctx.path_audit.page(account, before, symbol=symbol)
                    elif view == "shadow":
                        if not ctx.volatility_shadow:
                            self._send_json(503, {"error": "Volatility v2 no está activo en esta medición."})
                            return
                        page = ctx.volatility_shadow.page(account, before, symbol=symbol)
                    else:
                        page = ctx.journal.page(account, view, before, symbol=symbol)
                    self._send_json(200, dict(ok=True, account=account, connected=conn["connected"],
                                              symbols=ctx.feed_symbols, **page))
            except (ValueError, OverflowError, UnicodeError):
                self._send_json(400, {"error": "Datos del diario inválidos."})
            except LookupError:
                self._send_json(404, {"error": "Señal inexistente."})
            except sqlite3.Error:
                self._send_json(503, {"error": "Diario no disponible. Reintenta en unos segundos."})

        def _handle_login(self) -> None:
            ip = self.client_address[0] if self.client_address else "unknown"
            if not ctx.login_allowed(ip):
                self._send_json(429, {"ok": False, "error": "demasiados intentos; espera un minuto"})
                return
            data = self._read_json_body()
            if data is None:
                self._send_json(400, {"ok": False, "error": "JSON inválido"})
                return
            username = str(data.get("username") or "")
            password = str(data.get("password") or "")
            token = ctx.authenticate(username, password)
            if token is None:
                time.sleep(0.35)
                self._send_json(401, {"ok": False, "error": "usuario o contraseña incorrectos"})
                return
            self._send_json(
                200,
                {"ok": True, "username": ctx.username},
                extra_headers=[("Set-Cookie", self._cookie_header(token, max_age=8 * 3600))],
            )

        def _handle_confirm(self, signal_id: str) -> None:
            if not ctx.manual_execution_enabled:
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "error": "Ejecución manual deshabilitada (DASHBOARD_MANUAL_EXECUTION=false)",
                    },
                )
                return
            try:
                future = asyncio.run_coroutine_threadsafe(
                    ctx.manager.confirm(signal_id), ctx.loop
                )
                result = future.result(timeout=45.0)
            except Exception as exc:  # noqa: BLE001
                ctx.logger.exception("Error confirmando señal %s: %s", signal_id, exc)
                self._send_json(500, {"ok": False, "error": f"error interno: {exc}"})
                return
            self._send_json(200, result)

    return Handler
