"""Config rendering: validity, determinism, cold-hash/restart semantics."""
from __future__ import annotations

import hashlib
import tomllib

import pytest

from frp_plane.app.models import Client, Frps, Tunnel
from frp_plane.app.render import RenderError, render, tunnel_to_def


def _client(**kw):
    base = dict(id=7, name="node1", frps_id=1, grp="default", frp_version="0.72.1",
                os_arch="linux_amd64", admin_port=7400, admin_user="frpadmin",
                admin_password="pw", extra_json="{}", notes="", state="pending",
                state_detail="", last_status_json="")
    base.update(kw)
    return Client(**base)


def _frps(**kw):
    base = dict(id=1, name="local", addr="frp.example.com", port=7000, token="srv-tok", notes="")
    base.update(kw)
    return Frps(**base)


def _tunnel(**kw):
    base = dict(id=1, client_id=7, frps_id=1, kind="proxy", name="ssh", type="tcp",
                local_ip="127.0.0.1", local_port=22, remote_port=16022,
                custom_domains="", subdomain="", secret_key="", server_name="",
                bind_addr="127.0.0.1", bind_port=None, enabled=True,
                extra_json="{}", notes="", rev=1)
    base.update(kw)
    return Tunnel(**base)


def test_basic_tcp_render_valid_toml():
    data = tomllib.loads(render(_client(), _frps(), [_tunnel()]).text)
    assert data["serverAddr"] == "frp.example.com"
    assert data["serverPort"] == 7000
    assert data["auth"]["method"] == "token" and data["auth"]["token"] == "srv-tok"
    assert data["user"] == "node1"                      # proxy names are prefixed with user
    assert data["webServer"]["port"] == 7400            # admin API the agent drives
    p = data["proxies"][0]
    assert p["name"] == "ssh" and p["type"] == "tcp"
    assert p["remotePort"] == 16022 and p["localPort"] == 22


def test_render_deterministic_and_hash_is_sha256_of_text():
    rr1 = render(_client(), _frps(), [_tunnel()])
    rr2 = render(_client(), _frps(), [_tunnel(id=1)])
    assert rr1.text == rr2.text
    assert rr1.sha256 == rr2.sha256 == hashlib.sha256(rr1.text.encode()).hexdigest()
    assert len(rr1.cold_hash) == 64


def test_disabled_tunnel_excluded_from_config():
    """frp ignores unknown keys, so an `enabled=false` proxy would still run —
    the renderer must drop disabled tunnels instead of emitting them."""
    rr = render(_client(), _frps(), [_tunnel(), _tunnel(id=2, name="off", enabled=False)])
    import tomllib as tl
    names = [p["name"] for p in tl.loads(rr.text).get("proxies", [])]
    assert names == ["ssh"]


def test_http_tunnel_subdomain_and_custom_domains():
    t = _tunnel(name="web", type="http", local_port=8080, subdomain="app",
                custom_domains='["web.example.net"]')
    p = tomllib.loads(render(_client(), _frps(), [t]).text)["proxies"][0]
    assert p["subdomain"] == "app"
    assert p["customDomains"] == ["web.example.net"]


def test_visitor_config_sections():
    t = _tunnel(name="stcp-out", type="stcp", kind="visitor", server_name="secret-svc",
                secret_key="abc", bind_addr="127.0.0.1", bind_port=16022,
                local_port=None, remote_port=None)
    data = tomllib.loads(render(_client(), _frps(), [t]).text)
    v = data["visitors"][0]
    assert v["name"] == "stcp-out" and v["type"] == "stcp"
    assert v["serverName"] == "secret-svc" and v["secretKey"] == "abc"
    assert v["bindAddr"] == "127.0.0.1" and v["bindPort"] == 16022
    assert "proxies" not in data


def test_tunnel_extra_json_whitelisted_keys():
    t = _tunnel(extra_json='{"transport.useEncryption": true, "transport.bandwidthLimit": "1MB"}')
    p = tomllib.loads(render(_client(), _frps(), [t]).text)["proxies"][0]
    assert p["transport"]["useEncryption"] is True
    assert p["transport"]["bandwidthLimit"] == "1MB"


def test_tunnel_extra_json_unknown_key_rejected():
    from frp_plane.app.render import RenderError

    with pytest.raises(RenderError, match="白名单"):
        render(_client(), _frps(), [_tunnel(extra_json='{"bogusKey": 1}')])


def test_tunnel_to_def_roundtrip_fields():
    d = tunnel_to_def(_tunnel(custom_domains='["a.b"]', notes="n"))
    assert d["custom_domains"] == '["a.b"]' and d["enabled"] is True and d["notes"] == "n"


def test_cold_change_flags_restart_tunnel_change_does_not():
    rr = render(_client(), _frps(), [_tunnel()])
    assert rr.restart_required is False                      # no prev cold hash
    rr2 = render(_client(admin_port=7401), _frps(), [_tunnel()], prev_cold_hash=rr.cold_hash)
    assert rr2.restart_required is True                     # webServer port is cold-section
    # a tunnel-only change keeps the same cold hash
    rr3 = render(_client(), _frps(), [_tunnel(remote_port=16023)], prev_cold_hash=rr.cold_hash)
    assert rr3.restart_required is False and rr3.cold_hash == rr.cold_hash


def test_header_carries_context():
    text = render(_client(), _frps(), [_tunnel()]).text
    assert "client: node1" in text and "frps: local" in text and "frp: 0.72.1" in text
    assert "DO NOT EDIT BY HAND" in text
