"""Structural pre-check (friendly errors) and the real authority: ``frpc verify``."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .frpbin import FrpBinaryMissing, frpc_for
from .models import PROXY_TYPES, VISITOR_TYPES
from .render import RenderError, parse_extra_json

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}[a-z0-9]$")
TUNNEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class PrecheckError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


@dataclass
class VerifyResult:
    ok: bool
    exit_code: int
    output: str
    binary: str
    version: str


def _port(v, name: str, errors: list[str], required: bool = True) -> None:
    if v is None or v == "":
        if required:
            errors.append(f"{name} 必填")
        return
    try:
        n = int(v)
    except (TypeError, ValueError):
        errors.append(f"{name} 必须是整数")
        return
    if not 1 <= n <= 65535:
        errors.append(f"{name} 必须在 1–65535 之间")


def precheck_client(name: str, frp_version: str, admin_port, extra_json: str | None = "{}") -> list[str]:
    errors: list[str] = []
    if not NAME_RE.match(name or ""):
        errors.append("客户端名称须为 3–32 位小写字母、数字、连字符，且以字母或数字开头结尾")
    if not re.match(r"^\d+\.\d+\.\d+$", frp_version or ""):
        errors.append("frp 版本须形如 0.72.1")
    _port(admin_port, "admin 端口", errors)
    try:
        parse_extra_json(extra_json, "client")
    except RenderError as e:
        errors.append(str(e))
    return errors


def precheck_tunnels(tunnels) -> list[str]:
    """tunnels: iterable of objects with the Tunnel attributes (or dicts from tunnel_to_def)."""
    errors: list[str] = []
    for t in tunnels:
        g = (lambda k: t.get(k)) if isinstance(t, dict) else (lambda k: getattr(t, k))
        label = f"隧道 {g('name')!r}"
        if not TUNNEL_NAME_RE.match(g("name") or ""):
            errors.append(f"{label}: 名称须为 1–64 位字母、数字、下划线、点、连字符")
        kind = g("kind") or "proxy"
        typ = g("type")
        if kind == "visitor":
            if typ not in VISITOR_TYPES:
                errors.append(f"{label}: visitor 类型只能是 {', '.join(VISITOR_TYPES)}")
            if not g("server_name"):
                errors.append(f"{label}: visitor 必须填写 serverName（要访问的 stcp/sudp/xtcp 代理名）")
            _port(g("bind_port"), f"{label} bindPort", errors)
        else:
            if typ not in PROXY_TYPES:
                errors.append(f"{label}: 代理类型只能是 {', '.join(PROXY_TYPES)}")
            extra: dict = {}
            try:
                extra = parse_extra_json(g("extra_json"), "tunnel")
            except RenderError as e:
                errors.append(f"{label}: {e}")
            has_plugin = isinstance(extra.get("plugin"), dict) and bool(extra["plugin"].get("type"))
            _port(g("local_port"), f"{label} localPort", errors, required=not has_plugin)
            if typ in ("tcp", "udp"):
                _port(g("remote_port"), f"{label} remotePort", errors)
            if typ in ("http", "https", "tcpmux"):
                domains = g("custom_domains") or ""
                if not domains.strip() and not (g("subdomain") or "").strip():
                    errors.append(f"{label}: {typ} 代理需要 customDomains 或 subdomain 至少一项")
    return errors


def run_verify(binary: Path, config_path: Path, version: str, timeout: int = 30) -> VerifyResult:
    """``frpc verify -c <file> --strict-config`` — same loader as reload, offline."""
    cmd = [str(binary), "verify", "-c", str(config_path), "--strict-config"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return VerifyResult(False, -1, f"frpc verify 超时（{timeout}s）", str(binary), version)
    except OSError as e:
        return VerifyResult(False, -1, f"无法执行 frpc: {e}", str(binary), version)
    output = (proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip()
    return VerifyResult(proc.returncode == 0, proc.returncode, output, str(binary), version)


def verify_text(settings, version: str, config_text: str, staging_name: str) -> VerifyResult:
    """Write text to the staging dir and verify it with the binary matching ``version``."""
    try:
        binary = frpc_for(settings, version)
    except FrpBinaryMissing as e:
        return VerifyResult(False, -1, str(e), "", version)
    staging = settings.staging_dir
    staging.mkdir(parents=True, exist_ok=True)
    path = staging / f"{staging_name}.toml"
    path.write_text(config_text, encoding="utf-8")
    return run_verify(binary, path, version)
