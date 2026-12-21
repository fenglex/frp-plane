"""Shared fixtures: isolated data dir + fresh DB per test."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Point frp_plane at a temp data dir and re-init the DB engine.
    No module reload: every read goes through load_settings()/get_settings(), so
    only the db engine global needs resetting."""
    data = tmp_path / "data"
    monkeypatch.setenv("FRP_PLANE_DATA_DIR", str(data))
    for var in ("FRP_PLANE_SECRET_KEY", "FRP_PLANE_URL", "FRP_PLANE_OFFLINE_AFTER"):
        monkeypatch.delenv(var, raising=False)
    from frp_plane.app import db
    from frp_plane.settings import load_settings

    settings = load_settings(data)
    db.init_engine(settings.db_path)
    db.init_db()
    settings.ensure_dirs()
    _seed_fake_frpc(settings)
    return settings


def _seed_fake_frpc(settings):
    """Import a tiny fake frp_0.72.1_linux_amd64 so verify/push paths work offline."""
    import io
    import tarfile

    from frp_plane.app.frpbin import import_archive

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("frpc", "frps"):
            payload = b"#!/bin/sh\nexit 0\n"
            info = tarfile.TarInfo(f"frp_0.72.1_linux_amd64/{name}")
            info.size = len(payload)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(payload))
    buf.seek(0)
    archive = settings.data_dir / "frp_0.72.1_linux_amd64.tar.gz"
    archive.write_bytes(buf.read())
    import_archive(settings, archive)


@pytest.fixture()
def setup(env):
    """frps + client + one tcp tunnel, ready to push."""
    from frp_plane.app import service

    frps = service.frps_create("test", "local", "127.0.0.1", 17000, "tok-123")
    client, token = service.client_create("test", name="node1", frps_id=frps.id,
                                          frp_version="0.72.1", os_arch="linux_amd64")
    service.tunnel_create("test", client.id, name="ssh", type="tcp", kind="proxy",
                          local_ip="127.0.0.1", local_port=22, remote_port=16022)
    return service, client, token
