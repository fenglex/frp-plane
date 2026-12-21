# frp-plane 部署文档

本文档覆盖从零部署 frps、frp-plane 服务端、客户端接入，以及日常运维、升级、备份、反向代理和故障排查。

> 约定：命令中 `<CONSOLE_IP>`、`<FRPS_IP>`、`<FRPS_TOKEN>`、`<TOKEN>` 等尖括号内容请替换为实际值。
> 文中示例使用 `18000` 作为 frp-plane 端口、`8443` 作为 frps `bindPort`，可按需修改。

---

## 1. 架构与端口

```
浏览器 ──HTTP/HTTPS──▶ frp-plane（服务端，默认仅监听 127.0.0.1:18000）
                              ▲  │
                  30s 轮询    │  │ 写 SQLite / 快照 / frp 发行包
                              │  ▼
                    agent（每台客户端机器，systemd timer）──▶ frpc（本机 admin 端口）
                                                                    │
                                                                    ▼ 长连接
                                                                 frps（bindPort，默认 8443）
```

- **frp-plane**：控制面，只保存期望配置、生成 frpc 配置、保存快照、接收 agent 上报；不转发业务流量。
- **frps**：数据面服务端，独立运行，frp-plane 不负责安装或改配置；一个 frp-plane 只对接一个 frps。
- **agent + frpc**：每台客户端机器上的 systemd 定时任务（默认 30s）拉取期望配置，校验后 reload/重启 frpc 并回报状态。

| 组件 | 默认端口 | 说明 |
|---|---|---|
| frp-plane | TCP 18000（仅 127.0.0.1） | 浏览器面板 + 客户端 agent API（`/api/v1/agent/*`）；默认不对外监听 |
| frps | TCP 8443（默认） | frpc 长连接入口，需对客户端机器可达；实际值由 `frps.toml` 的 `bindPort` 决定 |
| frpc admin | TCP 7400/客户端 | 只监听 127.0.0.1，供 agent 调用 `reload` / `verify` / `api/status` |
| 业务隧道端口 | 自行配置 | 例如 SSH 映射到 frps 的 `16022`，需在 frps 或防火墙上放行 |
| frps dashboard | 127.0.0.1:7500（可选） | frps 自带只读面板，按需开启 |

**控制台不是配置改完立即生效**：编辑/保存只是修改期望配置；agent 下一次轮询（≤30s）拉取并生效。回滚是恢复所选快照的隧道定义并生成新的发布版本。

---

## 2. 前置条件

### 2.1 服务端机器

- Linux x86_64，systemd，root 权限。
- Python ≥ 3.11（脚本会自动探测 `python3.13` / `python3.12` / `python3.11` / `python3`；CentOS Stream 9 等默认 3.9 的发行版需先安装 python3.12/3.11）。
- 能访问 PyPI（安装 Python 依赖）；能访问 GitHub（预取 frp 发行包，可选，见 5.2 离线导入）。
- 建议至少 1 核 / 1GB 内存，数据目录预留 1GB 以上（主要是 frp 发行包和快照）。
- 控制台默认只监听 `127.0.0.1:18000`，浏览器通过 SSH 隧道访问；服务端本机 CLI 直接操作数据库、无需密码。
- 客户端机器需能访问控制台 URL（由你自己的 SSH 代理/反向代理提供）和 frps 端口（默认 8443）。

### 2.2 客户端机器

- Linux x86_64 或 arm64（根据选择的 `os_arch` 匹配 frp 发行包），root，systemd，curl、tar、sha256sum。
- 能访问控制台 URL（下载安装脚本、agent API、frp 发行包）和 frps 端口。

### 2.3 网络/防火墙

需放行：

- 管理入口：默认**不对外放行**，仅 `127.0.0.1:18000`；通过 `ssh -N -L 18000:127.0.0.1:18000 root@<CONSOLE_IP>` 访问即可。
- 客户端出站：能访问控制台 URL（可通过你自备的 SSH 代理/反向代理暴露）；如直接暴露 18000，需显式 `--host 0.0.0.0` 并在防火墙放行，公网强烈建议 HTTPS（`--tls-cert/--tls-key`）。
- 客户端到 frps：TCP `<frps bindPort>`（默认 8443）；以及你为业务隧道开放的 remotePort（如 16022）。

---

## 3. 部署 frps（独立组件，一次性）

frp-plane 不部署 frps。frps 沿用原有方式安装（systemd / 裸进程 / 容器 / k8s 均可），下面给出最小示例。

### 3.1 安装 frps

从 GitHub Release 下载 frp（示例版本 `0.72.1`）：

```bash
FRP_VER=0.72.1
ARCH=amd64   # arm64 机器改为 arm64
curl -fsSLO "https://github.com/fatedier/frp/releases/download/v${FRP_VER}/frp_${FRP_VER}_linux_${ARCH}.tar.gz"
tar xzf "frp_${FRP_VER}_linux_${ARCH}.tar.gz"
install -m 755 "frp_${FRP_VER}_linux_${ARCH}/frps" /usr/local/bin/frps
/usr/local/bin/frps --version
```

> 国内网络访问 GitHub 慢时，可在执行下载前设置代理或使用镜像；frp-plane 侧对应变量是 `FRP_PLANE_GITHUB_MIRROR`，只影响控制台下载 frp 包。

### 3.2 生成 token 并写 `frps.toml`

```bash
TOKEN=$(openssl rand -hex 24)
mkdir -p /etc/frp
cat > /etc/frp/frps.toml <<CONF
bindPort = 8443
# 若机器有多网卡/公网 NAT，按需设置 bindAddr
# bindAddr = "192.168.1.10"
auth.method = "token"
auth.token = "${TOKEN}"
# 可选：只读 dashboard
# webServer.addr = "127.0.0.1"
# webServer.port = 7500
# webServer.user = "admin"
# webServer.password = "change-me"
CONF
chmod 600 /etc/frp/frps.toml
echo "FRPS_TOKEN=$TOKEN"   # 记下 token，后面填到 frp-plane 的 FRP_PLANE_FRPS_TOKEN
```

> 关键注意点：
> - `bindAddr` 在公网 NAT 机器上应绑定内网网卡地址，不要盲目绑 `0.0.0.0` 导致端口冲突或不可达。
> - `auth.token` 是 frps 与所有 frpc 的共享认证密钥，必须与 frp-plane 的 `FRP_PLANE_FRPS_TOKEN` 完全一致。
> - 若在云厂商机器上遇到域名 SNI 拦截，请直接使用公网 IP 作为 `FRP_PLANE_FRPS_ADDR`。

### 3.3 systemd 启动 frps

```bash
cat > /etc/systemd/system/frps.service <<'UNIT'
[Unit]
Description=frp server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/frps -c /etc/frp/frps.toml
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now frps
systemctl status frps --no-pager
```

在客户端机器验证可达性：

```bash
nc -vz <FRPS_IP> 8443
```

---

## 4. 一键部署 frp-plane 服务端

### 4.1 获取代码

```bash
git clone https://github.com/fenglex/frp-plane.git /opt/frp-plane-src
cd /opt/frp-plane-src
```

或上传源码目录后直接执行其中的 `src/frp_plane/deploy/install-server.sh`。

### 4.2 执行一键安装脚本

在服务端机器以 root 执行：

```bash
bash src/frp_plane/deploy/install-server.sh \
  --url http://<CONSOLE_IP>:18000 \
  --port 18000 \
  --frps-addr <FRPS_IP> \
  --frps-port 8443 \
  --frps-token '<FRPS_TOKEN>' \
  --frps-version 0.72.1
```

常用参数：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--src <dir>` | 脚本所在仓库根目录 | 源码目录 |
| `--host <ip>` | `127.0.0.1` | 监听地址；默认仅本机，推荐 SSH 隧道/本机反代访问；确认有防火墙保护时再显式 `0.0.0.0` |
| `--port <port>` | `18000` | 控制台监听端口 |
| `--url <url>` | `http://<公网出口IP>:<port>` | 客户端可达的控制台 URL，用于生成接入命令（升级重跑沿用 `console.env` 旧值；启用 TLS 后必须/自动为 `https://`） |
| `--tls-cert` / `--tls-key` | 空 | 控制台直接以 HTTPS 运行（PEM 证书 + 私钥）；写入 `console.env` 的 `FRP_PLANE_TLS_CERTFILE/KEYFILE` |
| `--data-dir <dir>` | `/var/lib/frp-plane` | 数据目录（SQLite、快照、frp 包缓存） |
| `--frps-addr <addr>` | 首次安装 = 公网出口 IP | 客户端可访问的 frps 地址/IP/域名，写入客户端配置（升级重跑沿用旧值） |
| `--frps-port <port>` | `8443` | frps `bindPort`（首次创建 frps 记录时写入；之后用本机 `frp-plane frps set --port` 修改并持久生效） |
| `--frps-token <token>` | 空 | frps `auth.token`（必须与 frps 一致） |
| `--frps-version <ver>` | 同 `--frp-version`，默认 `0.72.1` | 仅用于页面页脚展示 |
| `--frp-version <ver>` | `0.72.1` | 预取的 frp 发行包版本 |
| `--no-fetch-frp` | 关闭 | 跳过预取 frp 发行包（离线环境用） |

脚本完成的事情：

1. 检查 root / systemd / Python ≥ 3.11；
2. 创建 `/opt/frp-plane/venv` 并安装当前包（需要访问 PyPI）；
3. 写入 `/opt/frp-plane/console.env`（权限 600）；**已存在时未传参数的项沿用旧值**；
4. 初始化数据库（`/var/lib/frp-plane/console.db`）：首次自动创建唯一管理员 admin，**初始密码随机生成、只在脚本结尾打印一次**（忘记/修改用 `frp-plane passwd`，无需旧密码），首次登录会提示到本机 CLI 改密；
5. 安装并启动 systemd 服务 `frp-plane.service`；
6. `/healthz` 健康检查；
7. 预取 frp 发行包到 `<data>/bin/`（失败只告警，不影响控制台启动）。

> 国内机器访问 PyPI 慢/失败时可指定镜像执行：
> ```bash
> PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ \
> bash src/frp_plane/deploy/install-server.sh ...
> ```
> 某些云厂商内网镜像 DNS 不解析（如 `mirrors.ivolces.com`），遇到 pip 解析失败同样换 `PIP_INDEX_URL`。

### 4.3 验证

```bash
systemctl status frp-plane --no-pager
curl -fsS http://127.0.0.1:18000/healthz
# {"status":"ok","version":"..."}
```

默认仅本机监听，用 SSH 隧道打开面板：

```bash
ssh -N -L 18000:127.0.0.1:18000 root@<CONSOLE_IP>
# 浏览器打开 http://127.0.0.1:18000/
```

用脚本结尾打印的初始密码登录，按提示修改密码（新密码至少 8 位；之后在「设置」页改密需输入
当前密码，改密后其他已登录会话全部失效）。Web 页面与 JSON API 在通过认证后可操作；
服务端本机执行 `frp-plane <命令>` 无需输入管理员密码。

### 4.4 配置 frps 地址/版本（单 frps）

frp-plane 只有一个 frps 服务端，其地址、端口、token、版本来自 `console.env`：

```bash
# /opt/frp-plane/console.env
FRP_PLANE_FRPS_ADDR=203.0.113.10
FRP_PLANE_FRPS_PORT=8443
FRP_PLANE_FRPS_TOKEN=<FRPS_TOKEN>
FRP_PLANE_FRPS_VERSION=0.72.1
```

- 首次启动/首次访问时按这些值创建唯一 frps 记录；之后 `FRP_PLANE_FRPS_PORT` 不再覆盖已有记录——端口用 `frp-plane frps set --port 8443` 修改并持久生效（默认 8443），其余非空环境变量仍覆盖库中对应字段。
- 修改后执行 `systemctl restart frp-plane` 生效；页面登录后，页脚会显示 `frps v<版本>`。
- frps 绑在内网/回环地址、而客户端从公网连时，再设置一个「公网地址」用于隧道远端地址的展示与复制
  （`frps set --public-addr`，只是数据库字段，不走环境变量）；http/https 隧道用非标 vhost 端口时一并设置：
  ```bash
  frp-plane frps set --public-addr 203.0.113.10 --vhost-http-port 8080 --vhost-https-port 8443
  ```
  不设置时按「frps 地址是公网 → 控制台 URL 主机 → 自动探测公网出口 IP」回退。
- 也可用 CLI 查看/修改（`port` 以数据库为准，修改后持久生效；其余字段环境变量优先于数据库，修改后建议同步 `console.env`）：

```bash
set -a; . /opt/frp-plane/console.env; set +a
/opt/frp-plane/venv/bin/frp-plane frps show
/opt/frp-plane/venv/bin/frp-plane frps set --addr 203.0.113.10 --port 8443 --token '<FRPS_TOKEN>' --version 0.72.1
```

> 注意：`install-server.sh` 重复执行会重写 `console.env`，升级/重装时请再次带上 `--frps-*` 参数，避免配置被清空（已有数据库记录在空值下仍保留，但显式传参更稳妥）。

---

## 5. 客户端一键接入

### 5.1 在面板创建客户端

1. 登录控制台 → 「客户端」→ 「+ 新建客户端」。
2. 填写：名称（小写字母/数字/短横线）、分组、frp 版本（需与服务端已预取的版本匹配，如 `0.72.1`）、系统/架构（如 `linux_amd64`）、admin 端口（默认 `7400`）。
3. 提交后页面显示该客户端专属的**拉取 token** 和一条接入命令（token 只显示一次，请立即使用或妥善保存；丢失只能重新生成/换 token）。

### 5.2 在目标机器执行接入命令

普通联网环境：

```bash
curl -fsSL http://<CONSOLE_IP>:18000/install.sh | bash -s -- \
  --console http://<CONSOLE_IP>:18000 \
  --token <TOKEN>
# 控制台启用 TLS（推荐）：把上面两处 http:// 换成 https://；
# 自签/私有 CA 证书再加  --ca /path/to/ca.crt   （服务端证书可从 https://<CONSOLE>/ca.crt 取）
```

脚本可选参数：

| 参数 | 说明 |
|---|---|
| `--console <url>` | 控制台地址，必填 |
| `--token <token>` | 客户端拉取 token，必填 |
| `--interval <秒>` | agent 轮询周期，默认 `30` |
| `--force` | 删除已有本地配置后重新拉取（本地配置损坏时用） |
| `--uninstall <客户端名>` | 卸载客户端（服务、timer、本地文件）；控制台记录需在面板删除 |

接入脚本做的事情：

1. 调用 `GET /api/v1/agent/info` 校验 token，获取客户端名称/frp 版本/admin 端口等元数据；
2. 从控制台下载对应平台 frpc 发行包（带 `X-Sha256` 校验）；
3. 安装共享 agent 脚本与 systemd 单元；
4. 立即执行第一轮：拉期望配置 → `frpc verify` → 原子写配置 → `frpc reload`（冷段变化则 `systemctl restart frpc-<name>`）→ 上报状态。

安装后的文件路径：

| 路径 | 内容 |
|---|---|
| `/usr/local/lib/frp-plane/<name>/frpc` | frpc 二进制 |
| `/usr/local/lib/frp-plane/agent.sh` | 共享 agent 脚本 |
| `/etc/frp-plane/<name>.creds` | console 地址与 client token（0600） |
| `/var/lib/frp-plane/<name>/config.toml` | 当前生效配置 |
| `/var/lib/frp-plane/<name>/agent.log` | agent 日志 |
| `/etc/systemd/system/frpc-<name>.service` | frpc 服务 |
| `/etc/systemd/system/frp-plane-agent-<name>.service` | 单轮 agent |
| `/etc/systemd/system/frp-plane-agent-<name>.timer` | 默认 30s 定时器 |

### 5.3 验证接入

在面板客户端详情页查看状态与心跳；或在客户端机器：

```bash
systemctl status frpc-<name> frp-plane-agent-<name>.timer --no-pager
journalctl -u frp-plane-agent-<name>.service -n 50 --no-pager
tail -n 50 /var/lib/frp-plane/<name>/agent.log
```

状态是三个独立维度，一台客户端同时显示三个徽章：

| 维度 | 取值 | 含义 |
|---|---|---|
| 连接 | 在线 / 离线 | 超过 `FRP_PLANE_OFFLINE_AFTER`（默认 90 秒）无上报即离线；离线时保留下面的最后结论 |
| 配置 | 已同步 | 客户端运行的 = 控制台当前渲染 = 最近一次下发 |
| | 有改动未下发 | 隧道/frps 改了但没点「下发」（agent 已在跑新渲染，但没存快照/校验） |
| | 待拉取 | 从未应用过任何配置，等 agent 下次拉取 |
| | 同步失败 | 应用的既不是当前渲染也不是最近一次下发（手工改过文件、verify/reload 出错），下个周期自动重试 |
| 运行 | 正常 / 代理异常 / frpc 未运行 / 无数据 | frpc 进程在且所有期望代理 running 才正常 |

JSON API `/api/v1/clients` 的 `conn_state / cfg_state / run_state` 与 `/api/v1/metrics` 的
`clients_by_dim` 是拆分值；旧的汇总 `state`（`ok/pending/drift/failed/offline`）与
`clients_by_state` 仍保留给已有脚本。`frp-plane status` 也会打印三列。

### 5.4 离线/无外网的 frp 发行包

服务端无法访问 GitHub 时，`install-server.sh` 的预取步骤会告警但不影响控制台运行。此时可手工导入发行包：

```bash
# 在有网的机器下载官方 frp_<ver>_<os>_<arch>.tar.gz，传到服务端后：
set -a; . /opt/frp-plane/console.env; set +a
/opt/frp-plane/venv/bin/frp-plane frp import /path/to/frp_0.72.1_linux_amd64.tar.gz
/opt/frp-plane/venv/bin/frp-plane frp list
```

之后客户端安装脚本即可从控制台下载对应包。也可通过 `FRP_PLANE_GITHUB_MIRROR` 指定 GitHub 下载镜像后执行 `frp fetch <version>`。

---

## 6. 客户端与隧道管理

### 6.1 新建隧道

面板进入客户端详情 → 「新建隧道」：

- 方向：`proxy`（代理：把服务端流量转到客户端本地服务）或 `visitor`（访问端：从本机去连别人的 stcp/sudp/xtcp 代理）。
- 协议类型：`tcp / udp / http / https / stcp / sudp / xtcp / tcpmux`。
- 页面右侧会随「方向 + 协议类型」自动展开对应字段说明和生成的 `frpc.toml` 片段，包含必填项、示例和注意事项。
- `remotePort` 在 frps 上全局唯一，不能与其他客户端冲突；HTTP/HTTPS/TCMPX 需配置自定义域名或子域名。
- 高级参数（JSON）只允许白名单扩展字段：`transport.*`、`healthCheck.*`、`loadBalancer.*`、`metadatas.*`、`plugin` 等，原样透传到 `[[proxies]]` / `[[visitors]]`。

修改隧道后无需点“下发”？发布策略以页面提示为准：新建/编辑/启停隧道只是更新期望配置，agent 会在下一个轮询周期自动拉取；也可以通过客户端详情的「下发配置」立即发布，或使用 CLI `push`。

### 6.2 发布与回滚

- 每次发布先执行 `frpc verify --strict-config`，通过才生成快照并记录发布；
- 快照保存在 DB 与 `<data>/snaps/<client>/<id>.toml`（0600），每个客户端默认保留最近 `FRP_PLANE_SNAPSHOT_KEEP=10` 个；
- 历史快照在「快照」页按客户端筛选查看，进入快照详情可回滚（恢复当时的隧道定义并重新下发新版本）；
- 已移除客户端详情页的回滚列表，回滚入口统一在快照详情页。

### 6.3 重新安装 / 更换 token / 卸载

- 重装/更新 agent：重新执行原接入命令（幂等）；token 变化时用新 token 重新执行即可。
- 本地配置损坏强制重拉：`... | bash -s -- --console <url> --token <token> --force`。
- 卸载客户端：

```bash
curl -fsSL http://<CONSOLE_IP>:18000/install.sh | bash -s -- \
  --console http://<CONSOLE_IP>:18000 --uninstall <客户端名>
```

> 卸载脚本不会删除控制台数据库中的客户端记录；请在面板中删除该客户端。

### 6.4 设置页：改密

登录后点右上角导航栏的「设置」：

- **修改密码**：至少 8 位，改完当前会话仍然有效。

「设置」页只有这一项。**API Key 已在 0.10.0 移除**：升级到 0.10.0 时迁移会直接删除 `apikey`
表（里面存的 Key 哈希一并清除），此前创建的 Key 立即失效。`/api/v1/*` 只认浏览器登录会话；
脚本自动化请走服务端本机 CLI，或先登录再用会话 cookie 调用。端点清单见 README「JSON API」一节。

---

## 7. 配置项（服务端 `console.env`）

`/opt/frp-plane/console.env` 权限为 600，由 systemd `EnvironmentFile` 加载。完整变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `FRP_PLANE_DATA_DIR` | `/var/lib/frp-plane` | 数据目录（SQLite、快照、frp 包、staging） |
| `FRP_PLANE_URL` | 空（回退请求 Host） | 对外访问的控制台 base URL，用于生成接入命令 |
| `FRP_PLANE_LISTEN_HOST` | `127.0.0.1` | 监听地址（`frp-plane serve`）；默认仅本机，远程经 SSH 隧道/反代 |
| `FRP_PLANE_LISTEN_PORT` | `18000` | 监听端口 |
| `FRP_PLANE_SESSION_IDLE_MINUTES` | `15` | 页面会话空闲超时（分钟） |
| `FRP_PLANE_OFFLINE_AFTER` | `90` | 超过多少秒无 agent 上报判 offline |
| `FRP_PLANE_SECURE_COOKIE` | `0` | 置 `1` 时 Cookie 仅 HTTPS 发送（配合反代 TLS；控制台自带 TLS 时自动开启） |
| `FRP_PLANE_TLS_CERTFILE` / `FRP_PLANE_TLS_KEYFILE` | 空 | 控制台直接以 HTTPS 运行（PEM 证书/私钥），同时自动：Secure Cookie、HSTS、接入命令切 https |
| `FRP_PLANE_PUBLIC_ADDR` | 空 | frps 公网地址（IP 或域名）预设值；页面「设置 → 服务端」可改 |
| `FRP_PLANE_LOGIN_MAX_FAILURES` | `5` | 连续登录失败次数上限 |
| `FRP_PLANE_LOGIN_LOCK_SECONDS` | `600` | 登录失败锁定时长（秒） |
| `FRP_PLANE_SNAPSHOT_KEEP` | `10` | 每客户端保留快照数量 |
| `FRP_PLANE_GITHUB_MIRROR` | 空 | `https://github.com/` 前缀的镜像地址，用于下载 frp 发行包 |
| `FRP_PLANE_GITHUB_API` | `https://api.github.com` | GitHub API 地址（镜像/代理场景） |
| `FRP_PLANE_FRPS_ADDR` | 空 | 单 frps 地址（客户端可访问 IP/域名） |
| `FRP_PLANE_FRPS_PORT` | `0`（未设置，记录默认 8443） | frps `bindPort`；仅首次创建记录时写入，之后用 `frp-plane frps set --port` 修改 |
| `FRP_PLANE_FRPS_TOKEN` | 空 | frps `auth.token`（与 frps.toml 一致） |
| `FRP_PLANE_FRPS_VERSION` | 空 | frps 版本展示（页面页脚） |

修改 `console.env` 后：

```bash
systemctl restart frp-plane
systemctl status frp-plane --no-pager
```

> `FRP_PLANE_FRPS_*` 非空字段（`FRP_PLANE_FRPS_PORT` 除外）在每次读取配置时会覆盖数据库中的唯一 frps 记录；不想被环境变量覆盖时，请从 `console.env` 删除对应行。`FRP_PLANE_FRPS_PORT` 只在首次创建记录时生效，之后请用本机 `frp-plane frps set --port <端口>` 修改。

---

## 8. 反向代理与 HTTPS（推荐生产使用）

生产环境建议仅暴露 80/443，把 18000 放在内网或本机反代后面，并启用 HTTPS + `FRP_PLANE_SECURE_COOKIE=1`。

### 8.1 Nginx 示例

```nginx
server {
    listen 443 ssl;
    server_name console.example.com;

    ssl_certificate     /etc/nginx/ssl/fullchain.pem;
    ssl_certificate_key /etc/nginx/ssl/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:18000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

控制台默认已仅本机监听（`127.0.0.1`；如曾改过请设回 `--host 127.0.0.1` 或 `console.env` 中 `FRP_PLANE_LISTEN_HOST=127.0.0.1`），并设置：

```
FRP_PLANE_URL=https://console.example.com
FRP_PLANE_SECURE_COOKIE=1
FRP_PLANE_TRUST_PROXY=1      # 登录限速按 X-Forwarded-For 里的真实来源 IP 计数
```

### 8.0 控制台自带 TLS（没有反代 / 内网使用）

不想装 Nginx 时直接给控制台证书，监听端口改成 443（或 8443）：

```bash
FRP_PLANE_TLS_CERTFILE=/etc/frp-plane/cert.pem
FRP_PLANE_TLS_KEYFILE=/etc/frp-plane/key.pem
FRP_PLANE_URL=https://console.example.com:8443
```

- 证书可用 Let's Encrypt（有域名）或 `openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=<域名或IP>" -keyout key.pem -out cert.pem` 自签；
- 启用后自动：Cookie 加 `Secure`、响应加 `Strict-Transport-Security`、客户端接入命令切换为 `https://`；
- 自签/私有 CA 时客户端接入命令末尾追加 `--ca /path/to/ca.crt`，证书可从 `https://<CONSOLE>/ca.crt` 下载（无 TLS 时该地址 404）；
- 公网部署务必配合 TLS：客户端接入链路（`install.sh` → bootstrap → frp 包）会把客户端 token 和 frps token 明文下发，HTTP 下等于对路上所有人可见。

> 客户端接入命令和 agent API 都走 `FRP_PLANE_URL`，反代需同时转发 `/install.sh`、`/api/v1/agent/*`、`/static/*` 和页面路由。

### 8.2 Caddy 示例

```caddy
console.example.com {
    reverse_proxy 127.0.0.1:18000
}
```

---

## 9. 防火墙与 SELinux

### 9.1 firewalld（CentOS / RHEL / Rocky）

```bash
firewall-cmd --permanent --add-port=18000/tcp   # 控制台（或仅内网/反代时不开放公网）
firewall-cmd --permanent --add-port=8443/tcp    # frps bindPort（默认）
firewall-cmd --permanent --add-port=16022/tcp   # 示例业务隧道端口
firewall-cmd --reload
```

### 9.2 ufw（Ubuntu / Debian）

```bash
ufw allow 18000/tcp
ufw allow 8443/tcp
ufw allow 16022/tcp
```

### 9.3 SELinux

客户端机器若启用了 SELinux Enforcing，frpc 连接某些非标准端口可能被拒（`dial tcp ...: permission denied`）：

```bash
semanage port -a -t <svc>_port_t -p tcp <port>
# 或临时验证：
setenforce 0
```

按实际协议选择 SELinux 端口类型（如 `ssh_port_t`、`http_port_t`、`unreserved_port_t`），永久生效后 `setenforce 1` 恢复。

---

## 10. 运维

### 10.1 服务管理

```bash
systemctl status frp-plane --no-pager
systemctl restart frp-plane
journalctl -u frp-plane -n 100 --no-pager      # 服务日志
journalctl -u frp-plane -f
```

### 10.2 数据目录与备份

默认 `<data>` = `/var/lib/frp-plane`：

```
console.db                  SQLite 主库（WAL）
console.db-wal / console.db-shm
backups/console-YYYYMMDD-HHMM.db   每分钟自动备份，保留 14 天
snaps/<client>/<id>.toml   快照文本（DB 为准，同时落盘）
bin/frp_<ver>_<os>_<arch>/  frp 发行包缓存
bin/manifest.json          包校验清单
staging/                   导入临时目录
```

- 数据库是唯一事实来源，建议定期备份整个数据目录或至少 `console.db` + `snaps/` + `backups/`。
- 恢复：停止服务 → 恢复 `console.db`（注意删除残留的 `-wal/-shm`）→ 启动服务。
- 需要保留数据升级时不要删除 `/var/lib/frp-plane`。

### 10.3 升级服务端

```bash
cd /opt/frp-plane-src && git pull
bash src/frp_plane/deploy/install-server.sh      # 不带参数：沿用已有 console.env 的全部配置
```

脚本是幂等的：更新代码、依赖和 systemd 配置，不删除数据库与数据目录；未传的参数沿用已有
`console.env`（0.7.0 之前重跑会把端口等打回默认值，升级到 0.7.0 后无需再重复传参）。

> 如使用本地修改/私有部署，也可只同步 Python 包到 venv 的 site-packages 后 `systemctl restart frp-plane`。

### 10.4 离线升级 frp 发行包

```bash
set -a; . /opt/frp-plane/console.env; set +a
/opt/frp-plane/venv/bin/frp-plane frp fetch 0.72.1       # 联网时
/opt/frp-plane/venv/bin/frp-plane frp import /path/frp_0.72.1_linux_amd64.tar.gz
```

### 10.5 CLI 速查

CLI 需要服务端环境文件：

```bash
set -a; . /opt/frp-plane/console.env; set +a
CLI=/opt/frp-plane/venv/bin/frp-plane

$CLI doctor                                     # 目录/权限/frps 可达性/frp 包自检
$CLI status                                     # 客户端状态总览
$CLI status <client>
$CLI frps show
$CLI frps set --addr <FRPS_IP> --port 8443 --token '<FRPS_TOKEN>' --version 0.72.1
$CLI frps set --public-addr <公网IP或域名>    # 隧道「远端地址」用的主机（可选）
$CLI client show <client>                     # 每条隧道一行：本地 -> 远端地址
$CLI import <client> tunnels.json             # 整组替换隧道定义并下发（字段同 tunnel add）
$CLI client add --name <name> --frp-version 0.72.1   # 可选 --frps、--grp、--os-arch、--admin-port、--notes
$CLI tunnel add --client <client> --name <name> --type tcp --local-port 22 --remote-port 16022
$CLI push <client> --note "说明"                # 手动发布（平时可交给 agent 自动拉取）
$CLI verify <client>
$CLI history <client>
$CLI rollback <client> --snapshot <id>
$CLI frp fetch 0.72.1 | frp import <tar.gz> | frp list
$CLI agent print <client>                       # 打印客户端接入/agent 相关命令
```

> CLI 用于应急/自动化；日常操作优先用浏览器面板。CLI 修改后也要等 agent 下一轮（≤30s）生效，或使用 `push`。

---

## 11. 故障排查

### 11.1 控制台访问不了

```bash
systemctl status frp-plane --no-pager
journalctl -u frp-plane -n 100 --no-pager
curl -v http://127.0.0.1:18000/healthz
ss -lntp | grep 18000
```

- 端口未监听：检查 `console.env` 的 `FRP_PLANE_LISTEN_HOST/PORT` 和 systemd 状态。
- 健康检查正常但外网访问不了：检查防火墙/安全组/反向代理。
- 登录被锁：等待 `FRP_PLANE_LOGIN_LOCK_SECONDS`（默认 600 秒）或重启服务后重试；初始账号就是 `admin / admin`，登录后应马上改密。

### 11.2 客户端一直 offline / pending

在客户端机器检查：

```bash
systemctl status frpc-<name> frp-plane-agent-<name>.timer --no-pager
tail -n 100 /var/lib/frp-plane/<name>/agent.log
curl -v -H "Authorization: Bearer <TOKEN>" http://<CONSOLE_IP>:18000/api/v1/agent/info
```

常见原因：

- 客户端无法访问 `<CONSOLE_IP>:18000`（网络/防火墙/地址填错）；
- token 失效/客户端名不匹配（重新在面板生成 token 并重跑接入命令）；
- 控制台 URL 使用了不可达的域名；
- 时间漂移或 systemd timer 未启动（`systemctl start frp-plane-agent-<name>.timer`）。

### 11.3 frpc 连不上 frps

```bash
# 客户端机器：
nc -vz <FRPS_IP> <FRPS_PORT>
journalctl -u frpc-<name> -n 100 --no-pager
```

- token 不一致：核对 `FRP_PLANE_FRPS_TOKEN` 与 `frps.toml` 的 `auth.token`，修改后重启控制台并重新发布/重载客户端。
- 端口不通：检查 frps 服务、防火墙/安全组、frps 的 `bindAddr`/`bindPort`。
- 域名 SNI 被链路拦截：改用 IP 作为 `FRP_PLANE_FRPS_ADDR`。
- remotePort 冲突：每个隧道在 frps 上全局唯一，修改或删除冲突隧道。

### 11.4 frp 包下载失败

- 服务端执行 `frp list` 看是否已缓存目标版本；
- 无外网时用 `frp import` 导入官方 tar.gz；
- 有代理/镜像时在 `console.env` 设置 `FRP_PLANE_GITHUB_MIRROR` 后重启，再执行 `frp fetch <version>`；
- 安装脚本下载客户端 frpc 失败时，检查控制台日志与 `/api/v1/agent/frp/<os>/<arch>/<version>` 是否可达（客户端需带 token 访问）。

### 11.5 页面样式/脚本异常

刷新页面强制清理缓存（静态资源带 `?v=` 版本号）；由反代缓存导致时清理反代缓存或禁用对 `/static/` 的长缓存。

### 11.6 客户端手动自检

```bash
# 在客户端机器直接触发一轮 agent（以 systemd timer 之外的方式）
/usr/local/lib/frp-plane/agent.sh <name>
echo $?
tail -n 100 /var/lib/frp-plane/<name>/agent.log

# 查看当前配置与 frpc 校验
/usr/local/lib/frp-plane/<name>/frpc verify -c /var/lib/frp-plane/<name>/config.toml --strict-config

# 强制重拉配置（清掉旧配置）
curl -fsSL http://<CONSOLE_IP>:18000/install.sh | bash -s -- \
  --console http://<CONSOLE_IP>:18000 --token <TOKEN> --force
```

> 不要在客户端手工修改 `config.toml`：下一次轮询会被期望配置覆盖；如需持久修改，请到控制台编辑隧道并等待下发。

---

## 12. 安全建议

- 首次登录立即修改 `admin/admin` 默认密码；关闭或限制控制台端口暴露范围（仅内网/VPN 或反代 HTTPS）。
- `FRP_PLANE_FRPS_TOKEN` 与 `frps.toml` 的 `auth.token` 使用足够长的随机值（如 `openssl rand -hex 24`），并妥善保存 `console.env`（600）。
- 客户端拉取 token 只存哈希，请像密码一样对待客户端 `.creds`；泄露后在面板更换 token 并重跑接入命令。
- 生产环境使用 HTTPS，并设置 `FRP_PLANE_SECURE_COOKIE=1`；反代场景控制台只监听 `127.0.0.1`。
- 限制控制台机器和数据目录访问权限；定期备份 `console.db` 与快照。
- 遵循最小暴露原则：frps 仅放行所需 `bindPort` 与业务隧道端口，frps dashboard 仅监听 `127.0.0.1` 或关闭。

---

## 13. 部署检查清单

- [ ] frps 已安装并运行，`frps.toml` 的 `bindPort`/`auth.token` 已知悉；
- [ ] frp-plane 已一键安装，`/healthz` 返回 ok；
- [ ] `console.env` 中 `FRP_PLANE_URL`、`FRP_PLANE_FRPS_ADDR/PORT/TOKEN/VERSION` 正确；
- [ ] 防火墙已放行 18000、frps bindPort、业务隧道端口；
- [ ] 浏览器可登录并已修改 admin 密码；
- [ ] 面板新建客户端并成功执行接入命令，客户端状态为 `ok`；
- [ ] 测试一条隧道（如 SSH 映射）实际可连通；
- [ ] 已配置数据备份（`console.db` + `snaps/`）；
- [ ] 生产环境已上 HTTPS 并开启 `FRP_PLANE_SECURE_COOKIE=1`。
