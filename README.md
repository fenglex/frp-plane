# frp-plane

frp 的管理面（control plane）：集中管理 frpc 配置，浏览器里改隧道、验证、发布、回滚，
客户端机器上一条命令接入，之后配置改动自动下发、自动重载、自动自愈。数据面仍由原生
frp 承担，frp-plane 只是每个客户端机器上的一个 sidecar（frpc + agent）。

```
浏览器 ──HTTP──▶ frp-plane（服务端，默认仅监听 127.0.0.1:18000）◀──30s 轮询── agent（每台客户端机器）
                    │ 写 SQLite / 快照                    │ 渲染 config.toml
                    └── frp 发行包分发                     ▶ frpc（admin API: reload/verify/status）
 frpc ──长连接──▶ frps（原样使用，零改动）
```

核心语义：**控制台上的一切编辑都不会直接生效**——生效的唯一途径是 agent 在 ≤30s 内
拉到新的 desired 配置并 `frpc verify → reload`（冷段变更则重启 frpc）。因此不存在
「改了但忘了下发」的状态；回滚就是「把旧快照重新发布一遍」。

## 功能

- **单个 frps**：控制台只对接一个 frps 服务端，地址 / bindPort / token / 版本通过
  `FRP_PLANE_FRPS_*` 环境变量配置（首次启动写入数据库）；doctor 做 TCP 可达性检查；
  remotePort 唯一性在数据库层强制。
- **客户端管理**：名称、分组、frp 版本、admin 端口/账号密码；拉取 token 只存哈希；
  一键接入脚本（curl | bash）装好 frpc + agent + systemd 单元，幂等可重装。
- **隧道管理**：tcp/udp/http/https/stcp/sudp/xtcp/tcpmux 代理与 stcp/sudp/xtcp
  visitor；白名单内的扩展字段（transport.*、healthCheck.*、loadBalancer.*、
  metadatas.*、plugin 对象）原样透传。
- **发布/回滚**：每次发布先 `frpc verify --strict-config`，通过才生成快照并标记
  desired；重复发布同一内容直接拒绝；回滚选择任意历史快照，恢复隧道定义并发布新 rev。
- **状态三个独立维度**：agent 每个周期上报 applied 哈希 + frpc /api/status，控制台拆成
  **连接**（在线/离线，超过 `FRP_PLANE_OFFLINE_AFTER` 秒默认 90 无上报即离线）、
  **配置**（已同步 / 有改动未下发 / 待拉取 / 同步失败：applied 哈希与当前渲染、最近一次
  下发比对；改了隧道没点「下发」= 有改动未下发，文件被篡改或拉取失败 = 同步失败，下个
  周期自动重试）、**运行**（正常 / 代理异常 / frpc 未运行 / 无数据：进程在且所有代理
  running 才算正常）。离线的客户端保留最后一次的配置/运行结论。JSON API / CLI 仍给出
  旧的综合 `state`（ok/pending/drift/failed/offline，取最严重者）以兼容，`clients_by_dim`
  和每台客户端的 `conn_state/cfg_state/run_state` 是拆分值。
- **单账号**：只有一个 admin 账号，不开放注册/多用户。首次安装生成**随机初始密码**
  （安装脚本结尾打印一次，忘记可用 `frp-plane passwd` 重置），首次登录强制改密；
  scrypt（N=2^16）密码哈希；会话 cookie + per-session CSRF；改密需验旧密码并吊销其他会话；
  登录失败按**来源 IP** 限速（10 分钟 5 次 → 429），账号本身永不锁死。
- **传输安全**：控制台可直接以 HTTPS 运行（`--tls-cert/--tls-key` 或 `FRP_PLANE_TLS_*`），
  此时 Cookie 自动加 `Secure`、下发 HSTS、客户端安装命令自动切到 `https://`（控制台
  一旦启用 TLS 就拒绝生成 `http://` 接入命令，避免 token 明文过网）；`/ca.crt` 暴露服务端
  证书供客户端 `curl --ca` 校验自签证书。响应带 CSP（无内联脚本）、`X-Frame-Options: DENY`、
  `nosniff`、`Referrer-Policy: same-origin`，页面 `Cache-Control: no-store`。
- **JSON API 只认会话**：`/api/v1/*` 只接受浏览器登录会话，写操作要求同源（校验
  `Sec-Fetch-Site`/`Origin`），同机不同端口上的其他站点无法借管理员会话触发下发/回滚。
  **没有长期 API Key**（0.10.0 起移除）：它是唯一不过期、免同源校验的写凭据，且「只读」
  也能通过 `GET /clients/{id}/render` 拿到含 frps token 的完整配置；脚本自动化请走
  服务端本机 CLI（免密），或先登录再用会话调用。
- **版本与回滚**：每客户端固定保留最近 `FRP_PLANE_SNAPSHOT_KEEP`（默认 10）个
  配置快照，可在 UI/CLI 里回滚到任意保留版本；客户端列表展示 frpc 版本，frps 版本
  显示在页面页脚，心跳时间显示完整日期+时分秒。
- **frp 发行包**：从 GitHub Release 下载（校验 sha256）或离线 `frp import`；客户端
  安装时按 os/arch/version 从服务端下载对应二进制。

## 服务端一键部署

> 更完整的部署步骤（frps、反向代理 HTTPS、备份升级、故障排查等）见 [DEPLOY.md](DEPLOY.md)。

要求：Linux x86_64、systemd、Python ≥3.11、root。

```bash
bash src/frp_plane/deploy/install-server.sh \
    --frps-addr <FRPS_IP> --frps-port 8443 \
    --frps-token '<FRPS_TOKEN>' --frps-version 0.72.1
# 默认仅监听 127.0.0.1:18000；远程访问请用 SSH 隧道（见下），
# 如要让客户端直接访问并已有防火墙/反代保护：--host 0.0.0.0 --url http://<公网IP或域名>:18000
#      --data-dir /var/lib/frp-plane --no-fetch-frp
#      --tls-cert /path/cert.pem --tls-key /path/key.pem   # 控制台直接跑 HTTPS（推荐公网部署）
```

`--url` 与 `--frps-addr` 可省略：首次安装自动取本机**公网出口 IP**（依次询问 ip.sb / ifconfig.me /
myip.ipip.net，查不到退回本机网卡地址）。**重复执行即升级**：未传的参数沿用已有
`console.env` 里的值，不会把改过的配置打回默认。

脚本做完全部事情：建 `/opt/frp-plane/venv` 并安装本包 → 初始化数据库（首次启动
首次自动创建唯一管理员 admin，**初始密码随机生成并在脚本结尾打印一次**，
首次登录强制改密）→ 装 systemd 服务 `frp-plane`
并启动 → `/healthz` 健康检查 → 预取 frp 发行包（无外网时仅告警，之后可离线导入）。
幂等：重复执行即升级，自动迁移旧库（v1→v2 会删除审计表、只保留 admin 账号并把其
密码重置为 admin、标记首次登录强制改密；v3→v4 只是给 frps 记录补 `public_addr` / vhost
端口三列，不动数据）。

运维：

```bash
systemctl {status,restart} frp-plane
# CLI 管理命令需要先带上服务端的环境文件（数据目录等）：
set -a; . /opt/frp-plane/console.env; set +a
frp-plane frp list / frp fetch / frp import <tar.gz> / doctor
```

## 本机访问与 SSH 隧道

安装后默认只监听 `127.0.0.1:18000`，不直接暴露公网。服务端本机 CLI（`frp-plane ...`）
直接操作数据库，**无需输入管理员密码**；只有浏览器登录 Web 页面需要 admin 密码。

远程查看/使用面板可自行通过 SSH 隧道访问，例如在本机执行：

```bash
ssh -N -L 18000:127.0.0.1:18000 root@<服务器IP>
# 然后浏览器打开 http://127.0.0.1:18000/
```

若客户端也要通过隧道访问控制台（下载安装脚本、拉取配置），需在客户端侧连续保持 SSH 隧道
或自备反向代理/CDN，并把 `--url` 配成客户端可达的地址；只有在有防火墙或反代保护时才建议
显式传 `--host 0.0.0.0` 暴露 18000 端口。

## 客户端一键接入

1. 面板「客户端」→ 新建（选版本、admin 端口）→ 页面给出一条命令；
2. 到目标机器（root）执行，例如：

```bash
curl -fsSL https://console.example.com:18000/install.sh | bash -s -- \
    --console https://console.example.com:18000 --token <客户端token
# 服务端用自签/私有 CA 证书时追加：--ca /path/to/ca.crt   （证书可在控制台 /ca.crt 下载）
```

客户端 token 只在「新建客户端」成功页 / 重置 token 后的页面显示**一次**（不进 URL、不进
访问日志与浏览器历史）；忘了就重置 token。安装脚本把控制台返回的 bootstrap 严格按
`KEY=VALUE` 白名单解析（含引号/`$`/`;` 等字符直接拒绝），frp 包 sha256 缺失即拒装。

安装内容：`/usr/local/lib/frp-plane/<name>/frpc`（按需从服务端下载）、
`/etc/frp-plane/<name>.creds`（0600）、systemd 单元 `frpc-<name>.service` +
`frp-plane-agent-<name>.{service,timer}`（30s 周期）。幂等，重复执行即更新。
SELinux Enforcing 的机器上，如果 frpc 连接 frps 的端口被拒
（`dial tcp ...: permission denied`），要么给端口打标
（`semanage port -a -t <svc>_port_t -p tcp <port>`），要么临时 `setenforce 0` 验证。

## frps 从哪来？

frp-plane 不部署 frps——frps 按原有方式自行安装运行（ systemd / 裸进程 / k8s 均可）。
一个 frp-plane 对接一个 frps，在控制台的 `console.env` 里配置：

```
FRP_PLANE_FRPS_ADDR=1.2.3.4        # 客户端可访问的 frps 地址
FRP_PLANE_FRPS_PORT=8443           # frps bindPort（默认 8443；首次建记录用，之后用 CLI 修改）
FRP_PLANE_FRPS_TOKEN=xxxx          # 必须与 frps.toml 的 auth.token 一致
FRP_PLANE_FRPS_VERSION=0.72.1      # 显示在页脚
```

`install-server.sh` 对应参数：`--frps-addr --frps-port --frps-token --frps-version`；
`frp-plane frps show|set` 可查看/修改：`frp-plane frps set --port 8443` 修改的端口会持久生效（`FRP_PLANE_FRPS_PORT` 只用于首次写入数据库）；其余字段在对应环境变量非空时以环境变量为准。

**隧道远端地址**（客户端详情页隧道表里的「远端地址」列，一键复制，JSON API `GET /tunnels`
的 `endpoint` 字段）是站在「使用方」角度的完整地址：tcp/udp → `<frps 主机>:<remotePort>`，
http/https → `http(s)://<首个自定义域名>[:vhost 端口]`，tcpmux → 首个域名，visitor → 本地

「远端地址」用的服务端公网地址可在「设置 → 服务端」页配置（IP 或域名，也可用
`FRP_PLANE_PUBLIC_ADDR` 预置），未配置时依次：frps 公网地址 → frps 内网地址 → 自动探测
公网出口 IP（仅经 https 服务查询）。
`<bindAddr>:<bindPort>`；stcp/sudp/xtcp 代理本身没有可连地址（需要 visitor），显示为空。
其中 frps 主机按顺序取：`frp-plane frps set --public-addr` 指定的公网地址 → frps 地址本身
是公网 IP/域名 → 控制台 URL 的主机是公网 → 本机公网出口 IP（自动探测，缓存 10 分钟）。
frps 绑在内网/回环地址而客户端从外面连的场景，建议显式设置：

```bash
frp-plane frps set --public-addr <公网IP或域名> [--vhost-http-port 8080 --vhost-https-port 8443]
```

## CLI 速查

```
frp-plane init [--yes]                       # 初始化（建库、建管理员）
frp-plane serve [--host] [--port]            # 前台运行（systemd 用的是它；默认 127.0.0.1:18000）
frp-plane frps show|set [--addr A] [--port N] [--token T] [--version V]
                         [--public-addr H] [--vhost-http-port P] [--vhost-https-port P]
frp-plane client add <name> --version 0.72.1 [--frps local] [--print-token]
frp-plane client show <client>               # 含每条隧道的远端地址
frp-plane import <client> tunnels.json        # 整组替换隧道定义并下发（字段同 tunnel add）
frp-plane tunnel add <client> ssh --type tcp --local-port 22 --remote-port 16022
frp-plane push <client> [--note ...]         # 手动发布（平时 agent 自动同步，可不 push）
frp-plane verify <client>                    # 立即用 frpc verify 校验 desired
frp-plane status [client]                    # 状态总览
frp-plane history <client>                   # 发布/回滚/上报历史
frp-plane rollback <client> --snapshot N     # 回滚到快照
frp-plane frp fetch|import|list              # frp 发行包管理
frp-plane agent print|enable|disable         # 客户端 agent 的 systemd 单元
frp-plane doctor                             # 环境自检（目录/权限/frps可达/frp包）
```

## Agent API（供脚本对接）

全部挂在 `/api/v1/agent/*`，`Authorization: Bearer <拉取token>`（token 即身份，
只对应一个客户端）：

| 端点 | 说明 |
|---|---|
| `GET /info` | env 格式的 bootstrap 事实（名称/版本/admin 凭据） |
| `GET /desired` | 当前期望配置文本；`ETag`/`If-None-Match` 协商，未变返回 304；头里带 `X-Frp-Restart`（冷段变更需重启 frpc） |
| `GET /frp/{os_arch}/{version}` | 下载对应 frp 发行包 |
| `POST /report` | 上报：`X-Applied-Hash`、`X-Verify-Ok`、`X-Reload-Ok`、`X-Frpc-Running`、`X-Error-B64`…；body 为 frpc `/api/status` 原文 |

## JSON API

控制台的 JSON API 挂在 `/api/v1/*`，**只接受浏览器登录会话**（页面内的 fetch 使用；写操作
要求同源，跨站/同站不同端口的页面会被 403 `cross_origin`）。没有 API Key（0.10.0 起移除）。
脚本自动化推荐通过 SSH 执行服务端本机 CLI（免密，直接操作数据库）；确需走 HTTP 时先登录
拿会话 cookie：

```bash
curl -c jar -d "username=admin&password=…" http://127.0.0.1:18000/login
curl -b jar http://127.0.0.1:18000/api/v1/whoami     # {"user":"admin","role":"admin","auth":"session"}
```

| 端点 | 说明 |
|---|---|
| `GET /whoami` | 返回当前身份（`auth` 恒为 `session`） |
| `GET /clients` | 客户端列表（含状态、隧道数） |
| `POST /clients` | 新建客户端；响应里的 `token` 只出现这一次 |
| `POST /clients/{id}/token` | 重置客户端拉取 token（旧 token 立即失效） |
| `POST /clients/{id}/push?note=` | 渲染 → `frpc verify` → 快照 → 标记 desired |
| `POST /clients/{id}/rollback?snapshot=&note=` | 回滚到指定快照并发新 rev |
| `GET /clients/{id}/render` | 预览将要下发的配置文本（不落盘） |
| `GET /tunnels?client_id=` | 隧道列表（`endpoint` = 可直接使用的远端地址，可能为空串） |
| `POST /tunnels` / `PUT /tunnels/{id}` / `DELETE /tunnels/{id}` | 隧道增改删（改完需 push 才生效） |
| `POST /tunnels/{id}/enabled?value=true|false` | 启用 / 停用 |
| `GET /snapshots` / `GET /snapshots/{id}` | 快照列表 / 详情（含配置文本） |
| `GET /metrics` | 客户端状态计数 |

错误统一为 `{"detail": {"code", "message", "detail"}}`；Key 无效或已删除返回 **401**（不是 302）。
典型工作流：`GET /clients` 拿 id → `POST /tunnels` → `POST /clients/{id}/push` → 轮询
`GET /clients` 看 `state` 是否回到 `ok`。

## 数据与目录

- SQLite（WAL）：`<data>/console.db`——单进程设计，写串行化；每分钟自动备份到
  `<data>/backups/console-YYYYMMDD-HHMM.db`，保留 14 天。
- 快照：DB 为准，同时落 `<data>/snaps/<client>/<id>.toml`（0600）。
- frp 发行包：`<data>/bin/frp_<ver>_<os>_<arch>/` + `manifest.json`（sha256）。
- 环境变量见 `src/frp_plane/settings.py`（`FRP_PLANE_DATA_DIR`、`FRP_PLANE_URL`、
  `FRP_PLANE_OFFLINE_AFTER`、`FRP_PLANE_SECURE_COOKIE`、`FRP_PLANE_GITHUB_MIRROR`…）。

## 开发与测试

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest tests/        # 38 个单测：渲染/发布/回滚/状态机/agent API/Web
```

设计文档：`frp-plane-design.md`（含与实现的对应关系）。
