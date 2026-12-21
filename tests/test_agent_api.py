"""Agent API: token auth, ETag/304, report ingestion via HTTP."""
from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(setup):
    from frp_plane.main import create_app

    service, row, token = setup
    app = create_app(init_db=False)
    with TestClient(app) as tc:
        tc.headers["Authorization"] = f"Bearer {token}"
        yield tc, service, row, token


def _report_headers(**kw):
    base = {"X-Applied-Hash": "", "X-Changed": "false", "X-Frpc-Running": "true",
            "X-Frpc-Version": "0.72.1"}
    base.update(kw)
    return base


def test_missing_or_bad_token_401(client):
    tc, service, row, token = client
    tc.headers.pop("Authorization")
    assert tc.get("/api/v1/agent/desired").status_code == 401
    tc.headers["Authorization"] = "Bearer nope"
    assert tc.get("/api/v1/agent/desired").status_code == 401
    assert tc.get("/api/v1/agent/info").status_code == 401


def test_info_env_format(client):
    tc, service, row, token = client
    text = tc.get("/api/v1/agent/info").text
    kv = dict(line.split("=", 1) for line in text.strip().splitlines())
    assert kv["CLIENT_NAME"] == "node1" and kv["FRP_VERSION"] == "0.72.1"
    assert kv["ADMIN_PORT"] == "7400" and "ADMIN_PASSWORD" in kv


def test_desired_and_etag_304(client):
    tc, service, row, token = client
    from frp_plane.settings import load_settings

    s = load_settings()
    out = service.push_publish(s, "t", row.id)
    r1 = tc.get("/api/v1/agent/desired")
    assert r1.status_code == 200
    assert r1.text == out.config_text
    assert r1.headers["ETag"] == f'"{out.push.sha256}"'
    assert r1.headers["X-Frp-Version"] == "0.72.1"
    r2 = tc.get("/api/v1/agent/desired", headers={"If-None-Match": r1.headers["ETag"]})
    assert r2.status_code == 304


def test_desired_before_any_config_renders_cold_only(env):
    """No tunnels yet -> still a valid config (cold section, no proxies array)."""
    from frp_plane.app import service
    from frp_plane.main import create_app
    from frp_plane.settings import load_settings

    s = load_settings()
    frps = service.frps_create("t", "l", "127.0.0.1", 17000, "tk")
    row, token = service.client_create("t", name="empty", frps_id=frps.id, frp_version="0.72.1")
    app = create_app(init_db=False)
    with TestClient(app) as tc:
        tc.headers["Authorization"] = f"Bearer {token}"
        import tomllib as tl

        r = tc.get("/api/v1/agent/desired")
        assert r.status_code == 200
        assert "proxies" not in tl.loads(r.text)


def test_report_marks_state_and_push_applied(client):
    tc, service, row, token = client
    from frp_plane.settings import load_settings

    s = load_settings()
    out = service.push_publish(s, "t", row.id)
    status_json = '{"tcp":[{"name":"ssh","type":"tcp","status":"running","remote_addr":"127.0.0.1:16022"}]}'
    r = tc.post("/api/v1/agent/report", content=status_json, headers=_report_headers(
        **{"X-Applied-Hash": out.push.sha256, "X-Changed": "true",
           "X-Verify-Ok": "true", "X-Reload-Ok": "true"}))
    assert r.status_code == 204
    c = service.client_get(row.id)
    assert c.state == "ok" and c.applied_hash == out.push.sha256
    assert c.last_status_json == status_json
    assert service.push_list(row.id)[0].status == "applied"


def test_report_error_b64_and_failed_state(client):
    tc, service, row, token = client
    err = base64.b64encode("frpc exited: boom".encode()).decode()
    tc.post("/api/v1/agent/report", content="", headers=_report_headers(
        **{"X-Frpc-Running": "false", "X-Error-B64": err}))
    c = service.client_get(row.id)
    assert c.state == "failed" and "boom" in c.state_detail


def test_frp_package_endpoint(client):
    """GET /frp/{os}/{arch} serves the archive imported for THIS client's version and nothing else."""
    tc, service, row, token = client
    os_, arch = row.os_arch.split("_", 1)
    r = tc.get(f"/api/v1/agent/frp/{os_}/{arch}")
    assert r.status_code == 200                 # seeded fake frp_0.72.1_linux_amd64
    assert r.headers["X-Frp-Version"] == row.frp_version
    assert f'filename="frp_0.72.1_{row.os_arch}.tar.gz"' in r.headers["Content-Disposition"]
    assert r.content[:2] == b"\x1f\x8b"       # gzip magic
    # other arch of the same version was never imported -> 404 with a hint, never another version
    r = tc.get(f"/api/v1/agent/frp/linux/arm64")
    assert r.status_code == 404
    assert "frp fetch" in r.json()["message"]
    # a client on a version without any archive gets 404 as well
    service.client_update("test", row.id, frp_version="9.9.9")
    r = tc.get(f"/api/v1/agent/frp/{os_}/{arch}")
    assert r.status_code == 404


def test_report_status_json_is_capped(client):
    """A pathological agent payload must not be stored unbounded."""
    tc, service, row, token = client
    r = tc.post("/api/v1/agent/report", content=b"x" * 1_050_000, headers=_report_headers())
    assert r.status_code == 204
    acks = service.acks_for(row.id, limit=1)
    assert acks and len(acks[0].status_json) == 1_000_000
