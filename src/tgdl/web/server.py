"""FastAPI app factory and in-loop uvicorn startup."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import socket
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..logging_setup import log_event
from .common import STATIC_DIR, LoginRequired, render
from .security import LoginLimiter, SessionManager

if TYPE_CHECKING:
    from ..app import App

log = logging.getLogger("tgdl.web")

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; font-src 'self'; object-src 'none'; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'")
SECURITY_HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=()"),
]


class SecurityHeadersMiddleware:
    """Pure ASGI (does not buffer streaming/SSE responses)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_static = scope["path"].startswith("/static/")
        versioned = is_static and b"v=" in scope.get("query_string", b"")

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                headers += [(k, v) for k, v in SECURITY_HEADERS if k not in existing]
                if b"cache-control" not in existing:
                    if versioned:    # URL changes whenever the content changes
                        headers.append((b"cache-control", b"public, max-age=31536000, immutable"))
                    elif is_static:  # always revalidate (ETag / Last-Modified)
                        headers.append((b"cache-control", b"no-cache"))
                    else:
                        headers.append((b"cache-control", b"no-store"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_wrapper)


HOST_REJECTED_TEXT = (
    "Host not allowed: {host}\n\n"
    "This name is not in the list of allowed host names (protection against DNS rebinding).\n"
    "Use http://localhost:PORT through an SSH tunnel, the server's IP address, or add the name\n"
    "to ALLOWED_HOSTS in .env (comma separated) and restart tgdl.\n\n"
    "不允許的主機名稱：{host}\n\n"
    "此名稱不在允許清單中（防止 DNS rebinding 攻擊）。\n"
    "請透過 SSH tunnel 使用 http://localhost:埠號、改用伺服器的 IP 位址，\n"
    "或在 .env 的 ALLOWED_HOSTS 加入此名稱（以逗號分隔）後重新啟動 tgdl。\n"
)


def split_host(header: str) -> str | None:
    """Host header -> lowercase host without port; None if malformed."""
    h = header.strip().lower()
    if not h or any(c in h for c in " /\\@?#"):
        return None
    if h.startswith("["):  # [IPv6]:port
        end = h.find("]")
        return h[1:end] if end > 0 else None
    if h.count(":") == 1:
        h, _, port = h.partition(":")
        if port and not port.isdigit():
            return None
    return h or None


def host_allowed(header: str | None, allowed: set[str]) -> bool:
    """IP literals are always fine: DNS rebinding needs an attacker-controlled
    *name*. Names must be listed (localhost + ALLOWED_HOSTS + WEB_HOST)."""
    host = split_host(header or "")
    if host is None:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return host in allowed or host.rstrip(".") in allowed


class HostGuardMiddleware:
    def __init__(self, app: ASGIApp, allowed_hosts: list[str]) -> None:
        self.app = app
        self.allowed = {h.strip("[]").lower() for h in allowed_hosts}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        raw = ""
        for k, v in scope.get("headers", []):
            if k == b"host":
                raw = v.decode("latin-1")
                break
        if host_allowed(raw, self.allowed):
            await self.app(scope, receive, send)
            return
        shown = "".join(c for c in raw[:100] if c.isprintable()) or "(empty)"
        log_event(log, logging.WARNING, "host_rejected",
                  f"host={shown!r}; add it to ALLOWED_HOSTS in .env to allow it",
                  reason="host_not_allowed")
        await PlainTextResponse(HOST_REJECTED_TEXT.format(host=shown), status_code=400)(
            scope, receive, send)


def create_app(core: "App") -> FastAPI:
    from .routes import auth, dashboard, forwards, history, logs, monitors, settings

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.core = core
    app.state.sessions = SessionManager(core.repo)
    app.state.limiter = LoginLimiter(core.repo)

    app.add_middleware(HostGuardMiddleware, allowed_hosts=core.cfg.allowed_hosts)
    app.add_middleware(SecurityHeadersMiddleware)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    for module in (auth, dashboard, monitors, forwards, settings, history, logs):
        app.include_router(module.router)

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, _exc: LoginRequired) -> Response:
        if request.headers.get("hx-request"):
            return Response(status_code=401, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException) -> Response:
        if exc.status_code == 403:
            return PlainTextResponse("Forbidden", status_code=403)
        if exc.status_code == 404:
            return PlainTextResponse("Not found", status_code=404)
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def _server_error(request: Request, exc: Exception) -> Response:
        log_event(log, logging.ERROR, "web_error", f"path={request.url.path} error={exc!r}",
                  reason=type(exc).__name__)
        return PlainTextResponse("Internal error", status_code=500)

    _ = render  # re-exported for routes
    return app


class _InLoopServer(uvicorn.Server):
    """uvicorn installs its own SIGINT/SIGTERM handlers; `tgdl serve` owns
    signal handling (graceful shutdown of workers first)."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class WebBindError(OSError):
    pass


def bind_socket(host: str, port: int) -> socket.socket:
    """Bind ourselves: uvicorn would sys.exit() on failure, killing the loop."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError as exc:
        sock.close()
        raise WebBindError(f"{host}:{port}: {exc.strerror}") from exc
    return sock


async def start_web(core: "App") -> asyncio.Task[Any]:
    sock = bind_socket(core.cfg.web_host, core.cfg.web_port)
    config = uvicorn.Config(
        create_app(core), log_level="warning", access_log=False, lifespan="off",
        proxy_headers=False, server_header=False, timeout_graceful_shutdown=3,
    )
    server = _InLoopServer(config)
    core.web_server = server
    task = asyncio.create_task(server.serve(sockets=[sock]), name="web")
    for _ in range(100):
        if server.started or task.done():
            break
        await asyncio.sleep(0.05)
    if task.done():
        raise WebBindError(f"web server failed to start on {core.cfg.web_host}:{core.cfg.web_port}")
    log_event(log, logging.INFO, "web_start", f"http://{core.cfg.web_host}:{core.cfg.web_port}")
    return task
