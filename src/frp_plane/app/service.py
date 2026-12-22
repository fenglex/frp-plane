"""Domain logic — the single implementation layer. Web pages, the JSON API and the
CLI are thin callers; nothing here knows about HTTP or Typer.

Every public function opens its own transaction (write paths are serialised with a
process lock because the service is single-process), so callers never pass a session
in. ORM objects returned are detached but their columns stay readable.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import time
import tomllib
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from ..settings import Settings, load_settings
from .auth import gen_password, hash_password, hash_token, new_token
from .db import session_scope, write_lock
from .models import (
    Ack,
    Client,
    Frps,
    Push,
    Session as DbSession,
    Snapshot,
    Tunnel,
    User,
    utcnow,
)
from .render import PROXY_TYPES, RenderError, RenderResult, cold_hash, render, tunnel_to_def
from .validate import VerifyResult, precheck_client, precheck_tunnels, verify_text


class ServiceError(Exception):
    def __init__(self, message: str, *, code: int = 400, detail: str = ""):
        super().__init__(message)
        self.message = message
        self.code = code
        self.detail = detail


# ====================================================================== bootstrap
def bootstrap(settings: Settings) -> tuple[str, str] | None:
    """Create dirs + schema; create the fixed admin account when the user table is empty
    and make sure the single frps row exists (seeded from FRP_PLANE_FRPS_*).
    Returns (username, password) only on the very first run."""
    settings.ensure_dirs()
    from .db import init_db, init_engine

    init_engine(settings.db_path)
    init_db()
    created = None
    with write_lock, session_scope() as db:
        if not db.scalar(select(func.count(User.id))):
            # Random initial password, printed exactly once by `frp-plane init`; the first
            # login is forced to /settings to change it (must_change_pwd).
            username, password = "admin", gen_password(20)
            db.add(User(username=username, password_hash=hash_password(password), role="admin", must_change_pwd=True))
            created = (username, password)
    single_frps(settings)
    return created


# ====================================================================== frps
# There is exactly one frps server. Its single row is seeded from
# FRP_PLANE_FRPS_* on first use. For addr/token/version/public_addr any
# non-empty env value keeps overriding the row; `port` is seeded only: after the
# row exists, change it persistently with `frp-plane frps set --port N`
# (otherwise an old FRP_PLANE_FRPS_PORT in console.env would revert CLI edits).
DEFAULT_FRPS_PORT = 8443


def single_frps(settings: Settings | None = None) -> Frps:
    with write_lock, session_scope() as db:
        row = db.scalar(select(Frps).order_by(Frps.id).limit(1))
        if row is None:
            row = Frps(
                name="frps",
                addr=(settings.frps_addr if settings else "") or "127.0.0.1",
                port=int(settings.frps_port if settings and settings.frps_port else DEFAULT_FRPS_PORT),
                token=(settings.frps_token if settings else "") or "",
                version=(settings.frps_version if settings else "") or "",
                notes="",
            )
            db.add(row)
            db.flush()
            return row
        if settings is not None:
            if settings.frps_addr and row.addr != settings.frps_addr:
                row.addr = settings.frps_addr
            if settings.frps_token and row.token != settings.frps_token:
                row.token = settings.frps_token
            if settings.frps_version and row.version != settings.frps_version:
                row.version = settings.frps_version
            if settings.frps_public_addr and row.public_addr != settings.frps_public_addr:
                row.public_addr = validate_public_addr(settings.frps_public_addr)
            db.flush()
        return row


def frps_list(db=None) -> list[Frps]:
    from sqlalchemy.orm import selectinload

    with session_scope() as s:
        return list(s.scalars(select(Frps).options(selectinload(Frps.clients)).order_by(Frps.id)))


def frps_get(id_or_name: int | str) -> Frps:
    with session_scope() as s:
        row = _get_frps(s, id_or_name)
        return row


def _get_frps(s, id_or_name) -> Frps:
    if isinstance(id_or_name, int) or (isinstance(id_or_name, str) and id_or_name.isdigit()):
        row = s.get(Frps, int(id_or_name))
    else:
        row = s.scalar(select(Frps).where(Frps.name == id_or_name))
    if row is None:
        raise ServiceError(f"frps 不存在: {id_or_name}", code=404)
    return row


def frps_create(actor: str, name: str, addr: str, port: int = DEFAULT_FRPS_PORT, token: str = "", notes: str = "", version: str = "") -> Frps:
    if not name or not addr:
        raise ServiceError("frps 名称与地址必填")
    with write_lock, session_scope() as db:
        if db.scalar(select(Frps).where(Frps.name == name)):
            raise ServiceError(f"frps 名称已存在: {name}")
        row = Frps(name=name.strip(), addr=addr.strip(), port=int(port or DEFAULT_FRPS_PORT), token=token or "", notes=notes or "", version=(version or "").strip())
        db.add(row)
        db.flush()
        return row


def frps_update(actor: str, id_or_name, *, name: str | None = None, addr: str | None = None, port: int | None = None,
                token: str | None = None, notes: str | None = None, version: str | None = None,
                public_addr: str | None = None, vhost_http_port: int | None = None,
                vhost_https_port: int | None = None) -> Frps:
    with write_lock, session_scope() as db:
        row = _get_frps(db, id_or_name)
        if name is not None and name != row.name:
            if db.scalar(select(Frps).where(Frps.name == name, Frps.id != row.id)):
                raise ServiceError(f"frps 名称已存在: {name}")
            row.name = name.strip()
        if addr is not None:
            row.addr = addr.strip()
        if port is not None:
            row.port = int(port)
        if token:
            row.token = token  # empty string keeps the old one
        if notes is not None:
            row.notes = notes
        if version is not None:
            row.version = version.strip()
        if public_addr is not None:
            row.public_addr = validate_public_addr(public_addr)
        if vhost_http_port is not None:
            row.vhost_http_port = int(vhost_http_port)
        if vhost_https_port is not None:
            row.vhost_https_port = int(vhost_https_port)
        db.flush()
        return row


_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


def validate_public_addr(value: str) -> str:
    """Public address of the frps server: an IPv4/IPv6 literal or a hostname (no scheme/port)."""
    v = (value or "").strip()
    if not v:
        return ""
    try:
        ipaddress.ip_address(v)
        return v
    except ValueError:
        pass
    if not _HOSTNAME_RE.match(v):
        raise ServiceError("公网地址必须是 IP 或域名（不含 http:// 与端口）", code=422, detail=v[:80])
    return v.lower()


def frps_delete(actor: str, id_or_name) -> None:
    with write_lock, session_scope() as db:
        row = _get_frps(db, id_or_name)
        n = db.scalar(select(func.count(Client.id)).where(Client.frps_id == row.id)) or 0
        if n:
            raise ServiceError(f"仍有 {n} 个客户端使用该 frps，请先迁移或删除客户端")
        db.delete(row)


# ====================================================================== clients
def client_list() -> list[Client]:
    with session_scope() as s:
        rows = s.scalars(select(Client).order_by(Client.name)).all()
        for c in rows:
            _ = c.tunnels  # load before detach
        return list(rows)


def _get_client(s, id_or_name) -> Client:
    if isinstance(id_or_name, int) or (isinstance(id_or_name, str) and id_or_name.isdigit()):
        row = s.get(Client, int(id_or_name))
    else:
        row = s.scalar(select(Client).where(Client.name == id_or_name))
    if row is None:
        raise ServiceError(f"客户端不存在: {id_or_name}", code=404)
    return row


def client_get(id_or_name) -> Client:
    with session_scope() as s:
        return _get_client(s, id_or_name)


def client_by_token(token: str) -> Client | None:
    if not token:
        return None
    with session_scope() as s:
        return s.scalar(select(Client).where(Client.token_hash == hash_token(token)))


def client_create(actor: str, *, name: str, frps_id: int, grp: str = "default", frp_version: str, os_arch: str = "linux_amd64",
                  admin_port: int = 7400, admin_user: str = "frpadmin", extra_json: str = "{}", notes: str = "") -> tuple[Client, str]:
    errors = precheck_client(name, frp_version, admin_port, extra_json)
    if errors:
        raise ServiceError("客户端字段有误", detail="; ".join(errors))
    with write_lock, session_scope() as db:
        frps = _get_frps(db, frps_id)
        if db.scalar(select(Client).where(Client.name == name)):
            raise ServiceError(f"客户端名称已存在: {name}")
        token = new_token(32)
        row = Client(
            name=name.strip(), frps_id=frps.id, grp=(grp or "default").strip(), frp_version=frp_version.strip(),
            os_arch=(os_arch or "linux_amd64").strip(), admin_port=int(admin_port or 7400), admin_user=admin_user or "frpadmin",
            admin_password=gen_password(24), token_hash=hash_token(token), token_hint=token[-4:], extra_json=extra_json or "{}",
            state="pending", cfg_state="pending", run_state="unknown", state_detail="等待首次下发", notes=notes or "",
        )
        db.add(row)
        db.flush()
        return row, token


def client_update(actor: str, id_or_name, **fields) -> Client:
    allowed = {"name", "grp", "frps_id", "frp_version", "os_arch", "admin_port", "admin_user", "admin_password", "extra_json", "notes"}
    unknown = set(fields) - allowed
    if unknown:
        raise ServiceError(f"未知字段: {sorted(unknown)}")
    with write_lock, session_scope() as db:
        row = _get_client(db, id_or_name)
        before = {"name": row.name, "frps_id": row.frps_id, "frp_version": row.frp_version, "os_arch": row.os_arch, "admin_port": row.admin_port}
        if "frps_id" in fields and fields["frps_id"]:
            try:
                new_frps_id = int(fields["frps_id"])
            except (TypeError, ValueError):
                raise ServiceError(f"frps 不存在: {fields['frps_id']!r}", code=404)
            if new_frps_id != row.frps_id:
                new_frps = _get_frps(db, new_frps_id)
                try:
                    # moving clients between frps instances re-checks port uniqueness via the DB index
                    db.execute(update(Tunnel).where(Tunnel.client_id == row.id).values(frps_id=new_frps.id))
                    db.flush()
                except IntegrityError:
                    raise ServiceError("切换 frps 失败：存在与目标 frps 上其他客户端冲突的远程端口")
                row.frps_id = new_frps.id
        if "name" in fields and fields["name"] and fields["name"] != row.name:
            errors = precheck_client(fields["name"], row.frp_version, row.admin_port, row.extra_json)
            if errors:
                raise ServiceError("客户端名称不合法", detail="; ".join(errors))
            if db.scalar(select(Client).where(Client.name == fields["name"], Client.id != row.id)):
                raise ServiceError(f"客户端名称已存在: {fields['name']}")
            row.name = fields["name"].strip()
        if "grp" in fields and fields["grp"] is not None:
            row.grp = (fields["grp"] or "default").strip()
        if "frp_version" in fields and fields["frp_version"]:
            v = fields["frp_version"].strip()
            errors = precheck_client(row.name, v, row.admin_port, row.extra_json)
            if errors:
                raise ServiceError("frp 版本格式不合法", detail=errors[0])
            row.frp_version = v
        if "os_arch" in fields and fields["os_arch"]:
            row.os_arch = fields["os_arch"].strip()
        if "admin_port" in fields and fields["admin_port"]:
            row.admin_port = int(fields["admin_port"])
        if "admin_user" in fields and fields["admin_user"]:
            row.admin_user = fields["admin_user"].strip()
        if fields.get("admin_password"):
            row.admin_password = fields["admin_password"]
        if "extra_json" in fields and fields["extra_json"] is not None:
            errors = precheck_client(row.name, row.frp_version, row.admin_port, fields["extra_json"])
            if errors:
                raise ServiceError("扩展字段不合法", detail="; ".join(errors))
            row.extra_json = fields["extra_json"] or "{}"
        if "notes" in fields and fields["notes"] is not None:
            row.notes = fields["notes"]
        db.flush()
        return row


def client_rotate_token(actor: str, id_or_name) -> str:
    with write_lock, session_scope() as db:
        row = _get_client(db, id_or_name)
        token = new_token(32)
        row.token_hash = hash_token(token)
        row.token_hint = token[-4:]
        db.flush()
        return token


def client_delete(actor: str, id_or_name) -> None:
    with write_lock, session_scope() as db:
        row = _get_client(db, id_or_name)
        n_t = db.scalar(select(func.count(Tunnel.id)).where(Tunnel.client_id == row.id)) or 0
        # detach pushes pointing at this client's snapshots first: push.snapshot_id is an FK
        # to snapshot.id, deleting snapshots without this fails with FOREIGN KEY constraint
        snap_ids = select(Snapshot.id).where(Snapshot.client_id == row.id)
        db.execute(update(Push).where(Push.snapshot_id.in_(snap_ids)).values(snapshot_id=None))
        db.execute(delete(Ack).where(Ack.client_id == row.id))
        db.execute(delete(Snapshot).where(Snapshot.client_id == row.id))
        db.execute(delete(Push).where(Push.client_id == row.id))
        for t in row.tunnels:
            db.delete(t)
        db.flush()
        name = row.name
        db.delete(row)
    # remove this client's on-disk snapshot files (best effort, after commit)
    try:
        shutil.rmtree(Path(load_settings().snaps_dir) / name, ignore_errors=True)
    except Exception:
        pass


# ====================================================================== tunnels
TUNNEL_FIELDS = {
    "kind", "name", "type", "local_ip", "local_port", "remote_port", "custom_domains", "subdomain", "secret_key",
    "server_name", "bind_addr", "bind_port", "enabled", "extra_json", "notes",
}


def _coerce_tunnel(fields: dict) -> dict:
    out = {}
    for k in TUNNEL_FIELDS:
        if k in fields and fields[k] is not None:
            out[k] = fields[k]
    for k in ("local_port", "remote_port", "bind_port"):
        if k in out:
            v = out[k]
            if v == "":
                out[k] = None
            else:
                try:
                    out[k] = int(v)
                except (TypeError, ValueError):
                    raise ServiceError(f"{k} 必须是整数")
    if "enabled" in out:
        out["enabled"] = _truthy(out["enabled"])
    if out.get("kind") == "visitor":
        out.pop("local_port", None); out.pop("remote_port", None); out.pop("local_ip", None)
    return out


def _truthy(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "on", "yes", "y")


def tunnel_list(client_id: int | None = None) -> list[Tunnel]:
    with session_scope() as s:
        q = select(Tunnel).order_by(Tunnel.client_id, Tunnel.kind, Tunnel.name)
        if client_id is not None:
            q = q.where(Tunnel.client_id == client_id)
        return list(s.scalars(q))


def _get_tunnel(s, tunnel_id: int, client_id: int | None = None) -> Tunnel:
    row = s.get(Tunnel, int(tunnel_id))
    if row is None or (client_id is not None and row.client_id != client_id):
        raise ServiceError(f"隧道不存在: {tunnel_id}", code=404)
    return row


def tunnel_create(actor: str, client_id: int, **fields) -> Tunnel:
    data = _coerce_tunnel(fields)
    data.setdefault("kind", "proxy")
    data.setdefault("enabled", True)
    with write_lock, session_scope() as db:
        client = _get_client(db, client_id)
        row = Tunnel(client_id=client.id, frps_id=client.frps_id, **data)
        # Field errors first: a missing type must read as a field error, not as a NOT NULL constraint.
        errors = precheck_tunnels([row])
        if errors:
            raise ServiceError("隧道字段有误", detail="; ".join(errors))
        try:
            db.add(row)
            db.flush()
        except IntegrityError as e:
            raise ServiceError(_integrity_message(e, data))
        return row


def tunnel_update(actor: str, tunnel_id: int, **fields) -> Tunnel:
    data = _coerce_tunnel(fields)
    with write_lock, session_scope() as db:
        row = _get_tunnel(db, tunnel_id)
        before = tunnel_to_def(row)
        try:
            for k, v in data.items():
                setattr(row, k, v)
            row.frps_id = row.client.frps_id
            db.flush()
        except IntegrityError as e:
            raise ServiceError(_integrity_message(e, data))
        errors = precheck_tunnels([row])
        if errors:
            raise ServiceError("隧道字段有误", detail="; ".join(errors))
        row.rev = (row.rev or 0) + 1
        return row


def tunnel_delete(actor: str, tunnel_id: int) -> None:
    with write_lock, session_scope() as db:
        row = _get_tunnel(db, tunnel_id)
        db.delete(row)


def tunnel_set_enabled(actor: str, tunnel_id: int, enabled: bool) -> Tunnel:
    with write_lock, session_scope() as db:
        row = _get_tunnel(db, tunnel_id)
        before = tunnel_to_def(row)
        try:
            row.enabled = enabled
            db.flush()
        except IntegrityError as e:
            raise ServiceError(_integrity_message(e, {"enabled": enabled}))
        return row


def _integrity_message(e: Exception, data: dict) -> str:
    msg = str(e)
    if "uq_tunnel_remote_port" in msg:
        return f"远程端口 {data.get('remote_port', '')} 已被同一 frps 上的其他 {data.get('type', 'tcp')} 隧道占用"
    if "uq_tunnel_client_kind_name" in msg:
        return f"名称 {data.get('name', '')!r} 在该客户端下已存在"
    return "违反唯一性约束: " + msg.split("\n")[0]


# ====================================================================== render / views
@dataclass
class ClientView:
    client: Client
    frps: Frps
    tunnels: list
    render: RenderResult | None
    render_error: str
    pending: bool
    offline: bool
    last_push: Push | None
    latest_snapshot: Snapshot | None
    # True when the client's applied_hash matches some snapshot this console has published,
    # i.e. it runs an OLDER known version rather than something out-of-band (manual edit).
    applied_is_known_push: bool = False

    @property
    def proxies(self) -> list[dict]:
        return proxies_summary(self.client.last_status_json) if self.client.last_status_json else []

    def state_label(self) -> str:
        return "offline" if self.offline else self.client.state

    # ---- three independent status dimensions -------------------------------
    # conn: online | offline          — is the agent heart-beating?
    # cfg:  synced | dirty | outdated | pending | error — does the client run what the console renders now?
    #       synced   = applied == live render (or == last push while offline)
    #       dirty    = applied == last push, but tunnels/frps were edited since and not pushed
    #       outdated = a newer version was pushed and the agent has not applied it yet (still on
    #                  the previous push) — a normal transient state, clears by itself next poll
    #       pending  = never applied anything yet
    #       error    = applied is neither the live render nor any known push (verify/reload failure,
    #                  manual edit, half-applied) — the next poll retries by itself
    # run:  ok | degraded | down | unknown — is frpc up and is every expected proxy running?
    @property
    def conn_state(self) -> str:
        return "offline" if self.offline else "online"

    @property
    def cfg_state(self) -> str:
        """Config-sync dimension, re-checked against the CURRENT render while the agent is online
        (edits take effect without a push, so the stored verdict alone would go stale)."""
        c = self.client
        if self.offline or c.cfg_state == "error":
            # offline keeps the last known verdict; an agent-reported error (verify/reload failed)
            # is only cleared by the next successful report, never by re-deriving from hashes.
            return c.cfg_state if c.cfg_state in ("synced", "dirty", "outdated", "pending", "error") else "pending"
        if self.render is None:
            return "error"
        if c.applied_hash == self.render.sha256:
            return "dirty" if c.desired_hash and c.desired_hash != self.render.sha256 else "synced"
        if not c.applied_hash and not c.desired_hash:
            return "pending"
        if c.desired_hash and c.applied_hash == c.desired_hash:
            return "dirty"
        if c.applied_hash and c.applied_hash != c.desired_hash and self.applied_is_known_push:
            # applied an older push, console has a newer one: just waiting for the next poll
            return "outdated"
        # applied is neither the live render nor any known push: verify/reload error or manual edit
        return "error"

    @property
    def run_state(self) -> str:
        c = self.client
        if self.offline:
            return c.run_state if c.run_state in ("ok", "degraded", "down") else "unknown"
        if c.run_state in ("ok", "degraded", "down"):
            return c.run_state
        return "unknown"

    def status_dims(self) -> dict[str, str]:
        return {"conn": self.conn_state, "cfg": self.cfg_state, "run": self.run_state}

    @property
    def cfg_detail(self) -> str:
        c = self.client
        if self.cfg_state == "synced":
            return ""
        if self.cfg_state == "dirty":
            return "隧道/服务端有改动，尚未下发（点「下发配置」存快照并校验）"
        if self.cfg_state == "outdated":
            return "已下发新版本，等待客户端拉取应用（下个轮询周期自动完成）"
        if self.cfg_state == "pending":
            return "等待 agent 首次拉取配置"
        return c.state_detail or "配置与期望不一致"

    @property
    def run_detail(self) -> str:
        if self.run_state == "ok":
            return ""
        if self.run_state == "degraded":
            return self.client.state_detail if "代理未运行" in self.client.state_detail else "部分代理未运行"
        if self.run_state == "down":
            return "frpc 进程未运行"
        return "暂无运行数据"


def _basis_snapshot(db, c: Client, latest: Snapshot | None) -> Snapshot | None:
    """Snapshot whose cold section the client's frpc is actually running.

    The restart decision compares cold sections against the config that is RUNNING
    (running_hash → applied_hash), never the latest snapshot: a reload does not pick up
    cold changes, and a second publish while the client is offline must not lose the
    restart requirement just because the (never applied) previous snapshot already
    carried the new cold values."""
    for h in (c.running_hash, c.applied_hash):
        if not h:
            continue
        snap = db.scalar(
            select(Snapshot)
            .where(Snapshot.client_id == c.id, Snapshot.sha256 == h)
            .order_by(Snapshot.id.desc())
            .limit(1)
        )
        if snap:
            return snap
    return latest


def client_view(settings: Settings, id_or_name) -> ClientView:
    with session_scope() as s:
        c = _get_client(s, id_or_name)
        frps = s.get(Frps, c.frps_id)
        tunnels = list(c.tunnels)
        last_push = s.scalar(select(Push).where(Push.client_id == c.id).order_by(Push.id.desc()).limit(1))
        latest = s.scalar(select(Snapshot).where(Snapshot.client_id == c.id).order_by(Snapshot.id.desc()).limit(1))
        basis = _basis_snapshot(s, c, latest)
        rr, err = None, ""
        try:
            rr = render(c, frps, tunnels, prev_cold_hash=basis.cold_hash if basis else None)
        except RenderError as e:
            err = str(e)
        pending = bool(rr and rr.sha256 != c.desired_hash)
        offline = is_offline(c, settings)
        applied_known = bool(c.applied_hash) and s.scalar(
            select(func.count(Snapshot.id)).where(Snapshot.client_id == c.id, Snapshot.sha256 == c.applied_hash)
        ) > 0
        return ClientView(c, frps, tunnels, rr, err, pending, offline, last_push, latest, applied_known)


def all_client_views(settings: Settings) -> list[ClientView]:
    out = []
    for c in client_list():
        try:
            out.append(client_view(settings, c.id))
        except ServiceError:
            pass
    return out


def is_offline(c: Client, settings: Settings) -> bool:
    if c.last_seen is None:
        return True
    return (utcnow() - c.last_seen).total_seconds() > settings.offline_after


def state_counts(settings: Settings) -> dict[str, int]:
    """Legacy roll-up counts (ok/pending/drift/failed/offline) — kept for /api/v1/metrics."""
    counts = {"ok": 0, "pending": 0, "drift": 0, "failed": 0, "offline": 0}
    for c in client_list():
        if is_offline(c, settings):
            counts["offline"] += 1
        else:
            counts[c.state if c.state in counts else "failed"] += 1
    return counts


DIM_COUNTS = {
    "conn": ("online", "offline"),
    "cfg": ("synced", "dirty", "pending", "error"),
    "run": ("ok", "degraded", "down", "unknown"),
}


def dim_counts(settings: Settings) -> dict[str, dict[str, int]]:
    """Per-dimension client counts for GET /api/v1/metrics: {conn: {...}, cfg: {...}, run: {...}}."""
    out = {d: {k: 0 for k in keys} for d, keys in DIM_COUNTS.items()}
    for v in all_client_views(settings):
        for d, s in v.status_dims().items():
            out[d][s] = out[d].get(s, 0) + 1
    return out


def render_only(settings: Settings, id_or_name) -> RenderResult:
    v = client_view(settings, id_or_name)
    if v.render is None:
        raise ServiceError(v.render_error or "渲染失败")
    return v.render


# ====================================================================== push / rollback
@dataclass
class PushOutcome:
    push: Push
    snapshot: Snapshot | None
    verify: VerifyResult | None
    config_text: str = ""

    @property
    def ok(self) -> bool:
        return self.push.status == "pending"


def _publish(db, settings: Settings, client: Client, actor: str, note: str) -> PushOutcome:
    """Inside an open transaction: render -> precheck -> verify -> snapshot -> mark desired."""
    frps = db.get(Frps, client.frps_id)
    tunnels = list(client.tunnels)
    latest = db.scalar(select(Snapshot).where(Snapshot.client_id == client.id).order_by(Snapshot.id.desc()).limit(1))
    basis = _basis_snapshot(db, client, latest)

    def fail(err: str, output: str = "") -> PushOutcome:
        p = Push(client_id=client.id, status="failed", verify_ok=False, error=err, verify_output=output, requested_by=actor)
        db.add(p)
        db.flush()
        return PushOutcome(p, None, None)

    errors = precheck_client(client.name, client.frp_version, client.admin_port, client.extra_json) + precheck_tunnels(tunnels)
    if errors:
        return fail("结构性预检失败", "\n".join(f"- {e}" for e in errors))
    try:
        rr = render(client, frps, tunnels, prev_cold_hash=basis.cold_hash if basis else None)
    except RenderError as e:
        return fail("渲染失败", str(e))
    if client.desired_hash == rr.sha256:
        raise ServiceError("配置内容与当前期望一致，无需下发")
    ver = verify_text(settings, client.frp_version, rr.text, client.name)
    if not ver.ok:
        return fail(f"frpc {client.frp_version} 校验失败", ver.output)

    client.rev = (client.rev or 0) + 1
    snap = Snapshot(
        client_id=client.id, rev=client.rev, sha256=rr.sha256, config_text=rr.text, defs_json=json.dumps(rr.defs, ensure_ascii=False),
        cold_hash=rr.cold_hash, restart_required=rr.restart_required, created_by=actor, note=note or "",
    )
    db.add(snap)
    db.flush()
    _write_snapshot_file(settings, client.name, snap.id, rr.text)
    _prune_snapshots(db, settings, client.id)
    client.desired_hash = rr.sha256
    client.state = "pending"
    client.state_detail = "等待客户端拉取"
    # the published version moved; until the agent applies it the client is one push behind.
    # Any client that has already applied something is now OUTDATED; only a client that never
    # applied anything stays "pending"; an agent-reported error is kept until the next report.
    if client.cfg_state == "error":
        pass
    elif client.applied_hash:
        client.cfg_state = "outdated"
    else:
        client.cfg_state = "pending"
    p = Push(client_id=client.id, snapshot_id=snap.id, sha256=rr.sha256, status="pending", verify_ok=True, verify_output=ver.output,
             restart_required=rr.restart_required, requested_by=actor)
    db.add(p)
    db.flush()
    return PushOutcome(p, snap, ver, rr.text)


def _write_snapshot_file(settings: Settings, client_name: str, snap_id: int, text: str) -> None:
    d = settings.snaps_dir / client_name
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{snap_id:06d}.toml"
    try:
        p.write_text(text, encoding="utf-8")
        os.chmod(p, 0o600)
    except OSError:
        pass  # the DB copy is authoritative; the file is a convenience


def _prune_snapshots(db, settings: Settings, client_id: int) -> None:
    """Keep only the newest settings.snapshot_keep snapshots per client (fixed-version
    history for rollback; older ones are dropped together with their files)."""
    stale = list(db.scalars(
        select(Snapshot).where(Snapshot.client_id == client_id).order_by(Snapshot.id.desc()).offset(settings.snapshot_keep)
    ))
    if not stale:
        return
    client = db.get(Client, client_id)
    for row in stale:
        # detach pushes that still point at this snapshot so the FK survives
        db.execute(update(Push).where(Push.snapshot_id == row.id).values(snapshot_id=None))
        db.delete(row)
        if client is not None:
            try:
                (settings.snaps_dir / client.name / f"{row.id:06d}.toml").unlink(missing_ok=True)
            except OSError:
                pass


def push_publish(settings: Settings, actor: str, client_id: int, note: str = "") -> PushOutcome:
    with write_lock, session_scope() as db:
        client = db.get(Client, client_id)
        if client is None:
            raise ServiceError(f"客户端不存在: {client_id}", code=404)
        return _publish(db, settings, client, actor, note)


def rollback(settings: Settings, actor: str, client_id: int, snapshot_id: int, note: str = "") -> PushOutcome:
    """Restore the tunnel definitions of a snapshot and re-publish them as a new rev."""
    with write_lock, session_scope() as db:
        client = db.get(Client, client_id)
        if client is None:
            raise ServiceError(f"客户端不存在: {client_id}", code=404)
        snap = db.get(Snapshot, snapshot_id)
        if snap is None or snap.client_id != client.id:
            raise ServiceError(f"快照不存在或不属于该客户端: {snapshot_id}", code=404)
        defs = json.loads(snap.defs_json)
        before = [tunnel_to_def(t) for t in client.tunnels]
        for t in list(client.tunnels):
            db.delete(t)
        db.flush()
        try:
            for d in defs:
                db.add(Tunnel(client_id=client.id, frps_id=client.frps_id, **{k: v for k, v in d.items() if k in TUNNEL_FIELDS}, rev=1))
            db.flush()
            db.expire(client, ["tunnels"])  # the collection still caches the deleted rows
            client.tunnels  # reload before render/publish
        except IntegrityError as e:
            raise ServiceError("回滚失败：快照中的隧道与当前 frps 上其他隧道冲突（" + _integrity_message(e, {}) + "）")
        return _publish(db, settings, client, actor, note or f"回滚到快照 #{snap.id}（rev {snap.rev}）")


def import_tunnels(settings: Settings, actor: str, client_id: int, items: list[dict]) -> int:
    """Replace the client's whole tunnel set with `items` (same fields as tunnel_create)
    and publish in one go. Returns the number of tunnels imported."""
    rows_data = []
    for it in items:
        if not isinstance(it, dict) or not it.get("name") or not it.get("type"):
            raise ServiceError("每条隧道至少需要 name 与 type")
        d = _coerce_tunnel(it)
        d.setdefault("kind", "proxy")
        d.setdefault("enabled", True)
        rows_data.append(d)
    rows = [Tunnel(client_id=client_id, frps_id=0, **d) for d in rows_data]
    errors = precheck_tunnels([tunnel_to_def(r) for r in rows])
    if errors:
        raise ServiceError("隧道字段有误", detail="; ".join(errors))
    with write_lock, session_scope() as db:
        client = db.get(Client, client_id)
        if client is None:
            raise ServiceError(f"客户端不存在: {client_id}", code=404)
        for t in list(client.tunnels):
            db.delete(t)
        db.flush()
        try:
            for r in rows:
                r.frps_id = client.frps_id
                db.add(r)
            db.flush()
            db.expire(client, ["tunnels"])  # the collection still caches the deleted rows
            client.tunnels  # reload before render/publish
        except IntegrityError as e:
            raise ServiceError("导入失败：隧道冲突（" + _integrity_message(e, {}) + "）")
        try:
            _publish(db, settings, client, actor, f"导入 {len(rows)} 条隧道")
        except ServiceError as e:
            if "无需下发" not in e.message:
                raise
        return len(rows)


def verify_desired(settings: Settings, actor: str, client_id: int) -> VerifyResult:
    """Dry-run: render the current definitions and verify without touching desired state."""
    v = client_view(settings, client_id)
    if v.render is None:
        raise ServiceError(v.render_error)
    return verify_text(settings, v.client.frp_version, v.render.text, v.client.name)


def push_list(client_id: int | None = None, limit: int = 100) -> list[Push]:
    with session_scope() as s:
        q = select(Push).order_by(Push.id.desc()).limit(limit)
        if client_id is not None:
            q = q.where(Push.client_id == client_id)
        return list(s.scalars(q))


def push_get(push_id: int) -> Push:
    with session_scope() as s:
        row = s.get(Push, push_id)
        if row is None:
            raise ServiceError(f"变更不存在: {push_id}", code=404)
        return row


def snapshot_list(client_id: int | None = None, limit: int = 200) -> list[Snapshot]:
    with session_scope() as s:
        q = select(Snapshot).order_by(Snapshot.id.desc()).limit(limit)
        if client_id is not None:
            q = q.where(Snapshot.client_id == client_id)
        return list(s.scalars(q))


def snapshot_get(snapshot_id: int) -> Snapshot:
    with session_scope() as s:
        row = s.get(Snapshot, snapshot_id)
        if row is None:
            raise ServiceError(f"快照不存在: {snapshot_id}", code=404)
        return row


def previous_snapshot(snapshot: Snapshot) -> Snapshot | None:
    with session_scope() as s:
        return s.scalar(select(Snapshot).where(Snapshot.client_id == snapshot.client_id, Snapshot.id < snapshot.id).order_by(Snapshot.id.desc()).limit(1))


def acks_for(client_id: int, limit: int = 20) -> list[Ack]:
    with session_scope() as s:
        return list(s.scalars(select(Ack).where(Ack.client_id == client_id).order_by(Ack.id.desc()).limit(limit)))


# ====================================================================== agent
def agent_info(client: Client, frps: Frps) -> str:
    """env-file formatted bootstrap facts for the client installer."""
    kv = {
        "CLIENT_NAME": client.name,
        "FRP_VERSION": client.frp_version,
        "FRP_OS_ARCH": client.os_arch,
        "FRPS_NAME": frps.name,
        "ADMIN_PORT": str(client.admin_port),
        "ADMIN_USER": client.admin_user,
        "ADMIN_PASSWORD": client.admin_password,
        "PULL_INTERVAL": "30",
    }
    return "".join(f"{k}={v}\n" for k, v in kv.items())


def ingest_report(
    settings: Settings,
    client_id: int,
    *,
    applied_hash: str,
    prev_hash: str,
    changed: bool,
    verify_ok: int | None,
    reload_ok: int | None,
    frpc_running: bool,
    error: str,
    status_json: str,
    frpc_version: str,
    repaired: bool,
    running_hash: str = "",
) -> None:
    with write_lock, session_scope() as db:
        c = db.get(Client, client_id)
        if c is None:
            return
        now = utcnow()
        last_applied = c.applied_hash or ""
        c.last_seen = now
        c.applied_hash = applied_hash or None
        if running_hash:
            c.running_hash = running_hash
        c.agent_version = frpc_version or ""
        if status_json:
            c.last_status_json = status_json

        latest_push = db.scalar(select(Push).where(Push.client_id == c.id).order_by(Push.id.desc()).limit(1))
        db.add(Ack(client_id=c.id, push_id=latest_push.id if latest_push else None, applied_hash=applied_hash or "", changed=changed,
                   verify_ok=verify_ok, reload_ok=reload_ok, frpc_running=frpc_running, error=error or "", status_json=status_json or ""))

        # state resolution. The agent pulls the LIVE render (edits/frps changes take effect without a
        # push), so "in sync" means it runs what the console renders now — not only the last push.
        live_sha = _live_sha(db, c)
        applied = applied_hash or ""
        in_sync = bool(live_sha) and applied == live_sha
        snap = db.get(Snapshot, latest_push.snapshot_id) if latest_push and latest_push.snapshot_id else None
        bad = proxies_not_running(status_json, snap) if status_json else []
        detail = ""

        # ---- config-sync dimension (independent of frpc health) -----------------------------
        if error:
            cfg = "error"
            detail = error
        elif in_sync:
            cfg = "dirty" if (c.desired_hash and c.desired_hash != live_sha) else "synced"
        elif not c.desired_hash:
            cfg = "pending"
            detail = "等待控制台首次下发"
        elif applied == c.desired_hash:
            cfg = "dirty"                      # runs the last push, console renders something newer
            detail = "有改动尚未下发"
        elif applied and db.scalar(
            select(func.count(Snapshot.id)).where(Snapshot.client_id == c.id, Snapshot.sha256 == applied)
        ) > 0:
            cfg = "outdated"                   # runs an OLDER published version; a newer push is waiting
            detail = "已下发新版本，等待客户端拉取应用"
        else:
            cfg = "error"                      # neither live render nor any known push: manual edit / half applied
            detail = f"客户端已应用 {applied[:12] or '空'} ≠ 期望 {c.desired_hash[:12]}（将在下个周期自动重试）"

        # ---- runtime dimension (independent of config sync) ---------------------------------
        if not frpc_running:
            run = "down"
        elif status_json:
            run = "degraded" if bad else "ok"
        else:
            run = "unknown"

        # ---- legacy roll-up kept for the JSON API / old callers ------------------------------
        if error:
            state = "failed"
        elif cfg in ("pending", "outdated"):
            state = "pending"
        elif cfg == "error":
            state = "drift"
        elif run == "down":
            state, detail = "failed", "frpc 进程未运行"
        elif run == "degraded":
            state, detail = "drift", "代理未运行: " + ", ".join(bad)
        else:
            state, detail = "ok", ""

        if frpc_version and frpc_version != c.frp_version:
            detail = (detail + "；" if detail else "") + f"frpc 版本 {frpc_version} ≠ 期望 {c.frp_version}"

        if latest_push and latest_push.status == "pending":
            if error:
                latest_push.status = "failed"
                latest_push.error = error
            elif applied == c.desired_hash and not bad_if_any(state):
                latest_push.status = "applied"
                latest_push.applied_at = now

        # out-of-band modification and report failures were previously audited here;
        # audit trail removed — state_detail already carries the error surface.
        c.state = state
        c.cfg_state = cfg
        c.run_state = run
        c.state_detail = detail
        db.flush()

        # prune acks
        ids = [r for r in db.scalars(select(Ack.id).where(Ack.client_id == c.id).order_by(Ack.id.desc()).offset(settings.ack_keep))]
        if ids:
            db.execute(delete(Ack).where(Ack.id.in_(ids)))


def _live_sha(db, c: Client) -> str:
    """sha256 of what /desired serves right now ('' when it does not render)."""
    try:
        return render(c, db.get(Frps, c.frps_id), list(c.tunnels)).sha256
    except RenderError:
        return ""


def bad_if_any(state: str) -> bool:
    return state == "drift"


def expected_proxies(snapshot: Snapshot | None) -> list[tuple[str, str]]:
    if snapshot is None:
        return []
    out = []
    for d in json.loads(snapshot.defs_json):
        if d.get("kind", "proxy") == "proxy" and d.get("enabled", True):
            out.append((d["type"], d["name"]))
    return out


def proxies_summary(status_json: str) -> list[dict]:
    """Flatten frpc /api/status ({"tcp":[{...}],...}) into a list sorted by type/name."""
    try:
        data = json.loads(status_json or "{}")
    except json.JSONDecodeError:
        return []
    rows = []
    if isinstance(data, dict):
        for typ, items in data.items():
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict):
                        rows.append({
                            "type": it.get("type", typ), "name": it.get("name", ""), "status": it.get("status", ""),
                            "err": it.get("err", ""), "local_addr": it.get("local_addr", ""), "remote_addr": it.get("remote_addr", ""),
                        })
    elif isinstance(data, list):  # very old frp versions
        for it in data:
            if isinstance(it, dict):
                rows.append({"type": it.get("type", ""), "name": it.get("name", ""), "status": it.get("status", ""), "err": it.get("err", "")})
    rows.sort(key=lambda r: (r["type"], r["name"]))
    return rows


def proxies_not_running(status_json: str, snapshot: Snapshot | None) -> list[str]:
    expected = expected_proxies(snapshot)
    if not expected:
        return []
    actual = {(p["type"], p["name"]): p for p in proxies_summary(status_json)}
    bad = []
    for typ, name in expected:
        p = actual.get((typ, name))
        if p is None:
            bad.append(f"{name}({typ}: 无状态)")
        elif p["status"] != "running":
            bad.append(f"{name}({p['status']}{': ' + p['err'] if p.get('err') else ''})")
    return bad


# ====================================================================== account
def user_set_password(actor: str, user_id: int, password: str, *, current_password: str | None = None,
                      keep_session_token: str | None = None) -> str:
    """Change the admin password. The current password must be given (None = privileged
    path: CLI `passwd` / initial setup, which already implies shell access). Every other
    session of the user is destroyed afterwards so a hijacked cookie dies with the change;
    the caller's own session (keep_session_token) stays valid."""
    if len(password) < 8:
        raise ServiceError("密码至少 8 位", code=400)
    with write_lock, session_scope() as db:
        row = db.get(User, user_id)
        if row is None:
            raise ServiceError("用户不存在", code=404)
        if current_password is not None and not hash_password_ok(current_password, row.password_hash):
            from .auth import audit

            audit("password_change_denied", user=row.username, actor=actor)
            raise ServiceError("当前密码不正确", code=403)
        row.password_hash = hash_password(password)
        row.must_change_pwd = False
        keep = hash_token(keep_session_token) if keep_session_token else None
        for sess in db.scalars(select(DbSession).where(DbSession.user_id == row.id)):
            if sess.id != keep:
                db.delete(sess)
        db.flush()
        from .auth import audit

        audit("password_changed", user=row.username, actor=actor)
        return password


def user_authenticate(username: str, password: str) -> User | None:
    with write_lock, session_scope() as s:
        row = s.scalar(select(User).where(User.username == username))
        if row is None or row.disabled or not hash_password_ok(password, row.password_hash):
            return None
        from .auth import password_needs_rehash

        if password_needs_rehash(row.password_hash):
            row.password_hash = hash_password(password)  # silent upgrade to the current scrypt cost
        row.last_login = utcnow()
        return row


def hash_password_ok(password: str, stored: str) -> bool:
    from .auth import verify_password

    return verify_password(password, stored)


# ====================================================================== doctor
def doctor(settings: Settings) -> list[tuple[str, str, str]]:
    """[(level, check, message)] — level in ok|warn|error."""
    out: list[tuple[str, str, str]] = []
    try:
        from .db import init_db, init_engine

        init_engine(settings.db_path)
        init_db()
        out.append(("ok", "database", str(settings.db_path)))
    except Exception as e:  # noqa: BLE001
        out.append(("error", "database", str(e)))
        return out
    for d in (settings.data_dir, settings.bin_dir, settings.snaps_dir, settings.staging_dir):
        ok = d.is_dir() and os.access(d, os.W_OK)
        out.append(("ok" if ok else "error", "directory", str(d)))
    from .frpbin import FrpError, installed_versions, server_platform

    try:
        os_, arch = server_platform()
        out.append(("ok", "platform", f"{os_}_{arch}"))
    except FrpError as e:
        out.append(("error", "platform", str(e)))
    import socket

    for f in frps_list():
        try:
            conn = socket.create_connection((f.addr, f.port), timeout=3)
            conn.close()
            out.append(("ok", f"frps {f.name}", f"{f.addr}:{f.port} 可达"))
        except OSError as e:
            out.append(("error", f"frps {f.name}", f"{f.addr}:{f.port} 不可达（{e}）"))
    have = installed_versions(settings)
    need: dict[str, list[str]] = {}
    for c in client_list():
        need.setdefault(c.frp_version, []).append(c.name)
    for ver, names in sorted(need.items()):
        if ver in have:
            out.append(("ok", f"frp {ver}", f"frpc {have[ver]} ({len(names)} 个客户端)"))
        else:
            out.append(("error", f"frp {ver}", f"缺少二进制，影响客户端: {', '.join(names)}；执行 frp-plane frp fetch --version {ver}"))
    for c in client_list():
        try:
            v = client_view(settings, c.id)
            if v.render_error:
                out.append(("error", f"render {c.name}", v.render_error))
        except ServiceError as e:
            out.append(("error", f"render {c.name}", e.message))
    return out


def client_count() -> int:
    with session_scope() as s:
        return int(s.scalar(select(func.count(Client.id))) or 0)


def tunnel_get(tunnel_id: int) -> Tunnel:
    with session_scope() as s:
        row = s.get(Tunnel, int(tunnel_id))
        if row is None:
            raise ServiceError(f"隧道不存在: {tunnel_id}", code=404)
        return row


# ====================================================================== frp release mgmt
def frp_fetch(version: str, settings: Settings, os_: str | None = None, arch: str | None = None):
    """Download one frp release into the console cache. Returns the extract dir / archive path."""
    from .frpbin import FrpError, fetch

    try:
        return fetch(settings, version, os_, arch)
    except FrpError as e:
        raise ServiceError(str(e), code=400) from e


def frp_import(path, settings: Settings):
    """Offline import of a frp release archive file."""
    from .frpbin import FrpError, import_archive

    try:
        return import_archive(settings, Path(path))
    except FrpError as e:
        raise ServiceError(str(e), code=400) from e


def frp_list(settings: Settings) -> list[dict]:
    from .frpbin import list_cached

    return list_cached(settings)


# ====================================================================== tunnel endpoints
# Where the outside world reaches a tunnel. Host resolution order:
#   frps.public_addr (explicit) -> frps.addr (when public) -> console URL host (when public)
#   -> this machine's public IP (queried over HTTPS once, cached 10 min).
# Plaintext HTTP lookup is deliberately not used: a path attacker could feed a wrong IP.
_PUBLIC_IP_SERVICES = ("https://api.ip.sb/ip", "https://ifconfig.me/ip", "https://myip.ipip.net")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_public_ip_cache: tuple[float, str] = (0.0, "")


def _is_public_host(host: str | None) -> bool:
    """A domain is taken as public; an IP must not be loopback/private/link-local/reserved."""
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (ip.is_private or ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_reserved or ip.is_multicast)


def detect_public_ip(timeout: float = 3.0) -> str:
    """Public IPv4 of this machine as seen from the internet ('' when unreachable). Cached 10 min."""
    global _public_ip_cache
    ts, ip = _public_ip_cache
    if ip and time.time() - ts < 600:
        return ip
    if time.time() - ts < 300 and ts:  # a failed lookup is not retried for 5 min (keeps pages fast offline)
        return ip
    import httpx

    for url in _PUBLIC_IP_SERVICES:
        try:
            r = httpx.get(url, timeout=timeout, headers={"User-Agent": "frp-plane"})
            m = _IPV4_RE.search(r.text)
            if r.status_code == 200 and m and _is_public_host(m.group(0)):
                _public_ip_cache = (time.time(), m.group(0))
                return m.group(0)
        except Exception:  # noqa: BLE001 - any network error -> try the next service
            continue
    _public_ip_cache = (time.time(), "")
    return ""


def console_base(settings: Settings, request) -> str:
    """Base URL the client install one-liner points at. external_url wins, except when the console
    runs TLS and external_url is http:// (that would hand the token to the network in plaintext)."""
    base = settings.external_url
    if settings.is_tls and not base.startswith("https://"):
        base = ""
    if not base:
        base = str(request.base_url).rstrip("/")
        if settings.is_tls and request.url.scheme == "http":  # TLS terminated by a reverse proxy in front
            base = "https://" + request.headers.get("host", "")
    return base


def resolve_public_host(frps: Frps, settings: Settings | None = None) -> str:
    """Host (IP or domain) the outside world uses to reach this frps."""
    if frps.public_addr:
        return frps.public_addr
    if _is_public_host(frps.addr):
        return frps.addr
    if settings is None:
        settings = load_settings()
    if settings.external_url:
        from urllib.parse import urlparse

        host = urlparse(settings.external_url).hostname or ""
        if _is_public_host(host):
            return host
    return detect_public_ip() or frps.addr or ""


def _with_port(scheme: str, host: str, port: int) -> str:
    return f"{scheme}://{host}" if not port or port == {"http": 80, "https": 443}[scheme] else f"{scheme}://{host}:{port}"


def tunnel_endpoint(frps: Frps, t: Tunnel, settings: Settings | None = None) -> str:
    """Copy-paste address of a tunnel as seen from where it is consumed. '' when there is none
    (stcp/sudp/xtcp proxies need a visitor; http with only a subdomain needs frps' subDomainHost)."""
    if t.kind == "visitor":
        return f"{t.bind_addr or '127.0.0.1'}:{t.bind_port}" if t.bind_port else ""
    if t.type in ("tcp", "udp"):
        return f"{resolve_public_host(frps, settings)}:{t.remote_port}" if t.remote_port else ""
    if t.type in ("http", "https", "tcpmux"):
        domain = (t.custom_domains or "").split(",")[0].strip()
        if not domain:
            return ""
        if t.type == "http":
            return _with_port("http", domain, frps.vhost_http_port)
        if t.type == "https":
            return _with_port("https", domain, frps.vhost_https_port)
        return domain
    return ""
