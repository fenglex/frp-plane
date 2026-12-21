"""Security hardening (0.8.0): same-origin guard, per-IP login throttle, one-time token display,
password change hygiene, security headers, TLS helpers, scrypt bounds, strict installer parsing."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_web import ADMIN_PASS, _csrf, _login  # noqa: F401
from test_web import admin  # noqa: F401  (fixture shared with test_web)

CSRF_RE = re.compile(r'name="_csrf" value="([^"]+)"')


@pytest.fixture(autouse=True)
def _fast_throttle(monkeypatch):
    """No penalty sleeps in tests; fresh throttle state per test."""
    from frp_plane.web import pages

    monkeypatch.setattr(pages._THROTTLE, "delay", lambda: 0.0)
    pages._THROTTLE._fails.clear()
    pages._THROTTLE._blocked.clear()
    pages._THROTTLE._global.clear()
    yield
    pages._THROTTLE._fails.clear()
    pages._THROTTLE._blocked.clear()
    pages._THROTTLE._global.clear()


@pytest.fixture()
def ui(env, admin):
    from frp_plane.main import create_app

    app = create_app(init_db=False)
    with TestClient(app) as tc:
        yield tc



# ------------------------------------------------------------------ M1 same-origin
def test_cookie_api_writes_require_same_origin(ui, admin, setup):
    """A cookie session may only change state from the console's own origin; API keys are not
    browser-bound and stay unaffected."""
    service, client, _ = setup
    _login(ui, *admin)
    tunnel = service.tunnel_list(client.id)[0]
    url = f"/api/v1/tunnels/{tunnel.id}/enabled?value=true"   # idempotent write
    # same-origin page: browser sends Sec-Fetch-Site: same-origin (or nothing at all for scripts)
    for hdrs in ({}, {"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"},
                 {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}):
        r = ui.post(url, headers=hdrs, follow_redirects=False)
        assert r.status_code == 200 and r.json()["enabled"] is True, (hdrs, r.status_code, r.text)
    # cross-site and same-site (other port on the same host) pages are refused
    for hdrs in ({"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
                 {"Origin": "http://evil.example"}, {"Origin": "http://testserver:8080", "Sec-Fetch-Site": "same-site"}):
        r = ui.post(url, headers=hdrs, follow_redirects=False)
        assert r.status_code == 403, (hdrs, r.status_code)
        assert r.json()["detail"] == "cross_origin"
    r = ui.post(f"/api/v1/tunnels/{tunnel.id}/enabled?value=false", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and service.tunnel_get(tunnel.id).enabled is True
    # reads are fine either way (the response is already protected by CORS absence)
    assert ui.get("/api/v1/clients", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200


# ------------------------------------------------------------------ M3 login throttle
def test_login_throttle_is_per_ip_and_never_locks_the_account(ui, admin, monkeypatch):
    monkeypatch.setenv("FRP_PLANE_TRUST_PROXY", "1")
    a = {"X-Forwarded-For": "203.0.113.5"}
    b = {"X-Forwarded-For": "198.51.100.7"}
    for _ in range(5):
        r = ui.post("/login", data={"username": "admin", "password": "nope"}, headers=a)
        assert r.status_code == 200 and "用户名或密码错误" in r.text
    r = ui.post("/login", data={"username": "admin", "password": "nope"}, headers=a)
    assert r.status_code == 429 and "过于频繁" in r.text and "Retry-After" in r.headers
    # the account itself is fine: another IP (or the real operator) logs in normally
    r = ui.post("/login", data={"username": admin[0], "password": admin[1]}, headers=b, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    # a successful login clears the global penalty but not the blocked IP
    r = ui.post("/login", data={"username": "admin", "password": "nope"}, headers=a)
    assert r.status_code == 429
    # spoofing X-Forwarded-For is ignored unless the proxy is trusted
    monkeypatch.delenv("FRP_PLANE_TRUST_PROXY")
    r = ui.post("/login", data={"username": "admin", "password": "nope"}, headers=a)
    assert r.status_code == 200  # testclient's own IP is not blocked


def test_login_throttle_memory_is_bounded(ui, admin, monkeypatch):
    monkeypatch.setenv("FRP_PLANE_TRUST_PROXY", "1")
    from frp_plane.web import pages

    throttle = pages._THROTTLE
    throttle.MAX_IPS = 50
    for i in range(120):
        ui.post("/login", data={"username": "admin", "password": "nope"}, headers={"X-Forwarded-For": f"10.0.{i // 250}.{i % 250}"})
    assert len(throttle._fails) <= 50 and len(throttle._blocked) <= 50


# ------------------------------------------------------------------ M4 one-time token
def test_client_token_is_never_in_the_url(ui, admin, setup):
    service, client, _ = setup
    _login(ui, *admin)
    r = ui.post("/clients/new", data={
        "_csrf": _csrf(ui.get("/clients/new").text), "name": "box2", "grp": "default", "frp_version": "0.72.1",
        "os_arch": "linux_amd64", "admin_port": "7400", "admin_user": "frpadmin", "extra_json": "{}",
    }, follow_redirects=False)
    assert r.status_code == 303
    loc = r.headers["location"]
    assert re.fullmatch(r"/clients/\d+/created", loc), loc       # no ?token= in the URL
    page = ui.get(loc)
    assert page.status_code == 200
    tok = re.search(r"<pre class=\"code\">([A-Za-z0-9_-]{40,})</pre>", page.text).group(1)
    assert f"--token {tok}" in page.text and "install.sh" in page.text
    assert ui.get(loc).text.find(tok) == -1                      # shown exactly once
    assert service.client_get(client.id).name == "node1"          # sanity


def test_token_rotate_shows_once_and_invalidates_old(ui, admin, setup):
    service, client, old = setup
    _login(ui, *admin)
    r = ui.post(f"/clients/{client.id}/token", data={"_csrf": _csrf(ui.get(f"/clients/{client.id}").text)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/clients/{client.id}/created"
    tok = re.search(r"<pre class=\"code\">([A-Za-z0-9_-]{40,})</pre>", ui.get(r.headers["location"]).text).group(1)
    assert tok != old
    anon = TestClient(ui.app)
    assert anon.get("/api/v1/agent/desired", headers={"Authorization": f"Bearer {old}"}).status_code == 401
    assert anon.get("/api/v1/agent/desired", headers={"Authorization": f"Bearer {tok}"}).status_code == 200


# ------------------------------------------------------------------ M5 password change hygiene
def test_password_change_logs_out_other_sessions(ui, admin, env):
    from frp_plane.main import create_app

    _login(ui, *admin)
    other = TestClient(ui.app)
    _login(other, *admin)
    assert other.get("/").status_code == 200
    csrf = _csrf(ui.get("/settings").text)
    r = ui.post("/settings/password", data={"_csrf": csrf, "current_password": admin[1], "password1": "brand-new-pass-1",
                                            "password2": "brand-new-pass-1"}, follow_redirects=False)
    assert r.status_code == 303
    assert ui.get("/").status_code == 200                       # the changing session survives
    assert other.get("/", follow_redirects=False).status_code == 303  # the other one dies
    assert other.get("/", follow_redirects=False).headers["location"] == "/login?expired=1"
    r = other.post("/login", data={"username": "admin", "password": "brand-new-pass-1"}, follow_redirects=False)
    assert r.status_code == 303


def test_cli_passwd_resets_without_current_password(env, admin):
    from frp_plane.app import service
    from frp_plane.app.models import User
    from sqlalchemy import select

    with service.session_scope() as s:
        uid = s.scalar(select(User.id).where(User.username == "admin"))
    service.user_set_password("cli:passwd", uid, "reset-by-cli-1")     # current_password=None = shell privilege
    assert service.user_authenticate("admin", "reset-by-cli-1") is not None
    assert service.user_authenticate("admin", ADMIN_PASS) is None


# ------------------------------------------------------------------ headers / info leak
def test_security_headers_and_no_version_leak(ui):
    r = ui.get("/login")
    assert r.headers["content-security-policy"].startswith("default-src 'self'")
    assert "script-src 'self'" in r.headers["content-security-policy"] and "unsafe-inline" not in r.headers["content-security-policy"].split(";")[1]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin" and r.headers["cache-control"] == "no-store"
    assert "strict-transport-security" not in r.headers                 # plain http: no HSTS
    assert ui.get("/healthz").json() == {"status": "ok"}               # no version for anonymous callers
    assert ui.get("/static/app.js").headers.get("cache-control") != "no-store"


def test_hsts_only_over_https(env, admin):
    from frp_plane.main import create_app

    app = create_app(init_db=False)
    with TestClient(app, base_url="https://console.example") as tc:
        r = tc.get("/login")
        assert r.headers["strict-transport-security"] == "max-age=31536000"


def test_api_errors_do_not_leak_internals(ui, admin, setup, monkeypatch):
    service, client, _ = setup
    _login(ui, *admin)

    def boom(*a, **k):
        raise RuntimeError("sqlite3.OperationalError: /var/lib/frp-plane/console.db is locked")

    monkeypatch.setattr(service, "client_count", boom)
    r = TestClient(ui.app).get("/api/v1/healthz")                        # anonymous probe
    assert r.status_code == 200 and r.json() == {"status": "degraded", "detail": "database unavailable"}
    monkeypatch.setattr(service, "push_publish", boom)
    quiet = TestClient(ui.app, raise_server_exceptions=False)   # let the app's Exception handler answer
    quiet.cookies.update(ui.cookies)                                   # same browser session, quieter client
    r = quiet.post(f"/api/v1/clients/{client.id}/push")
    assert r.status_code == 500 and r.json() == {"code": 500, "message": "服务器内部错误", "detail": ""}


# ------------------------------------------------------------------ H1 TLS helpers
def test_ca_cert_endpoint_and_https_base(monkeypatch, tmp_path, env, admin):
    from frp_plane.app import service
    from frp_plane.main import create_app

    app = create_app(init_db=False)
    with TestClient(app) as tc:
        assert tc.get("/ca.crt").status_code == 404                  # no TLS configured
    pem = tmp_path / "cert.pem"
    pem.write_text("-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----\n")
    monkeypatch.setenv("FRP_PLANE_TLS_CERTFILE", str(pem))
    monkeypatch.setenv("FRP_PLANE_TLS_KEYFILE", str(tmp_path / "key.pem"))
    monkeypatch.delenv("FRP_PLANE_URL", raising=False)
    with TestClient(app, base_url="https://console.example") as tc:
        r = tc.get("/ca.crt")
        assert r.status_code == 200 and r.text == pem.read_text() and r.headers["content-type"].startswith("application/x-pem-file")
        # secure cookie + https install command
        r = tc.post("/login", data={"username": "admin", "password": ADMIN_PASS}, follow_redirects=False)
        assert r.headers["set-cookie"].lower().find("secure") >= 0
        client, _ = service.client_create("admin", name="tlsbox", frps_id=service.single_frps(env).id, frp_version="0.72.1")
        r = tc.post(f"/clients/{client.id}/token", data={"_csrf": _csrf(tc.get(f"/clients/{client.id}").text)}, follow_redirects=False)
        page = tc.get(r.headers["location"]).text
        assert "curl -fsSL https://console.example/install.sh" in page and "http://" not in page.split("install-cmd")[1].split("</pre>")[0]


def test_console_base_never_downgrades_to_http(env):
    from frp_plane.app import service

    class R:  # minimal request stand-in: behind a TLS-terminating proxy the app still sees http
        headers = {"host": "console.example:8443"}
        url = type("U", (), {"scheme": "http"})()
        base_url = "http://console.example:8443/"

    env.external_url = "http://console.example"                 # stale http URL: must not be handed out over TLS
    env.tls_certfile, env.tls_keyfile = "/x/cert.pem", "/x/key.pem"
    assert service.console_base(env, R) == "https://console.example:8443"
    env.external_url = "https://console.example"
    assert service.console_base(env, R) == "https://console.example"
    env.tls_certfile = env.tls_keyfile = ""
    assert service.console_base(env, R) == "https://console.example"
    env.external_url = ""                                         # plain http deployment: whatever the request used
    assert service.console_base(env, R) == "http://console.example:8443"


# ------------------------------------------------------------------ L1 public address config
def test_public_addr_env_overrides_and_settings_form(ui, admin, setup, monkeypatch):
    service, client, _ = setup
    from frp_plane.settings import load_settings

    monkeypatch.setenv("FRP_PLANE_PUBLIC_ADDR", "frps.example.com")
    _login(ui, *admin)
    frps = service.single_frps(load_settings())
    assert frps.public_addr == "frps.example.com"                     # env wins
    assert service.tunnel_endpoint(frps, service.tunnel_list(client.id)[0], load_settings()).startswith("frps.example.com:")
    monkeypatch.delenv("FRP_PLANE_PUBLIC_ADDR")
    html = ui.get("/settings").text
    r = ui.post("/settings/server", data={"_csrf": CSRF_RE.search(html).group(1), "public_addr": "tunnels.example.net", "vhost_http_port": "80",
                                          "vhost_https_port": "443"}, follow_redirects=False)
    assert r.status_code == 303
    assert service.frps_get(frps.id).public_addr == "tunnels.example.net" and service.frps_get(frps.id).vhost_http_port == 80
    r = ui.post("/settings/server", data={"_csrf": CSRF_RE.search(ui.get("/settings").text).group(1), "public_addr": "bad host!",
                                          "vhost_http_port": "80"}, follow_redirects=False)
    assert r.status_code == 303
    assert "公网地址必须是 IP 或域名" in ui.get("/settings").text and service.frps_get(frps.id).public_addr == "tunnels.example.net"


def test_public_ip_detection_only_over_https(monkeypatch):
    from frp_plane.app import service

    seen = []

    def fake_urlopen(url, *a, **k):
        seen.append(url)
        raise OSError("offline")

    import httpx

    monkeypatch.setattr(service, "_public_ip_cache", (0.0, ""))
    monkeypatch.setattr(httpx, "get", fake_urlopen)
    assert service.detect_public_ip() == ""
    assert seen == list(service._PUBLIC_IP_SERVICES) and all(u.startswith("https://") for u in seen)


# ------------------------------------------------------------------ L4 scrypt bounds
def test_verify_password_rejects_absurd_parameters():
    from frp_plane.app import auth

    h = auth.hash_password("right")
    assert auth.verify_password("right", h) and not auth.verify_password("wrong", h)
    assert h.startswith("scrypt$65536$8$1$")
    _algo, _n, _r, _p, salt, digest = h.split("$")
    for bad in (f"scrypt$1$8$1${salt}${digest}", f"scrypt$1073741824$8$1${salt}${digest}", f"scrypt$65536$0$1${salt}${digest}",
                f"scrypt$65536$8$64${salt}${digest}", "md5$1$2$3$4$5", "garbage"):
        assert auth.verify_password("right", bad) is False


# ------------------------------------------------------------------ L2 installer: strict env parsing
def _env_load_function() -> str:
    src = (Path(__file__).resolve().parents[1] / "src/frp_plane/deploy/install-client.sh").read_text()
    m = re.search(r"^env_load\(\) \{.*?^\}", src, re.S | re.M)
    assert m, "env_load() not found in install-client.sh"
    return m.group(0)


def test_install_client_env_load_rejects_shell_metacharacters():
    fn = _env_load_function()
    script = 'die(){ echo "DIE: $*" >&2; exit 1; }\n' + fn + "\n"

    def run(payload: str, tail: str) -> subprocess.CompletedProcess:
        cmd = script + f'printf "%s" "$1" > /tmp/_frpc_env_test; env_load /tmp/_frpc_env_test; {tail}'
        return subprocess.run(["bash", "-c", cmd, "bash", payload], capture_output=True, text=True)

    good = "CLIENT_NAME=box-1\nFRP_VERSION=0.72.1\nADMIN_PASSWORD=abcDEF123\nEXTRA=ignored\n"
    r = run(good, 'echo "$CLIENT_NAME/$FRP_VERSION/$ADMIN_PASSWORD/$EXTRA"')
    assert r.returncode == 0 and r.stdout.strip() == "box-1/0.72.1/abcDEF123/", r.stderr
    for payload in ("CLIENT_NAME=box; rm -rf /\n", "ADMIN_PASSWORD=$(id)\n", "CLIENT_NAME='quoted'\n", "CLIENT_NAME=`id`\n",
                    "ADMIN_PASSWORD=a\\b\n", "TOKEN=should-not-be-read\nADMIN_PORT=1;id\n"):
        r = run(payload, 'echo "$CLIENT_NAME"')
        assert r.returncode == 1 and "非法字符" in r.stderr, (payload, r)


def test_deploy_scripts_parse():
    dep = Path(__file__).resolve().parents[1] / "src/frp_plane/deploy"
    for name in ("install-client.sh", "install-server.sh"):
        r = subprocess.run(["bash", "-n", str(dep / name)], capture_output=True, text=True)
        assert r.returncode == 0, (name, r.stderr)


def _embedded_script(name: str, tag: str) -> str:
    src = (Path(__file__).resolve().parents[1] / "src/frp_plane/deploy/install-client.sh").read_text()
    m = re.search(rf'cat > "\$LIB_DIR/{name}" <<\'{tag}\'\n(.*?)\n{tag}\n', src, re.S)
    assert m, f"{name} heredoc not found"
    return m.group(1)


def test_agent_sh_is_init_agnostic():
    """agent.sh must go through svc.sh (systemd/procd), never call systemctl directly."""
    agent = _embedded_script("agent.sh", "AGENT_EOF")
    svc = _embedded_script("svc.sh", "SVC_EOF")
    assert "systemctl" not in agent, "agent.sh calls systemctl directly; use svc_is_running/svc_restart"
    assert 'svc.sh' in agent and 'svc_is_running' in agent and 'svc_restart' in agent
    # svc.sh covers both init systems
    assert "systemctl" in svc and "/etc/init.d/" in svc
    r = subprocess.run(["bash", "-n", "-"], input=agent, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    r = subprocess.run(["bash", "-n", "-"], input=svc, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_install_client_supports_procd():
    """OpenWrt/iStoreOS: installer detects init and installs procd init scripts + cron poll."""
    src = (Path(__file__).resolve().parents[1] / "src/frp_plane/deploy/install-client.sh").read_text()
    assert 'INIT=procd' in src and 'command -v systemctl' in src
    assert '/etc/init.d/frpc-' in src and 'procd_open_instance' in src
    assert '/etc/crontabs/root' in src


def test_install_client_sha_check_is_fail_closed():
    src = (Path(__file__).resolve().parents[1] / "src/frp_plane/deploy/install-client.sh").read_text()
    assert "控制台未返回有效的 sha256 校验和，拒绝安装" in src
    assert re.search(r'\[\[ "\$EXPECT_SHA" =~ \^\(\[0-9a-f\]\{64\}\)\$ \]\] \|\| die', src)


def test_no_inline_scripts_in_templates():
    """CSP is script-src 'self': no inline event handlers may creep back in."""
    tdir = Path(__file__).resolve().parents[1] / "src/frp_plane/templates"
    for p in tdir.rglob("*.html"):
        s = p.read_text()
        assert not re.search(r"\son[a-z]+\s*=", s), p
        assert "<script>" not in s.replace('<script src=', ""), p


def test_login_handler_is_sync_to_avoid_event_loop_dos():
    """Regression: login used async def with time.sleep(scrypt/throttle) blocking the loop.
    Sync route => FastAPI runs it in the threadpool; CPU/penalty sleeps no longer stall others."""
    import inspect

    from frp_plane.web import pages

    assert not inspect.iscoroutinefunction(pages.login_submit)


def test_default_listen_host_is_loopback(monkeypatch):
    """Secure default: serve binds 127.0.0.1 unless explicitly overridden."""
    from frp_plane.settings import load_settings

    monkeypatch.delenv("FRP_PLANE_LISTEN_HOST", raising=False)
    monkeypatch.delenv("FRP_PLANE_LISTEN_PORT", raising=False)
    s = load_settings()
    assert s.listen_host == "127.0.0.1" and s.listen_port == 18000
    monkeypatch.setenv("FRP_PLANE_LISTEN_HOST", "0.0.0.0")
    monkeypatch.setenv("FRP_PLANE_LISTEN_PORT", "18001")
    s = load_settings()
    assert s.listen_host == "0.0.0.0" and s.listen_port == 18001
    # install-server.sh defaults to loopback too
    src = (Path(__file__).resolve().parents[1] / "src/frp_plane/deploy/install-server.sh").read_text()
    assert 'HOST="${HOST:-127.0.0.1}"' in src
    assert 'HOST="${HOST:-0.0.0.0}"' not in src


def test_local_cli_runs_without_password(setup, monkeypatch):
    """Local CLI uses the implicit `cli` actor: no login/password prompt for reads or writes."""
    from typer.testing import CliRunner

    from frp_plane import cli

    service, client, _ = setup
    assert cli._actor() == "cli"
    runner = CliRunner()
    r = runner.invoke(cli.app, ["status"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(cli.app, ["client", "update", client.name, "--grp", "ops"])
    assert r.exit_code == 0, r.output
    assert service.client_get(client.id).grp == "ops"


def test_frps_default_port_is_8443(env, monkeypatch):
    """默认 serverPort（frps bindPort）为 8443；安装脚本默认值同步。"""
    from frp_plane.app import service
    from frp_plane.settings import load_settings

    monkeypatch.delenv("FRP_PLANE_FRPS_PORT", raising=False)
    frps = service.single_frps(load_settings())
    assert frps.port == 8443
    src = (Path(__file__).resolve().parents[1] / "src/frp_plane/deploy/install-server.sh").read_text()
    assert 'FRPS_PORT="${FRPS_PORT:-8443}"' in src


def test_frps_port_env_seeds_once_and_cli_update_persists(env, monkeypatch):
    """FRP_PLANE_FRPS_PORT 只初始化新记录；本机 CLI `frps set --port` 修改后持久生效，不会被旧 env 打回。"""
    from typer.testing import CliRunner

    from frp_plane import cli
    from frp_plane.app import service
    from frp_plane.settings import load_settings

    monkeypatch.setenv("FRP_PLANE_FRPS_PORT", "18443")
    frps = service.single_frps(load_settings())
    assert frps.port == 18443
    monkeypatch.setenv("FRP_PLANE_FRPS_PORT", "443")
    assert service.single_frps(load_settings()).port == 18443  # env does not override existing row

    r = CliRunner().invoke(cli.app, ["frps", "set", "--port", "9443"])
    assert r.exit_code == 0, r.output
    assert "已更新" in r.output
    assert service.frps_get(frps.id).port == 9443
    assert service.single_frps(load_settings()).port == 9443


def test_authenticated_web_settings_can_change_frps_port(ui, admin, setup):
    """Web panel writes are back: authenticated operator can edit serverPort; invalid value is rejected."""
    service, _client, _ = setup
    from frp_plane.settings import load_settings

    _login(ui, *admin)
    html = ui.get("/settings").text
    r = ui.post("/settings/server", data={"_csrf": CSRF_RE.search(html).group(1), "port": "9443",
                                          "public_addr": "", "vhost_http_port": "", "vhost_https_port": ""},
                follow_redirects=False)
    assert r.status_code == 303
    assert service.single_frps(load_settings()).port == 9443
    html = ui.get("/settings").text
    r = ui.post("/settings/server", data={"_csrf": CSRF_RE.search(html).group(1), "port": "70000",
                                          "public_addr": "", "vhost_http_port": "", "vhost_https_port": ""},
                follow_redirects=False)
    assert r.status_code == 303
    assert "port 必须是 1~65535 的端口" in ui.get("/settings").text
    assert service.single_frps(load_settings()).port == 9443
