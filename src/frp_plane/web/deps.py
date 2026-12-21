"""Shared request helpers: settings, current user, role guards, CSRF, flash."""
from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException, Request

from ..app import auth
from ..app.db import db_session, write_lock
from ..app.models import Session as DbSession, User
from ..settings import Settings, load_settings


def get_settings() -> Settings:
    return load_settings()


def _token(request: Request) -> str | None:
    return request.cookies.get(auth.COOKIE_NAME)


def current_session(request: Request):
    settings = get_settings()  # called directly (not via FastAPI DI) from sync helpers
    db = db_session()
    try:
        with write_lock:
            row, user = auth.get_session(db, _token(request), settings.session_idle_minutes)
            if row is not None:
                db.commit()
        return row, user
    finally:
        db.close()


def get_user(request: Request) -> User | None:
    """JSON API actor: the browser session. There is no other API credential — API keys were
    removed (0.10.0): scripts run the local CLI, or log in and call /api/v1/* with the session."""
    _row, user = current_session(request)
    return user


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _same_origin(request: Request) -> bool:
    """Browser-origin check for cookie-authenticated state changes.

    SameSite=Lax does not help here: every service on the same host (frps vhost ports, other
    panels) is the *same site*, so a page there could make the logged-in operator's browser
    POST to /api/v1/*. Browsers declare the initiator in Sec-Fetch-Site (same-origin / same-site
    / cross-site) and Origin; both are only honoured when present, so non-browser clients
    that merely carry a cookie keep working.
    """
    sfs = request.headers.get("sec-fetch-site")
    if sfs is not None and sfs not in ("same-origin", "none"):
        return False
    origin = request.headers.get("origin")
    if origin:
        from urllib.parse import urlparse

        if urlparse(origin).netloc != request.headers.get("host", ""):
            return False
    return True


LOGIN_REDIRECT = "/login?expired=1"
PWD_CHANGE_REQUIRED = {"code": 403, "message": "请先登录控制台修改初始密码", "detail": "password_change_required"}


def require_user(request: Request) -> User:
    """JSON API guard: never redirects. A script calling /api/v1/* must get an
    HTTP 401 it can act on, not a 303 to a login form it cannot render."""
    user = get_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="authentication required")
    if request.method not in SAFE_METHODS and not _same_origin(request):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "跨站请求被拒绝（请从控制台页面发起操作）", "detail": "cross_origin"})
    if user.must_change_pwd:
        raise HTTPException(status_code=403, detail=PWD_CHANGE_REQUIRED)
    return user


def require_page_user(request: Request) -> User:
    """HTML page guard: the browser session only — a page is a browser surface with CSRF
    protection, and nothing but a session may open it.
    Until the initial password has been changed every page redirects to /settings."""
    _row, user = current_session(request)
    if user is None:
        raise HTTPException(status_code=302, headers={"Location": LOGIN_REDIRECT})
    path = request.url.path
    if user.must_change_pwd and path != "/settings" and not path.startswith("/settings/") \
            and not path.startswith("/static/") and path != "/logout":
        raise HTTPException(status_code=302, headers={"Location": "/settings"})
    return user


# Single-account deployment: there are no roles any more. The names stay as
# aliases so call sites keep their self-documenting intent.
require_operator = require_user
require_admin = require_user


# ------------------------------------------------------------------ CSRF / flash
def csrf_token(request: Request) -> str:
    row, _user = current_session(request)
    return row.csrf if row is not None else ""


async def check_csrf(request: Request) -> None:
    """Form-post guard: compare submitted token with the session's token."""
    row, _user = current_session(request)
    if row is None:
        raise HTTPException(status_code=302, headers={"Location": LOGIN_REDIRECT})
    form = await request.form()
    given = str(form.get("_csrf", ""))
    if not given or given != row.csrf:
        raise HTTPException(status_code=403, detail="CSRF 校验失败，请刷新页面重试")


def flash_set(request: Request, message: str, kind: str = "ok") -> None:
    """One-shot message stored on the session row (survives the redirect of PRG)."""
    row, _user = current_session(request)
    if row is not None:
        db = db_session()
        try:
            with write_lock:
                fresh = db.get(DbSession, row.id)
                if fresh is not None:
                    fresh.flash = f"{kind}|{message[:500]}"
                    db.commit()
        finally:
            db.close()


def flash_pop(request: Request) -> tuple[str, str] | None:
    row, _user = current_session(request)
    if row is None or not row.flash:
        return None
    db = db_session()
    try:
        with write_lock:
            fresh = db.get(DbSession, row.id)
            if fresh is None or not fresh.flash:
                return None
            msg = fresh.flash
            fresh.flash = ""
            db.commit()
    finally:
        db.close()
    kind, _, message = msg.partition("|")
    return message, kind if kind in ("ok", "error", "warn", "token") else "ok"


def base_context(request: Request, user: User | None, **extra: Any) -> dict:
    ctx: dict[str, Any] = {
        "request": request,
        "user": user,
        "csrf": csrf_token(request) if user else "",
        "flash": flash_pop(request),
        "active": "",
    }
    try:
        from ..app import service

        ctx["frps"] = service.single_frps(load_settings())
    except Exception:  # noqa: BLE001 - footer must never break a page
        ctx["frps"] = None
    ctx.update(extra)
    return ctx


def client_ip(request: Request) -> str:
    """Client IP for the login throttle and the session list. X-Forwarded-For is only
    honoured when FRP_PLANE_TRUST_PROXY=1 — otherwise anyone could pick their own IP."""
    if get_settings().trust_proxy_headers:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "")[:64]
