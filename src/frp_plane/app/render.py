"""Deterministic frpc.toml rendering.

The whole file is built as a Python structure and serialised with tomli-w, so the
output is always syntactically valid TOML and byte-identical for identical input
(that is what makes the sha256 a safe change detector). ``frpc verify`` remains the
only authority on *semantic* validity — nothing here tries to re-implement frp rules.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from . import tomlout
from .models import Client, Frps, PROXY_TYPES, Tunnel, VISITOR_TYPES

HEADER = (
    "# frpc configuration rendered by frp-plane\n"
    "# client: {client}   frps: {frps}   frp: {version}\n"
    "# DO NOT EDIT BY HAND - the agent re-applies the desired config within a minute.\n"
)


class RenderError(ValueError):
    pass


@dataclass
class RenderResult:
    text: str
    sha256: str
    cold_hash: str
    doc: dict[str, Any]
    defs: list[dict[str, Any]]
    restart_required: bool = False


# ------------------------------------------------------------------ helpers
_IDENT = re.compile(r"^[A-Za-z0-9_]+$")
DOTTED_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")

# Nested whitelist for client-level (cold) overrides.
CLIENT_EXTRA_WHITELIST: dict[str, Any] = {
    "transport": "*",  # any transport.* key
    "metadatas": "*",
    "featureGates": "*",
    "dnsServer": "leaf",
    "auth": {"additionalScopes": "leaf", "heartBeatTimeout": "leaf"},
    "log": {"level": "leaf", "maxDays": "leaf", "disablePrintColor": "leaf"},
}

# Flat dotted-key whitelist for tunnel-level extras.
TUNNEL_EXTRA_KEYS = {
    "transport.useEncryption",
    "transport.useCompression",
    "transport.bandwidthLimit",
    "transport.bandwidthLimitMode",
    "transport.proxyProtocolVersion",
    "transport.udpPacketSize",
    "healthCheck.type",
    "healthCheck.timeoutSeconds",
    "healthCheck.maxFailed",
    "healthCheck.path",
    "healthCheck.intervalSeconds",
    "healthCheck.httpHeaders",
    "loadBalancer.group",
    "loadBalancer.groupKey",
}
TUNNEL_EXTRA_PREFIXES = ("metadatas.", "annotations.")
TUNNEL_EXTRA_TABLES = {"plugin", "healthCheck.httpHeaders"}


def _nest(flat: dict[str, Any]) -> dict[str, Any]:
    """{"a.b": 1} -> {"a": {"b": 1}}; rejects conflicting keys."""
    out: dict[str, Any] = {}
    for key, value in flat.items():
        if not isinstance(key, str) or not key:
            raise RenderError(f"非法键名: {key!r}")
        parts = key.split(".")
        if not all(_IDENT.match(p) for p in parts):
            raise RenderError(f"非法键名: {key!r}")
        cur = out
        for p in parts[:-1]:
            nxt = cur.get(p)
            if nxt is None:
                nxt = cur[p] = {}
            elif not isinstance(nxt, dict):
                raise RenderError(f"键 {key!r} 与标量键冲突")
            cur = nxt
        leaf = parts[-1]
        if leaf in cur and isinstance(cur[leaf], dict):
            raise RenderError(f"键 {key!r} 与表键冲突")
        cur[leaf] = value
    return out


def _check_client_whitelist(nested: dict[str, Any]) -> None:
    for k, v in nested.items():
        rule = CLIENT_EXTRA_WHITELIST.get(k)
        if rule is None:
            allowed = sorted(CLIENT_EXTRA_WHITELIST)
            raise RenderError(
                f"客户端扩展字段 {k!r} 不在白名单内（允许: {', '.join(allowed)}；"
                "serverAddr/auth.token/webServer 等受管字段不可覆盖）"
            )
        if rule == "*":
            if not isinstance(v, dict):
                raise RenderError(f"字段 {k} 必须是表")
            continue
        if rule == "leaf":
            if isinstance(v, dict):
                raise RenderError(f"字段 {k} 必须是标量")
            continue
        if not isinstance(v, dict):
            raise RenderError(f"字段 {k} 必须是表")
        for kk in v:
            if kk not in rule:
                raise RenderError(f"字段 {k}.{kk} 不在白名单内（允许: {', '.join(sorted(rule))}）")



def _check_tunnel_extra(flat: dict[str, Any]) -> None:
    for key, value in flat.items():
        if key in TUNNEL_EXTRA_TABLES:
            if not isinstance(value, dict):
                raise RenderError(f"扩展字段 {key!r} 必须是对象")
            continue
        if key in TUNNEL_EXTRA_KEYS or key.startswith(TUNNEL_EXTRA_PREFIXES):
            if isinstance(value, (dict, list)):
                raise RenderError(f"扩展字段 {key!r} 必须是标量")
            continue
        raise RenderError(
            f"扩展字段 {key!r} 不在白名单内（允许 transport.* / healthCheck.* / loadBalancer.* / "
            "metadatas.* / annotations.*，以及 plugin 对象）"
        )


def parse_extra_json(raw: str | None, kind: str) -> dict[str, Any]:
    """Parse and whitelist-check an extra_json column ('client' or 'tunnel')."""
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RenderError(f"扩展字段不是合法 JSON: {e}") from e
    if not isinstance(data, dict):
        raise RenderError("扩展字段必须是 JSON 对象")
    if kind == "client":
        nested = _nest(data)
        _check_client_whitelist(nested)
        return data
    _check_tunnel_extra(data)
    return data


def _int_or_none(v: Any) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _domains(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = [s.strip() for s in raw.replace("\n", ",").split(",")]
    if isinstance(data, str):
        data = [data]
    return [str(s).strip() for s in data if str(s).strip()]


# ------------------------------------------------------------------ tunnels
def tunnel_to_def(t: Tunnel) -> dict[str, Any]:
    """Row -> plain dict used for snapshots (rollback re-imports this shape)."""
    return {
        "name": t.name,
        "kind": t.kind or "proxy",
        "type": t.type,
        "local_ip": t.local_ip or "127.0.0.1",
        "local_port": t.local_port,
        "remote_port": t.remote_port,
        "custom_domains": t.custom_domains or "",
        "subdomain": t.subdomain or "",
        "secret_key": t.secret_key or "",
        "server_name": t.server_name or "",
        "bind_addr": t.bind_addr or "127.0.0.1",
        "bind_port": t.bind_port,
        "enabled": True if t.enabled is None else bool(t.enabled),
        "extra_json": t.extra_json or "{}",
        "notes": t.notes or "",
    }


def tunnel_section(d: dict[str, Any]) -> dict[str, Any]:
    """Tunnel def -> frp proxy/visitor section."""
    extra = parse_extra_json(d.get("extra_json"), "tunnel")
    nested = _nest({k: v for k, v in extra.items() if k not in TUNNEL_EXTRA_TABLES})
    nested.update({k: v for k, v in extra.items() if k in TUNNEL_EXTRA_TABLES})

    typ = d["type"]
    sec: dict[str, Any] = {"name": d["name"], "type": typ}
    if d.get("kind", "proxy") == "visitor":
        sec["serverName"] = d.get("server_name") or ""
        if d.get("secret_key"):
            sec["secretKey"] = d["secret_key"]
        sec["bindAddr"] = d.get("bind_addr") or "127.0.0.1"
        sec["bindPort"] = _int_or_none(d.get("bind_port"))
        sec.update(nested)
        return sec

    sec["localIP"] = d.get("local_ip") or "127.0.0.1"
    lp = _int_or_none(d.get("local_port"))
    if lp is not None:
        sec["localPort"] = lp
    rp = _int_or_none(d.get("remote_port"))
    if rp is not None:
        sec["remotePort"] = rp
    if typ in ("http", "https", "tcpmux"):
        doms = _domains(d.get("custom_domains"))
        if doms:
            sec["customDomains"] = doms
        if d.get("subdomain"):
            sec["subdomain"] = d["subdomain"]
    if typ == "tcpmux":
        sec["multiplexer"] = "http"
    if typ in ("stcp", "sudp", "xtcp") and d.get("secret_key"):
        sec["secretKey"] = d["secret_key"]
    sec.update(nested)
    return sec


def cold_section(client: Client, frps: Frps) -> dict[str, Any]:
    """Everything that is *not* a proxy/visitor; changing it needs a frpc restart."""
    doc: dict[str, Any] = {
        "serverAddr": frps.addr,
        "serverPort": frps.port,
        "user": client.name,
        "loginFailExit": False,
        "auth": {"method": "token", "token": frps.token},
        "log": {"to": "console", "level": "info"},
        # Send the standard TLS ClientHello directly (do not send the frp custom first byte 0x17),
        # to avoid DPI on the link recognizing the frp fingerprint and issuing an RST; users can override via client extended fields.
        "transport": {"tls": {"disableCustomTLSFirstByte": True}},
        "webServer": {
            "addr": "127.0.0.1",
            "port": client.admin_port,
            "user": client.admin_user,
            "password": client.admin_password,
        },
    }
    extra = parse_extra_json(client.extra_json, "client")
    if extra:
        _deep_merge(doc, _nest(extra))
    return doc


def _deep_merge(dst: dict[str, Any], src: dict[str, Any]) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _deep_merge(dst[k], v)
        else:
            dst[k] = v


def cold_hash(cold: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(cold, sort_keys=True).encode()).hexdigest()


def render(client: Client, frps: Frps, tunnels: list[Tunnel], prev_cold_hash: str | None = None) -> RenderResult:
    # Disabled tunnels must NOT reach the applied config: frp silently ignores the
    # unknown `enabled` key, so a disabled proxy would still be registered. Excluding
    # it here (and letting the agent reload) is the only correct representation.
    defs = [tunnel_to_def(t) for t in sorted(tunnels, key=lambda t: (t.kind or "proxy", t.name)) if t.enabled]
    proxies = [tunnel_section(d) for d in defs if d["kind"] == "proxy"]
    visitors = [tunnel_section(d) for d in defs if d["kind"] == "visitor"]
    cold = cold_section(client, frps)

    arrays: list[tuple[str, list[dict[str, Any]]]] = []
    if proxies:
        arrays.append(("proxies", proxies))
    if visitors:
        arrays.append(("visitors", visitors))
    doc: dict[str, Any] = {**cold}
    for arr_name, sections in arrays:
        doc[arr_name] = sections

    body = tomlout.dump_document(cold, arrays)
    text = HEADER.format(client=client.name, frps=frps.name, version=client.frp_version) + "\n" + body
    ch = cold_hash(cold)
    return RenderResult(
        text=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        cold_hash=ch,
        doc=doc,
        defs=defs,
        restart_required=bool(prev_cold_hash and prev_cold_hash != ch),
    )


__all__ = [
    "RenderError",
    "RenderResult",
    "render",
    "cold_hash",
    "tunnel_to_def",
    "tunnel_section",
    "parse_extra_json",
    "PROXY_TYPES",
    "VISITOR_TYPES",
]
