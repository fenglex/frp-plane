"""Runtime settings, resolved from environment variables.

All paths derive from a single data directory so the service can run as an
unprivileged user (``/var/lib/frp-plane`` in the systemd unit) or from a
checkout (``./data``) during development.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DATA_DIR = "/var/lib/frp-plane"


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _https_only(name: str, default: str = "") -> str:
    """Read a URL setting; anything that is not https:// is dropped (treated as unset)."""
    v = os.environ.get(name, "").strip()
    if v and not v.startswith("https://"):
        print(f"WARNING: {name} must start with https:// — ignored", flush=True)
        v = ""
    return (v or default).rstrip("/")


def default_data_dir() -> Path:
    env = os.environ.get("FRP_PLANE_DATA_DIR")
    if env:
        return Path(env).expanduser()
    if Path(DEFAULT_DATA_DIR).is_dir():
        return Path(DEFAULT_DATA_DIR)
    return Path(os.getcwd()) / "data"


@dataclass
class Settings:
    data_dir: Path
    # Local bind address. Loopback by default: remote access is expected through an
    # operator-managed SSH tunnel / local reverse proxy, not direct exposure.
    listen_host: str = "127.0.0.1"
    listen_port: int = 18000
    # Public base URL of the console, e.g. https://console.example.com. Used to build
    # the client install one-liner shown in the UI. Falls back to request host.
    external_url: str = ""
    # A client is displayed as offline when it has not reported for this long.
    offline_after: int = 90
    session_idle_minutes: int = 15
    # None = auto: Secure cookie as soon as the console is served over TLS (see is_tls).
    secure_cookie: bool | None = None
    # TLS termination inside the console (uvicorn). Both must be set to enable.
    tls_certfile: str = ""
    tls_keyfile: str = ""
    # Trust X-Forwarded-For / X-Forwarded-Proto. Only enable when a reverse proxy the
    # operator controls sits in front; otherwise clients spoof their IP (login throttle bypass).
    trust_proxy_headers: bool = False
    # Optional https:// prefix mirrored in front of https://github.com/ for release downloads.
    github_mirror: str = ""
    github_api: str = "https://api.github.com"
    # Login brute-force protection. The account itself is NEVER locked out (single admin):
    # an IP that fails login_max_failures times within login_lock_seconds is refused for
    # login_lock_seconds, and every failure adds a short global delay.
    login_max_failures: int = 5
    login_lock_seconds: int = 600
    # Keep at most this many ack rows per client.
    ack_keep: int = 60
    # Keep at most this many config snapshots per client (rollback history).
    snapshot_keep: int = 10
    # Single frps server (there is exactly one). Seeded into the DB on first
    # use; any non-empty environment value overrides the stored one.
    frps_addr: str = ""
    frps_port: int = 0  # 0 = unset (row/default 8443); seeds a new row only, change later via CLI
    frps_token: str = ""
    frps_version: str = ""
    # Public address (IP or hostname) the tunnels are consumed at; overrides frps.public_addr.
    frps_public_addr: str = ""

    @property
    def is_tls(self) -> bool:
        """True when the console itself terminates TLS or is reached through an https:// URL."""
        return bool(self.tls_certfile and self.tls_keyfile) or self.external_url.startswith("https://")

    @property
    def secure_cookie_effective(self) -> bool:
        return self.is_tls if self.secure_cookie is None else self.secure_cookie

    @property
    def db_path(self) -> Path:
        return self.data_dir / "console.db"

    @property
    def bin_dir(self) -> Path:
        return self.data_dir / "bin"

    @property
    def archive_dir(self) -> Path:
        return self.bin_dir / "archives"

    @property
    def snaps_dir(self) -> Path:
        return self.data_dir / "snaps"

    @property
    def staging_dir(self) -> Path:
        return self.data_dir / "staging"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.bin_dir, self.archive_dir, self.snaps_dir, self.staging_dir):
            d.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(d, 0o700)
            except PermissionError:
                pass


def load_settings(data_dir: Path | str | None = None) -> Settings:
    return Settings(
        data_dir=Path(data_dir).expanduser() if data_dir else default_data_dir(),
        listen_host=os.environ.get("FRP_PLANE_LISTEN_HOST", "").strip() or "127.0.0.1",
        listen_port=_env_int("FRP_PLANE_LISTEN_PORT", 18000),
        external_url=os.environ.get("FRP_PLANE_URL", "").rstrip("/"),
        offline_after=_env_int("FRP_PLANE_OFFLINE_AFTER", 90),
        session_idle_minutes=_env_int("FRP_PLANE_SESSION_IDLE_MINUTES", 15),
        secure_cookie=None if os.environ.get("FRP_PLANE_SECURE_COOKIE", "") == "" else _env_bool("FRP_PLANE_SECURE_COOKIE"),
        tls_certfile=os.environ.get("FRP_PLANE_TLS_CERTFILE", "").strip(),
        tls_keyfile=os.environ.get("FRP_PLANE_TLS_KEYFILE", "").strip(),
        trust_proxy_headers=_env_bool("FRP_PLANE_TRUST_PROXY"),
        # Only https sources: a plaintext mirror would let anyone on the path swap the frp binary
        # and its checksum together.
        github_mirror=_https_only("FRP_PLANE_GITHUB_MIRROR"),
        github_api=_https_only("FRP_PLANE_GITHUB_API", "https://api.github.com"),
        login_max_failures=_env_int("FRP_PLANE_LOGIN_MAX_FAILURES", 5),
        login_lock_seconds=_env_int("FRP_PLANE_LOGIN_LOCK_SECONDS", 600),
        snapshot_keep=_env_int("FRP_PLANE_SNAPSHOT_KEEP", 10),
        frps_addr=os.environ.get("FRP_PLANE_FRPS_ADDR", "").strip(),
        frps_port=_env_int("FRP_PLANE_FRPS_PORT", 0),
        frps_token=os.environ.get("FRP_PLANE_FRPS_TOKEN", "").strip(),
        frps_version=os.environ.get("FRP_PLANE_FRPS_VERSION", "").strip(),
        frps_public_addr=os.environ.get("FRP_PLANE_PUBLIC_ADDR", "").strip(),
    )
