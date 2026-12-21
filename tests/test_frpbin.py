"""frpbin: archive import, cache listing, verify wiring."""
from __future__ import annotations

import io
import tarfile

import pytest

from frp_plane.app.frpbin import FrpError, archive_name, import_archive, list_cached


def _fake_tar(version: str, os_arch: str = "linux_amd64") -> io.BytesIO:
    """Minimal frp release tar: a directory with two executables."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("frpc", "frps"):
            data = b"#!/bin/sh\nexit 0\n"
            info = tarfile.TarInfo(f"frp_{version}_{os_arch}/{name}")
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
    buf.seek(0)
    return buf


def test_archive_name():
    assert archive_name("0.72.1", "linux", "amd64") == "frp_0.72.1_linux_amd64.tar.gz"


def test_import_same_platform_extracts_and_lists(env):
    path = env.data_dir / "frp_0.72.1_linux_amd64.tar.gz"
    path.write_bytes(_fake_tar("0.72.1").read())
    target = import_archive(env, path)
    assert (target / "frpc").stat().st_mode & 0o111        # executable bit kept
    rows = list_cached(env)
    assert rows and rows[0]["version"] == "0.72.1" and rows[0]["frpc"] is True
    assert (env.bin_dir / "frp_0.72.1_linux_amd64" / "frpc").exists()


def test_import_rejects_unrecognisable_name(env):
    path = env.data_dir / "thing.tar.gz"
    path.write_bytes(_fake_tar("0.72.1").read())
    with pytest.raises(FrpError):
        import_archive(env, path)


def test_verify_text_missing_binary(env):
    from frp_plane.app.validate import verify_text

    res = verify_text(env, "9.9.9", "serverAddr = 'x'\n", "c1")
    assert res.ok is False and "未缓存" in res.output      # not installed -> fail loudly, no crash


def test_verify_text_runs_imported_binary(env):
    """A valid TOML config passes verify with the imported (fake, exit-0) frpc."""
    from frp_plane.app.validate import verify_text

    path = env.data_dir / "frp_0.72.1_linux_amd64.tar.gz"
    path.write_bytes(_fake_tar("0.72.1").read())
    import_archive(env, path)
    res = verify_text(env, "0.72.1", 'serverAddr = "x"\n', "c1")
    assert res.ok is True
