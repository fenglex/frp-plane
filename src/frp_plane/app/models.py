"""SQLAlchemy models. One row per table is described in design doc chapter 6."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Frps(Base):
    __tablename__ = "frps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    addr: Mapped[str] = mapped_column(Text, nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False, default=8443)
    # frps auth.token. Recoverable by design (it must be rendered into client configs);
    # never returned by any read API or page — write-only in the UI.
    token: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # frps server version (e.g. "0.72.1"), shown in the page footer.
    version: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Public host the outside world should use to reach this frps (IP or domain).
    # Empty = derive it: frps.addr when it is public, else the public IP of this host.
    public_addr: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    # frps vhostHTTPPort / vhostHTTPSPort (0 = standard 80 / 443); only used to print http(s) endpoints.
    vhost_http_port: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    vhost_https_port: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    clients: Mapped[list["Client"]] = relationship(back_populates="frps")


class Client(Base):
    __tablename__ = "client"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    frps_id: Mapped[int] = mapped_column(ForeignKey("frps.id"), nullable=False)
    grp: Mapped[str] = mapped_column(Text, nullable=False, default="default")
    frp_version: Mapped[str] = mapped_column(Text, nullable=False)
    os_arch: Mapped[str] = mapped_column(Text, nullable=False, default="linux_amd64")
    admin_port: Mapped[int] = mapped_column(Integer, nullable=False, default=7400)
    admin_user: Mapped[str] = mapped_column(Text, nullable=False, default="frpadmin")
    # Local frpc admin API password. Recoverable (rendered into [webServer]); write-only in UI.
    admin_password: Mapped[str] = mapped_column(Text, nullable=False)
    # Console-side pull token: only the hash is stored.
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    token_hint: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Optional cold-config overrides rendered into the top-level section (whitelisted keys).
    extra_json: Mapped[Text] = mapped_column(Text, nullable=False, default="{}")
    desired_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    applied_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    running_hash: Mapped[str] = mapped_column(Text, nullable=False, default="")
    last_seen: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Three independent status dimensions (see status_dims()). `state` is the legacy roll-up
    # (ok/pending/drift/failed/offline) kept for the JSON API and old callers; cfg/run are the
    # split-out config-sync and runtime dimensions.
    state: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    cfg_state: Mapped[str] = mapped_column(Text, nullable=False, default="pending", server_default="pending")
    run_state: Mapped[str] = mapped_column(Text, nullable=False, default="unknown", server_default="unknown")
    state_detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    last_status_json: Mapped[str] = mapped_column(Text, nullable=False, default="")
    agent_version: Mapped[str] = mapped_column(Text, nullable=False, default="")
    rev: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    frps: Mapped[Frps] = relationship(back_populates="clients")
    tunnels: Mapped[list["Tunnel"]] = relationship(
        back_populates="client", cascade="all, delete-orphan", order_by="Tunnel.name"
    )


PROXY_TYPES = ("tcp", "udp", "http", "https", "stcp", "sudp", "xtcp", "tcpmux")
VISITOR_TYPES = ("stcp", "sudp", "xtcp")
ALL_TYPES = PROXY_TYPES + VISITOR_TYPES


class Tunnel(Base):
    __tablename__ = "tunnel"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), nullable=False)
    # Denormalised from client.frps_id so remote_port uniqueness can be enforced in SQL.
    frps_id: Mapped[int] = mapped_column(ForeignKey("frps.id"), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False, default="proxy")  # proxy | visitor
    name: Mapped[str] = mapped_column(Text, nullable=False)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    local_ip: Mapped[str] = mapped_column(Text, nullable=False, default="127.0.0.1")
    local_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    remote_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    custom_domains: Mapped[str] = mapped_column(Text, nullable=False, default="")  # JSON list
    subdomain: Mapped[str] = mapped_column(Text, nullable=False, default="")
    secret_key: Mapped[str] = mapped_column(Text, nullable=False, default="")
    server_name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    bind_addr: Mapped[str] = mapped_column(Text, nullable=False, default="127.0.0.1")
    bind_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    extra_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    rev: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    client: Mapped[Client] = relationship(back_populates="tunnels")

    __table_args__ = (
        # Proxy / visitor names only need to be unique within one client because every
        # client renders a distinct `user`, which frps uses as a name prefix.
        UniqueConstraint("client_id", "kind", "name", name="uq_tunnel_client_kind_name"),
        # Remote ports are a shared namespace on each frps: no two enabled tcp/udp proxies
        # of the same type may claim the same port, across all clients.
        Index(
            "uq_tunnel_remote_port",
            "frps_id",
            "type",
            "remote_port",
            unique=True,
            sqlite_where=text("kind = 'proxy' AND type IN ('tcp','udp') AND enabled = 1"),
        ),
        Index("ix_tunnel_frps", "frps_id"),
    )


class Snapshot(Base):
    __tablename__ = "snapshot"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), nullable=False, index=True)
    rev: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    config_text: Mapped[str] = mapped_column(Text, nullable=False)
    # Tunnel definitions the config was rendered from — needed for rollback.
    defs_json: Mapped[str] = mapped_column(Text, nullable=False)
    cold_hash: Mapped[str] = mapped_column(Text, nullable=False, default="")
    restart_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")


class Push(Base):
    """One publish attempt: render -> verify -> snapshot -> mark desired."""

    __tablename__ = "push"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), nullable=False, index=True)
    snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("snapshot.id"), nullable=True)
    sha256: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")  # pending|applied|failed
    verify_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    verify_output: Mapped[str] = mapped_column(Text, nullable=False, default="")
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    restart_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    requested_by: Mapped[str] = mapped_column(Text, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # the version this publish produced (its change note lives on the snapshot); joined so a
    # detached Push from push_list() can still show it
    snapshot: Mapped[Snapshot | None] = relationship(lazy="joined")


class Ack(Base):
    """One report from a client agent."""

    __tablename__ = "ack"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), nullable=False, index=True)
    push_id: Mapped[int | None] = mapped_column(ForeignKey("push.id"), nullable=True)
    applied_hash: Mapped[str] = mapped_column(Text, nullable=False, default="")
    changed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    verify_ok: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 1/0/None
    reload_ok: Mapped[int | None] = mapped_column(Integer, nullable=True)
    frpc_running: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status_json: Mapped[str] = mapped_column(Text, nullable=False, default="")
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class User(Base):
    __tablename__ = "user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False, default="viewer")  # admin|operator|viewer
    must_change_pwd: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_login: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Session(Base):
    __tablename__ = "session"

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # sha256 of cookie token
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), nullable=False)
    csrf: Mapped[str] = mapped_column(Text, nullable=False)
    flash: Mapped[str] = mapped_column(Text, nullable=False, default="")  # "kind|message", one-shot
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_active: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ip: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ua: Mapped[str] = mapped_column(Text, nullable=False, default="")

    user: Mapped[User] = relationship()


SCHEMA_VERSION = 6
