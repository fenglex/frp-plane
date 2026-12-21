"""Agent API — token-authenticated endpoints used by the client installer/agent.

Design notes:
- The pull token IS the identity (no client id in the URL); it authorises exactly
  one client, and only its own desired config.
- Metadata travels in headers (base64 for free-form text) so the report body can be
  the raw frpc /api/status document, byte for byte.
- desired supports If-None-Match -> 304 to keep 30s polls cheap.
"""
from __future__ import annotations

import base64
import hashlib

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse

from ..app import service
from ..settings import load_settings
from .deps import get_settings

router = APIRouter(prefix="/api/v1/agent", tags=["agent"])

MISSING_TOKEN = HTTPException(status_code=401, detail="missing pull token", headers={"WWW-Authenticate": "Bearer"})


def _client(request: Request, authorization: str | None) -> Client:
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token:
        raise MISSING_TOKEN
    row = service.client_by_token(token)
    if row is None:
        raise HTTPException(status_code=401, detail="invalid pull token")
    return row


@router.get("/info", response_class=PlainTextResponse)
def agent_info(request: Request, authorization: str | None = Header(default=None)):
    settings = get_settings()
    c = _client(request, authorization)
    frps = service.frps_get(c.frps_id)
    return service.agent_info(c, frps)


@router.get("/desired")
def agent_desired(request: Request, authorization: str | None = Header(default=None), if_none_match: str | None = Header(default=None)):
    settings = get_settings()
    c = _client(request, authorization)
    view = service.client_view(settings, c.id)
    if view.render is None:
        raise HTTPException(status_code=404, detail=view.render_error or "该客户端尚未定义任何配置")
    etag = '"%s"' % view.render.sha256
    headers = {
        "ETag": etag,
        "X-Frp-Version": c.frp_version,
        "X-Frp-OS-Arch": c.os_arch,
        "X-Frp-Admin-Port": str(c.admin_port),
        "X-Frp-Admin-User": c.admin_user,
        "X-Frp-Admin-Password": c.admin_password,
        "X-Frp-Restart": "1" if view.render.restart_required else "",
    }
    if if_none_match and if_none_match.strip() == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=view.render.text, media_type="text/plain; charset=utf-8", headers=headers)


@router.post("/report")
async def agent_report(
    request: Request,
    authorization: str | None = Header(default=None),
    x_applied_hash: str = Header(default=""),
    x_prev_hash: str = Header(default=""),
    x_changed: str = Header(default=""),
    x_verify_ok: str | None = Header(default=None),
    x_reload_ok: str | None = Header(default=None),
    x_frpc_running: str = Header(default=""),
    x_frpc_version: str = Header(default=""),
    x_repaired: str = Header(default=""),
    x_running_hash: str = Header(default=""),
    x_error_b64: str = Header(default=""),
):
    settings = get_settings()
    c = _client(request, authorization)
    body = (await request.body()).decode("utf-8", "replace")
    error = ""
    if x_error_b64:
        try:
            error = base64.b64decode(x_error_b64).decode("utf-8", "replace")[:2000]
        except Exception:
            error = "agent error (undecodable)"

    def _tri(v: str | None) -> int | None:
        if v is None or v == "":
            return None
        return 1 if v.strip().lower() in ("1", "true", "yes") else 0

    service.ingest_report(
        settings,
        c.id,
        applied_hash=x_applied_hash.strip(),
        prev_hash=x_prev_hash.strip(),
        changed=x_changed.strip().lower() in ("1", "true", "yes"),
        verify_ok=_tri(x_verify_ok),
        reload_ok=_tri(x_reload_ok),
        frpc_running=x_frpc_running.strip().lower() in ("1", "true", "yes"),
        error=error,
        status_json=body[:1_000_000],  # ~5k proxies; the old 20k cap silently broke big clients
        frpc_version=x_frpc_version.strip(),
        repaired=x_repaired.strip().lower() in ("1", "true", "yes"),
        running_hash=x_running_hash.strip(),
    )
    return Response(status_code=204)


@router.get("/frp/{os_}/{arch}")
def agent_frp_package(os_: str, arch: str, request: Request, authorization: str | None = Header(default=None)):
    """Stream the frp release archive for the agent's platform from the console cache."""
    import re as _re

    from ..app import frpbin

    settings = get_settings()
    c = _client(request, authorization)  # noqa: F841 - the package must match THIS client's pinned version
    if os_ not in ("linux", "darwin", "windows") or not _re.fullmatch(r"[a-z0-9_]+", arch or ""):
        raise HTTPException(status_code=400, detail="unsupported platform")

    # The console verifies configs with the frpc of client.frp_version, so the agent must run
    # exactly that build; never hand out whatever platform archive happens to be cached first.
    want = frpbin.archive_name(c.frp_version, os_, arch)
    archives = frpbin.list_archives(settings)
    sha = archives.get(want)
    if not sha:
        raise HTTPException(
            status_code=404,
            detail=f"控制台未缓存 frp {c.frp_version} {os_}/{arch} 发行包，请先执行 frp fetch {c.frp_version} --arch {arch}",
        )
    file_path = settings.archive_dir / want
    headers = {"X-Sha256": sha, "X-Frp-Version": c.frp_version}
    return FileResponse(file_path, media_type="application/octet-stream", headers=headers, filename=want)
