"""frp release management: resolve versions, download + sha256-verify, extract,
manifest, offline import. Mirrors design doc chapter 8.

Layout under ``<data_dir>/bin``:
    archives/frp_<ver>_<os>_<arch>.tar.gz   kept for serving to client installers
    frp_<ver>_<os>_<arch>/frpc|frps         extracted (server platform by default)
    frp_<ver>_<os>_<arch>/manifest.json
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import tarfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx

from ..settings import Settings

GITHUB = "https://github.com"
RELEASE_BASE = f"{GITHUB}/fatedier/frp/releases/download"
CHECKSUM_FILE = "frp_sha256_checksums.txt"
_OS_ARCH_RE = re.compile(r"^frp_(\d+\.\d+\.\d+)_(linux|darwin|windows)_([a-z0-9_]+)$")
_ARCH_MAP = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
COMMON_AGENT_PLATFORMS = ("linux_amd64", "linux_arm64")


class FrpError(RuntimeError):
    pass


class FrpBinaryMissing(FrpError):
    pass


class FrpChecksumMismatch(FrpError):
    pass


def server_platform() -> tuple[str, str]:
    s = platform.system().lower()
    if s not in ("linux", "darwin"):
        raise FrpError(f"unsupported host OS for the console: {platform.system()}")
    arch = _ARCH_MAP.get(platform.machine().lower())
    if arch is None:
        raise FrpError(f"unsupported host arch: {platform.machine()}")
    return s, arch


def archive_name(version: str, os_: str, arch: str) -> str:
    ext = "zip" if os_ == "windows" else "tar.gz"
    return f"frp_{version}_{os_}_{arch}.{ext}"


def release_url(version: str, os_: str, arch: str, mirror: str = "") -> str:
    path = f"{RELEASE_BASE}/v{version}/{archive_name(version, os_, arch)}"
    return f"{mirror.rstrip('/')}/{path}" if mirror else path


def checksums_url(version: str, mirror: str = "") -> str:
    path = f"{RELEASE_BASE}/v{version}/{CHECKSUM_FILE}"
    return f"{mirror.rstrip('/')}/{path}" if mirror else path


def extract_dir(settings: Settings, version: str, os_: str, arch: str) -> Path:
    return settings.bin_dir / f"frp_{version}_{os_}_{arch}"


def archive_path(settings: Settings, version: str, os_: str, arch: str) -> Path:
    return settings.archive_dir / archive_name(version, os_, arch)


def _binary_path(settings: Settings, version: str, name: str) -> Path | None:
    os_, arch = server_platform()
    for cand in (extract_dir(settings, version, os_, arch), extract_dir(settings, version, os_, arch) / f"frp_{version}_{os_}_{arch}"):
        p = cand / name
        if p.is_file() and os.access(p, os.X_OK):
            return p
    return None


def frpc_for(settings: Settings, version: str) -> Path:
    p = _binary_path(settings, version, "frpc")
    if p is None:
        os_, arch = server_platform()
        raise FrpBinaryMissing(
            f"未缓存 frp {version}（{os_}_{arch}）的 frpc，无法做严格校验。"
            f"请先执行: frp-plane frp fetch --version {version}"
        )
    return p


def frps_for(settings: Settings, version: str) -> Path | None:
    return _binary_path(settings, version, "frps")


def installed_versions(settings: Settings) -> dict[str, Path]:
    """version -> frpc path for the server platform."""
    out: dict[str, Path] = {}
    if not settings.bin_dir.is_dir():
        return out
    for d in settings.bin_dir.iterdir():
        m = _OS_ARCH_RE.match(d.name)
        if m and (d / "frpc").is_file():
            try:
                out.setdefault(m.group(1), frpc_for(settings, m.group(1)))
            except FrpBinaryMissing:
                pass
    return out


def parse_checksums(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            out[parts[1].lstrip("*")] = parts[0]
    return out


def _http(timeout: float) -> httpx.Client:
    return httpx.Client(follow_redirects=True, timeout=timeout, headers={"User-Agent": "frp-plane"})


def resolve_latest(settings: Settings, timeout: float = 15) -> str:
    url = f"{settings.github_api}/repos/fatedier/frp/releases/latest"
    try:
        with _http(timeout) as c:
            r = c.get(url)
            r.raise_for_status()
            tag = r.json()["tag_name"]
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise FrpError(f"无法解析最新版本（{url}）: {e}") from e
    ver = tag.lstrip("v")
    if not re.fullmatch(r"\d+\.\d+\.\d+", ver):
        raise FrpError(f"意外的 tag_name: {tag!r}")
    return ver


def _download(client: httpx.Client, url: str, dest: Path, expected: str | None) -> str:
    h = hashlib.sha256()
    tmp = dest.with_suffix(dest.suffix + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with client.stream("GET", url) as r:
            if r.status_code == 404:
                raise FrpError(f"下载地址不存在（404）: {url}")
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for chunk in r.iter_bytes(1 << 16):
                    h.update(chunk)
                    f.write(chunk)
        digest = h.hexdigest()
        if expected and digest != expected:
            raise FrpChecksumMismatch(f"SHA-256 不匹配: 期望 {expected}，实际 {digest}（{url}）")
        os.replace(tmp, dest)
        return digest
    except FrpError:
        tmp.unlink(missing_ok=True)
        raise
    except httpx.HTTPError as e:
        tmp.unlink(missing_ok=True)
        raise FrpError(f"下载失败: {url}: {e}") from e


def _expected_sha(client: httpx.Client, settings: Settings, version: str, os_: str, arch: str, timeout: float) -> str | None:
    try:
        r = client.get(checksums_url(version, settings.github_mirror))
        r.raise_for_status()
        sums = parse_checksums(r.text)
        return sums.get(archive_name(version, os_, arch))
    except httpx.HTTPError:
        return None


def fetch(
    settings: Settings,
    version: str,
    os_: str | None = None,
    arch: str | None = None,
    *,
    timeout: float = 60,
    keep_archive: bool = True,
) -> Path:
    """Download one platform's release, verify, extract (server platform) and write manifest."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise FrpError(f"非法版本号: {version!r}")
    s_os, s_arch = server_platform()
    os_ = os_ or s_os
    arch = arch or s_arch
    name = archive_name(version, os_, arch)
    url = release_url(version, os_, arch, settings.github_mirror)
    settings.ensure_dirs()
    with _http(timeout) as client:
        expected = _expected_sha(client, settings, version, os_, arch, timeout)
        if expected is None:
            # No checksum file: only proceed when an operator pinned the hash explicitly.
            raise FrpError(f"无法获取 {CHECKSUM_FILE}（{checksums_url(version, settings.github_mirror)}），拒绝未校验的下载")
        dest = archive_path(settings, version, os_, arch)
        if dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == expected:
            digest = expected
        else:
            digest = _download(client, url, dest, expected)

    if (os_, arch) == (s_os, s_arch):
        target = extract_dir(settings, version, os_, arch)
        _extract_binaries(dest, target)
    else:
        # Other platforms keep only the archive, but still get a manifest: the agent
        # install verifies X-Sha256 from it, and a missing manifest means "no checksum".
        target = extract_dir(settings, version, os_, arch)
        target.mkdir(parents=True, exist_ok=True)
    _write_manifest(
        target,
        version=version,
        os=os_,
        arch=arch,
        sha256=digest,
        url=url,
        source="download" if not settings.github_mirror else "mirror",
    )
    if not keep_archive:
        dest.unlink(missing_ok=True)
    return dest if (os_, arch) != (s_os, s_arch) else target


def _extract_binaries(archive: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    wanted = {"frpc", "frps", "frpc.exe", "frps.exe", "LICENSE"}
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                base = Path(info.filename).name
                if base in wanted and not info.is_dir():
                    (target / base).write_bytes(z.read(info))
    else:
        with tarfile.open(archive, "r:gz") as tf:
            for m in tf.getmembers():
                base = Path(m.name).name
                if base in wanted and m.isfile():
                    f = tf.extractfile(m)
                    if f is not None:
                        (target / base).write_bytes(f.read())
    for n in ("frpc", "frps"):
        p = target / n
        if p.is_file():
            p.chmod(0o755)


def _write_manifest(target: Path, **data) -> dict:
    data["downloaded_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (target / "manifest.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))
    return data


def read_manifest(target: Path) -> dict:
    p = target / "manifest.json"
    return json.loads(p.read_text()) if p.is_file() else {}


def import_archive(settings: Settings, path: Path, *, keep_archive: bool = True) -> Path:
    """Offline import of a frp_<ver>_<os>_<arch>.tar.gz/.zip. SHA-256 is computed (not verified)."""
    path = Path(path)
    m = _OS_ARCH_RE.match(path.name.rsplit(".", 1)[0].replace(".tar", ""))
    if not m:
        raise FrpError(f"无法从文件名推断版本/平台: {path.name}（期望形如 frp_0.72.1_linux_amd64.tar.gz）")
    version, os_, arch = m.groups()
    s_os, s_arch = server_platform()
    settings.ensure_dirs()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    dest = archive_path(settings, version, os_, arch)
    if path.resolve() != dest.resolve():
        shutil.copy2(path, dest)
    if (os_, arch) == (s_os, s_arch):
        target = extract_dir(settings, version, os_, arch)
        _extract_binaries(dest, target)
    else:
        target = extract_dir(settings, version, os_, arch)
        target.mkdir(parents=True, exist_ok=True)
    _write_manifest(target, version=version, os=os_, arch=arch, sha256=digest, url="", source="import")
    if not keep_archive:
        dest.unlink(missing_ok=True)
    return dest if (os_, arch) != (s_os, s_arch) else target


def list_cached(settings: Settings) -> list[dict]:
    out: list[dict] = []
    if not settings.bin_dir.is_dir():
        return out
    for d in sorted(settings.bin_dir.iterdir()):
        m = _OS_ARCH_RE.match(d.name)
        if not m:
            continue
        man = read_manifest(d)
        out.append(
            {
                "version": m.group(1),
                "os": m.group(2),
                "arch": m.group(3),
                "dir": str(d),
                "frpc": (d / "frpc").is_file(),
                "frps": (d / "frps").is_file(),
                "sha256": man.get("sha256", ""),
                "source": man.get("source", ""),
                "downloaded_at": man.get("downloaded_at", ""),
            }
        )
    return out


def list_archives(settings: Settings) -> dict[str, str]:
    """name -> sha256. Taken from the adjacent manifest; archives cached before manifests
    existed for every platform get their manifest backfilled from the file's own hash."""
    out: dict[str, str] = {}
    if not settings.archive_dir.is_dir():
        return out
    for p in sorted(settings.archive_dir.iterdir()):
        if p.name.endswith(".part"):
            continue
        m = _OS_ARCH_RE.match(p.name.rsplit(".", 1)[0].replace(".tar", ""))
        if not m:
            continue
        target = extract_dir(settings, m.group(1), m.group(2), m.group(3))
        man = read_manifest(target)
        sha = man.get("sha256", "") if man.get("os") == m.group(2) and man.get("arch") == m.group(3) else ""
        if not sha and p.is_file():
            sha = hashlib.sha256(p.read_bytes()).hexdigest()
            try:
                target.mkdir(parents=True, exist_ok=True)
                _write_manifest(target, version=m.group(1), os=m.group(2), arch=m.group(3), sha256=sha,
                                url=man.get("url", ""), source=man.get("source") or "backfill")
            except OSError:
                pass  # read-only data dir: still serve the computed hash
        out[p.name] = sha
    return out
