"""Service flows: publish / rollback / acks / state machine."""
from __future__ import annotations

import json

import pytest

from frp_plane.app.service import ServiceError


def _view(settings, client_id):
    from frp_plane.app.service import client_view

    return client_view(settings, client_id)


def test_publish_creates_snapshot_push_and_desired(setup):
    service, client, token = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    out = service.push_publish(s, "tester", client.id, note="first")
    assert out.push.client_id == client.id
    assert out.push.status == "pending"
    assert out.snapshot.rev == 1
    defs = json.loads(out.snapshot.defs_json)
    assert [d["name"] for d in defs] == ["ssh"]
    assert out.config_text.startswith("# frpc configuration rendered by frp-plane")
    # publish marks the desired hash immediately; state goes back to pending
    c = service.client_get(client.id)
    assert c.desired_hash == out.push.sha256
    assert c.state == "pending"
    assert _view(load_settings(), client.id).render.sha256 == out.push.sha256


def test_duplicate_push_refused(setup):
    service, client, _ = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    service.push_publish(s, "tester", client.id)
    with pytest.raises(ServiceError, match="无需下发"):
        service.push_publish(s, "tester", client.id)


def test_rollback_restores_definitions_and_publishes(setup):
    service, client, _ = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    out1 = service.push_publish(s, "tester", client.id)
    t = service.tunnel_list(client.id)[0]
    service.tunnel_update("tester", t.id, remote_port=16099)
    out2 = service.push_publish(s, "tester", client.id)
    assert out2.snapshot.rev == 2

    rb = service.rollback(s, "tester", client.id, out1.snapshot.id, note="back")
    assert rb.push.sha256 == out1.push.sha256          # same content again
    assert rb.snapshot.rev == 3
    assert service.tunnel_list(client.id)[0].remote_port == 16022


def test_rollback_unknown_snapshot(setup):
    service, client, _ = setup
    from frp_plane.settings import load_settings

    with pytest.raises(ServiceError, match="快照"):
        service.rollback(load_settings(), "tester", client.id, 999)


def test_ingest_report_state_machine(setup):
    service, client, token = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    out = service.push_publish(s, "tester", client.id)
    h = out.push.sha256

    ok_status = '{"tcp":[{"name":"ssh","type":"tcp","status":"running","remote_addr":"127.0.0.1:16022"}]}'

    def report(**kw):
        base = dict(applied_hash=h, prev_hash="", changed=False, verify_ok=True,
                    reload_ok=True, frpc_running=True, error="", status_json=ok_status,
                    frpc_version="0.72.1", repaired=False)
        base.update(kw)
        service.ingest_report(s, client.id, **base)
        return service.client_get(client.id)

    c = report()
    assert c.state == "ok" and c.applied_hash == h
    assert service.acks_for(client.id)[0].push_id == out.push.id

    # drift: applied differs from desired
    c = report(applied_hash="deadbeef")
    assert c.state == "drift"
    c = report()                                        # next cycle heals
    assert c.state == "ok"

    # frpc down -> failed
    c = report(frpc_running=False)
    assert c.state == "failed"

    # pending until first pull
    c2, _ = service.client_create("tester", name="node2", frps_id=client.frps_id,
                                  frp_version="0.72.1")
    service.ingest_report(s, c2.id, applied_hash="", prev_hash="", changed=False,
                          verify_ok=None, reload_ok=None, frpc_running=True, error="",
                          status_json="", frpc_version="0.72.1", repaired=False)
    assert service.client_get(c2.id).state == "pending"


def test_edit_without_push_is_ok_when_agent_runs_live_render(setup):
    """The agent pulls the live render, so an edit that was never pushed must not read as drift
    once the agent runs exactly what the console renders now; the published version stays."""
    service, client, _ = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    out = service.push_publish(s, "tester", client.id)
    ok_status = '{"tcp":[{"name":"ssh","type":"tcp","status":"running","remote_addr":"127.0.0.1:16022"}]}'

    def report(**kw):
        base = dict(applied_hash=out.push.sha256, prev_hash="", changed=True, verify_ok=True,
                    reload_ok=True, frpc_running=True, error="", status_json=ok_status,
                    frpc_version="0.72.1", repaired=False)
        base.update(kw)
        service.ingest_report(s, client.id, **base)
        return service.client_get(client.id)

    assert report().state == "ok"
    t = service.tunnel_list(client.id)[0]
    service.tunnel_update("t", t.id, local_port=2222)             # not pushed
    live = service.render_only(s, client.id).sha256
    assert live != out.push.sha256
    c = report(applied_hash=live, prev_hash=out.push.sha256)
    assert c.state == "ok", c.state_detail
    assert c.desired_hash == out.push.sha256                       # published version unchanged
    assert _view(s, client.id).pending                              # UI still offers 下发 (snapshot + verify)
    assert report(applied_hash="deadbeef").state == "drift"         # anything else is still drift
    # never-pushed client that already runs the live config is ok, not "pending"
    c2, _ = service.client_create("tester", name="node2", frps_id=client.frps_id, frp_version="0.72.1")
    live2 = service.render_only(s, c2.id).sha256
    service.ingest_report(s, c2.id, applied_hash=live2, prev_hash="", changed=True, verify_ok=True,
                          reload_ok=True, frpc_running=True, error="", status_json="", frpc_version="0.72.1",
                          repaired=False)
    assert service.client_get(c2.id).state == "ok"


def test_report_marks_push_applied(setup):
    service, client, _ = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    out = service.push_publish(s, "tester", client.id)
    assert out.push.status == "pending"
    ok_status = '{"tcp":[{"name":"ssh","type":"tcp","status":"running"}]}'
    service.ingest_report(s, client.id, applied_hash=out.push.sha256, prev_hash="",
                          changed=True, verify_ok=True, reload_ok=True, frpc_running=True,
                          error="", status_json=ok_status, frpc_version="0.72.1", repaired=False)
    push = service.push_list(client.id)[0]
    assert push.status == "applied" and push.applied_at is not None


def test_offline_detection(env, setup):
    service, client, _ = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    assert service.client_view(s, client.id).offline is True   # never reported
    service.ingest_report(s, client.id, applied_hash="", prev_hash="", changed=False,
                          verify_ok=None, reload_ok=None, frpc_running=True, error="",
                          status_json="", frpc_version="0.72.1", repaired=False)
    assert service.client_view(s, client.id).offline is False


def test_tunnel_validation_and_uniqueness(setup):
    service, client, _ = setup
    with pytest.raises(ServiceError):
        service.tunnel_create("t", client.id, name="bad port", type="tcp", kind="proxy",
                              local_ip="127.0.0.1", local_port=22, remote_port=99999)
    with pytest.raises(ServiceError):
        service.tunnel_create("t", client.id, name="ssh", type="tcp", kind="proxy",
                              local_ip="127.0.0.1", local_port=22, remote_port=17000)
    with pytest.raises(ServiceError):
        # remote port collision on another client of the same frps
        c2, _ = service.client_create("t", name="node2", frps_id=client.frps_id,
                                      frp_version="0.72.1")
        service.tunnel_create("t", c2.id, name="ssh", type="tcp", kind="proxy",
                              local_ip="127.0.0.1", local_port=22, remote_port=16022)


def test_client_name_unique_and_token_hint(setup):
    service, client, token = setup
    assert len(token) >= 32
    with pytest.raises(ServiceError, match="已存在"):
        service.client_create("t", name="node1", frps_id=client.frps_id, frp_version="0.72.1")
    assert service.client_get(client.id).token_hint and token not in service.client_get(client.id).token_hint


def test_password_hashing(env):
    from frp_plane.app.auth import hash_password, verify_password

    h = hash_password("SecretPass1!")
    assert verify_password("SecretPass1!", h)
    assert not verify_password("wrong", h)


def test_snapshot_pruning_keeps_recent(setup, monkeypatch):
    """发布只保留最近 snapshot_keep 个快照，旧快照连同文件一起删除。"""
    service, client, token = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    monkeypatch.setattr(s, "snapshot_keep", 3)
    for i in range(5):
        service.tunnel_create("tester", client_id=client.id, name=f"t{i}", kind="proxy", type="tcp",
                              local_ip="127.0.0.1", local_port=8100 + i, remote_port=9100 + i)
        service.push_publish(s, "tester", client.id, note=f"rev{i}")
    snaps = service.snapshot_list(client.id)
    assert len(snaps) == 3
    files = sorted((s.snaps_dir / client.name).glob("*.toml"))
    assert {p.stem for p in files} == {f"{x.id:06d}" for x in snaps}


def test_v1_to_v2_migration(env, monkeypatch):
    """v1 旧库升级：加 frps.version、删 audit、只留 admin；已是 admin/admin 的账号不再重置密码，
    只打 must_change_pwd 标记强制首次登录改密。"""
    from sqlalchemy import create_engine, text

    from frp_plane.app import db

    from frp_plane.app.auth import hash_password

    db_path = env.db_path
    eng = create_engine(f"sqlite:///{db_path}")
    with eng.begin() as conn:
        # simulate a v1 database: no frps.version, an audit table, two users, admin still on admin/admin
        conn.execute(text("DROP TABLE IF EXISTS audit"))
        conn.execute(text("CREATE TABLE audit (id INTEGER PRIMARY KEY)"))
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(frps)"))]
        if "version" in cols:
            conn.execute(text("ALTER TABLE frps DROP COLUMN version"))  # sqlite >= 3.35
        conn.execute(text("DELETE FROM \"user\""))
        conn.execute(text(
            "INSERT INTO \"user\"(username, password_hash, role, must_change_pwd, disabled, created_at) "
            "VALUES ('admin',:h,'admin',0,0,'2026-01-01 00:00:00'), "
            "('bob','x','viewer',0,0,'2026-01-01 00:00:00')"
        ), {"h": hash_password("admin")})
        conn.execute(text("PRAGMA user_version = 1"))

    db.init_db()  # runs the v1->v2->v3 migrations

    eng2 = create_engine(f"sqlite:///{db_path}")
    with eng2.begin() as conn:
        assert conn.execute(text("PRAGMA user_version")).scalar() == 6
        assert "version" in [r[1] for r in conn.execute(text("PRAGMA table_info(frps)"))]
        # v5: status dimension columns added to existing client rows
        ccols = [r[1] for r in conn.execute(text("PRAGMA table_info(client)"))]
        assert "cfg_state" in ccols and "run_state" in ccols
        tables = [r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))]
        assert "audit" not in tables
        assert "apikey" not in tables
        users = conn.execute(text("SELECT username, role, must_change_pwd FROM \"user\"")).all()
        assert users == [("admin", "admin", 1)]   # password kept, forced change on first login
    from frp_plane.app.service import user_authenticate

    assert user_authenticate("admin", "admin") is not None
    assert user_authenticate("bob", "x") is None


def test_tunnel_endpoint_uses_server_public_host(setup, monkeypatch):
    """Copy-paste address: frps bound to a private address -> public egress IP; explicit
    public_addr / public bind addr wins; http gets scheme + non-standard vhost port; visitor is local."""
    service, client, _ = setup
    from frp_plane.app import service as svc
    from frp_plane.settings import load_settings

    s = load_settings()
    frps = service.frps_list()[0]                 # 127.0.0.1:17000
    t = service.tunnel_list(client.id)[0]         # tcp ssh -> 16022
    monkeypatch.setattr(svc, "detect_public_ip", lambda timeout=3.0: "203.0.113.9")
    assert service.tunnel_endpoint(frps, t, s) == "203.0.113.9:16022"
    monkeypatch.setattr(svc, "detect_public_ip", lambda timeout=3.0: "")
    assert service.tunnel_endpoint(frps, t, s) == "127.0.0.1:16022"   # nothing detected -> bind addr

    h = service.tunnel_create("t", client.id, name="web", type="http", local_ip="127.0.0.1", local_port=80,
                              custom_domains="a.example.com, b.example.com")
    v = service.tunnel_create("t", client.id, name="dbv", kind="visitor", type="stcp", server_name="db",
                              bind_addr="127.0.0.1", bind_port=13306)
    stcp = service.tunnel_create("t", client.id, name="db", type="stcp", local_ip="127.0.0.1", local_port=3306)
    assert service.tunnel_endpoint(frps, h, s) == "http://a.example.com"
    assert service.tunnel_endpoint(frps, v, s) == "127.0.0.1:13306"
    assert service.tunnel_endpoint(frps, stcp, s) == ""                # needs a visitor: nothing to copy

    frps = service.frps_update("t", frps.id, addr="203.0.113.10", vhost_http_port=8080)
    assert service.tunnel_endpoint(frps, t, s) == "203.0.113.10:16022"
    assert service.tunnel_endpoint(frps, h, s) == "http://a.example.com:8080"
    frps = service.frps_update("t", frps.id, public_addr="frps.example.net")
    assert service.tunnel_endpoint(frps, t, s) == "frps.example.net:16022"
    assert service.tunnel_endpoint(frps, h, s) == "http://a.example.com:8080"


def test_import_tunnels_replaces_set_and_publishes(setup):
    service, client, _ = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    n = service.import_tunnels(s, "t", client.id, [
        {"name": "web", "type": "http", "local_ip": "127.0.0.1", "local_port": 8080, "custom_domains": "a.example.com"},
        {"name": "ssh2", "type": "tcp", "local_ip": "127.0.0.1", "local_port": "2222", "remote_port": "16023"},
    ])
    assert n == 2
    assert sorted(t.name for t in service.tunnel_list(client.id)) == ["ssh2", "web"]
    assert {t.name: t.remote_port for t in service.tunnel_list(client.id)}["ssh2"] == 16023
    assert service.client_get(client.id).state == "pending"
    # invalid item -> refused before anything changes
    with pytest.raises(ServiceError) as e:
        service.import_tunnels(s, "t", client.id, [{"name": "bad", "type": "tcp", "local_port": 22}])
    assert "remotePort" in e.value.detail
    with pytest.raises(ServiceError):
        service.import_tunnels(s, "t", client.id, [{"type": "tcp"}])
    assert sorted(t.name for t in service.tunnel_list(client.id)) == ["ssh2", "web"]
    with pytest.raises(ServiceError) as e:
        service.import_tunnels(s, "t", 9999, [])
    assert e.value.code == 404


def test_invalid_relations_are_service_errors(setup):
    service, client, _ = setup
    with pytest.raises(ServiceError) as e:
        service.client_update("t", client.id, frps_id="nope")
    assert e.value.code == 404
    with pytest.raises(ServiceError) as e:
        service.tunnel_create("t", client.id, name="bad name", type="tcp", local_ip="127.0.0.1", local_port=22,
                              remote_port=16099)
    assert "名称" in e.value.detail                       # validation message, not an IntegrityError


def test_cold_basis_follows_running_hash(setup):
    """Cold section basis = the snapshot frpc actually runs (running_hash), else the latest."""
    service, client, _ = setup
    from frp_plane.app.db import session_scope
    from frp_plane.app.models import Client, Snapshot
    from frp_plane.app.service import _basis_snapshot
    from frp_plane.settings import load_settings

    s = load_settings()
    out1 = service.push_publish(s, "tester", client.id)
    service.tunnel_create("t", client.id, name="web", type="http", local_ip="127.0.0.1", local_port=80,
                          custom_domains="a.example.com")
    out2 = service.push_publish(s, "tester", client.id)
    with session_scope() as db:
        c = db.get(Client, client.id)
        latest = db.query(Snapshot).filter_by(client_id=c.id).order_by(Snapshot.rev.desc()).first()
        assert latest.sha256 == out2.push.sha256
        c.running_hash, c.applied_hash = "", ""
        assert _basis_snapshot(db, c, latest) is latest
        c.running_hash, c.applied_hash = out1.push.sha256, out2.push.sha256
        assert _basis_snapshot(db, c, latest).sha256 == out1.push.sha256
        c.running_hash = "f" * 64
        assert _basis_snapshot(db, c, latest) is latest            # unknown hash -> latest


# ---------------------------------------------------------------- status dimensions
def _dims(settings, client_id) -> dict:
    from frp_plane.app.service import client_view

    return client_view(settings, client_id).status_dims()


def test_status_dimensions_split_conn_cfg_run(setup):
    """conn/cfg/run are independent: a client can be online + synced + down, or offline while
    its last known config verdict stays visible."""
    service, client, _ = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    out = service.push_publish(s, "tester", client.id)
    ok_status = '{"tcp":[{"name":"ssh","type":"tcp","status":"running","remote_addr":"127.0.0.1:16022"}]}'

    def report(**kw):
        base = dict(applied_hash=out.push.sha256, prev_hash="", changed=True, verify_ok=True,
                    reload_ok=True, frpc_running=True, error="", status_json=ok_status,
                    frpc_version="0.72.1", repaired=False)
        base.update(kw)
        service.ingest_report(s, client.id, **base)

    # fresh client, never reported: offline + pending + unknown (and legacy state stays "pending")
    assert _dims(s, client.id) == {"conn": "offline", "cfg": "pending", "run": "unknown"}
    assert _view(s, client.id).state_label() == "offline"

    report()
    assert _dims(s, client.id) == {"conn": "online", "cfg": "synced", "run": "ok"}

    # frpc process down: config is still synced, only the runtime dimension goes red
    report(frpc_running=False, status_json="")
    assert _dims(s, client.id) == {"conn": "online", "cfg": "synced", "run": "down"}
    assert service.client_get(client.id).state == "failed"              # legacy roll-up kept

    # a proxy that is not running: cfg synced, run degraded
    report(status_json='{"tcp":[{"name":"ssh","type":"tcp","status":"error","err":"port in use"}]}')
    assert _dims(s, client.id) == {"conn": "online", "cfg": "synced", "run": "degraded"}

    # edit a tunnel without pushing: the agent already runs the live render, so cfg reads
    # "dirty" (published version is behind), not drift
    t = service.tunnel_list(client.id)[0]
    service.tunnel_update("t", t.id, local_port=2222)
    live = service.render_only(s, client.id).sha256
    report(applied_hash=live, prev_hash=out.push.sha256)
    assert _dims(s, client.id) == {"conn": "online", "cfg": "dirty", "run": "ok"}
    assert service.client_get(client.id).state == "ok"

    # agent error (verify/reload failed): cfg error, legacy failed
    report(applied_hash=out.push.sha256, error="reload failed")
    assert _dims(s, client.id) == {"conn": "online", "cfg": "error", "run": "ok"}

    # going offline keeps the last known cfg/run verdicts instead of resetting them
    from datetime import timedelta

    from frp_plane.app import service as svc
    from frp_plane.app.db import session_scope
    from frp_plane.app.models import Client

    with svc.write_lock, session_scope() as db:
        db.get(Client, client.id).last_seen = svc.utcnow() - timedelta(seconds=10_000)
    assert _dims(s, client.id) == {"conn": "offline", "cfg": "error", "run": "ok"}


def test_dim_counts(setup):
    service, client, _ = setup
    from frp_plane.settings import load_settings

    s = load_settings()
    service.client_create("tester", name="node2", frps_id=client.frps_id, frp_version="0.72.1")
    counts = service.dim_counts(s)
    assert counts["conn"]["offline"] == 2 and counts["cfg"]["pending"] == 2 and counts["run"]["unknown"] == 2


def test_v5_to_v6_migration_drops_api_keys(env):
    """v5 旧库升级：API Key 已移除，apikey 表（连同里面存的 Key 哈希）被直接删掉。"""
    from sqlalchemy import create_engine, text

    from frp_plane.app import db

    with create_engine(f"sqlite:///{env.db_path}").begin() as conn:
        # simulate a v5 database that still holds a key
        conn.execute(text("CREATE TABLE apikey (id INTEGER PRIMARY KEY, key_hash TEXT NOT NULL)"))
        conn.execute(text("INSERT INTO apikey(id, key_hash) VALUES (1, 'sha256-of-some-key')"))
        conn.execute(text("PRAGMA user_version = 5"))

    db.init_db()

    with create_engine(f"sqlite:///{env.db_path}").begin() as conn:
        assert conn.execute(text("PRAGMA user_version")).scalar() == 6
        tables = [r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))]
        assert "apikey" not in tables


def test_cfg_state_outdated_is_not_error(env, setup):
    """A client that runs an OLDER published version while a newer push is waiting is OUTDATED
    (a normal transient), not ERROR. Regression: a second push used to flip an in-sync client to
    cfg=error with a contradictory '等待客户端拉取' detail."""
    service, client, token = setup
    ok_status = '{"tcp":[{"name":"ssh","type":"tcp","status":"running","remote_addr":"127.0.0.1:16022"}]}'

    def report(applied, error=""):
        service.ingest_report(env, client.id, applied_hash=applied, prev_hash="", changed=False,
                              verify_ok=not error, reload_ok=not error, frpc_running=True, error=error,
                              status_json=ok_status, frpc_version="0.72.1", repaired=False)

    def cfg():
        return service.client_view(env, client.id).cfg_state

    # never pushed / first push not yet pulled
    assert cfg() == "pending"
    v1 = service.push_publish(env, "tester", client.id, note="v1")
    assert cfg() == "pending"
    # agent applies v1
    report(v1.push.sha256)
    assert cfg() == "synced"
    # edit without pushing: dirty
    t = service.tunnel_list(client.id)[0]
    service.tunnel_update("tester", t.id, local_port=2222)
    assert cfg() == "dirty"
    # push v2 while the client still runs v1 -> OUTDATED (was: error)
    v2 = service.push_publish(env, "tester", client.id, note="v2")
    assert cfg() == "outdated"
    # agent reports v1 again: still outdated, never error
    report(v1.push.sha256)
    assert cfg() == "outdated"
    assert service.client_get(client.id).state == "pending"
    # agent applies v2
    report(v2.push.sha256)
    assert cfg() == "synced"
    # an out-of-band hash (manual edit) is a genuine error and must stay one
    report("deadbeef" * 8)
    assert cfg() == "error"
    assert service.client_get(client.id).state == "drift"
