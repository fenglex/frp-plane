#!/usr/bin/env bash
# =============================================================================
# frp-plane 服务端一键安装（在控制台服务器上以 root 执行）
#
#   bash deploy/install-server.sh [--src /path/to/frp] [--port 18000] [--host 127.0.0.1]
#                                 [--url https://frp.example.com] [--data-dir /var/lib/frp-plane]
#                                 [--public-addr 1.2.3.4|frp.example.com] [--no-fetch-frp]
#                                 [--frps-addr 1.2.3.4] [--frps-port 8443] [--frps-token TOKEN]
#                                 [--frps-version 0.72.1]
#                                 [--tls-cert /path/fullchain.pem --tls-key /path/privkey.pem] | [--self-signed]
#
#   --url / --frps-addr / --public-addr 省略时：首次安装自动取公网出口 IP（查不到退回本机网卡地址）。
#   --tls-cert/--tls-key：已有证书（如 Let's Encrypt），控制台以 https 提供服务；--url 省略时按 https 生成。
#   --self-signed：用 openssl 自签一张证书（CN/SAN = 公网 IP 或 --url 的域名），适合没有域名的场景；
#                  客户端接入命令需按页面提示额外带 --ca（控制台 /ca.crt 可下载）。
#   --public-addr：隧道对外地址（IP 或域名），写入 frps 的 public_addr；省略时控制台自动探测公网出口 IP。
#
# 步骤：检查依赖 → 建 venv 并安装本包 → 写环境文件 → 初始化数据库（建管理员，
# 打印一次性随机初始密码）→ 装 systemd 服务（含加固项）并启动 → 健康检查 → （可选）预取 frp 发行包。
# 幂等：重复执行只做升级，不覆盖已有数据库与密钥；console.env 已存在时未传的参数沿用旧值。
# =============================================================================
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"   # 仓库根（脚本在 src/frp_plane/deploy/）
INSTALL_DIR=/opt/frp-plane
ENV_FILE="$INSTALL_DIR/console.env"
TLS_DIR=/etc/frp-plane/tls
FETCH_FRP=1
SELF_SIGNED=0
# 未显式传入的参数：已有 console.env 时沿用其中的值（升级重跑不会把改过的配置打回默认值），
# 否则用内置默认值。变量先置空，解析完参数再回填。
PORT=""; HOST=""; PUBLIC_URL=""; DATA_DIR=""; FRPS_ADDR=""; FRPS_PORT=""; FRPS_TOKEN=""; FRP_VERSION=""; FRPS_VERSION=""
TLS_CERT=""; TLS_KEY=""; PUBLIC_ADDR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --src) SRC_DIR="${2:?}"; shift 2 ;;
    --port) PORT="${2:?}"; shift 2 ;;
    --host) HOST="${2:?}"; shift 2 ;;
    --url) PUBLIC_URL="${2:?}"; shift 2 ;;
    --data-dir) DATA_DIR="${2:?}"; shift 2 ;;
    --public-addr) PUBLIC_ADDR="${2:?}"; shift 2 ;;
    --frp-version|--frps-version) FRP_VERSION="${2:?}"; FRPS_VERSION="${2:?}"; shift 2 ;;
    --frps-addr) FRPS_ADDR="${2:?}"; shift 2 ;;
    --frps-port) FRPS_PORT="${2:?}"; shift 2 ;;
    --frps-token) FRPS_TOKEN="${2:?}"; shift 2 ;;
    --tls-cert) TLS_CERT="${2:?}"; shift 2 ;;
    --tls-key) TLS_KEY="${2:?}"; shift 2 ;;
    --self-signed) SELF_SIGNED=1; shift ;;
    --no-fetch-frp) FETCH_FRP=0; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 1 ;;
  esac
done

die() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "==> $*"; }

[[ $EUID -eq 0 ]] || die "请以 root 运行"
command -v systemctl >/dev/null || die "需要 systemd"
command -v python3 >/dev/null || die "缺少 python3"
# 选一个 >= 3.11 的解释器：优先 python3.13 / python3.12 / python3.11（如 CentOS 9 默认 python3 是 3.9）
PY=""
for cand in python3.13 python3.12 python3.11 python3; do
  command -v "$cand" >/dev/null || continue
  if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PY="$cand"; break
  fi
done
[[ -n "$PY" ]] || die "需要 Python >= 3.11（可先安装：dnf install python3.12 或 apt install python3.11）"
log "使用解释器 $PY ($($PY -V 2>&1))"
[[ -f "$SRC_DIR/pyproject.toml" ]] || die "源码目录不对：$SRC_DIR 下没有 pyproject.toml"
if [[ $SELF_SIGNED -eq 1 ]]; then command -v openssl >/dev/null || die "--self-signed 需要 openssl"; fi
if [[ -n "$TLS_CERT" || -n "$TLS_KEY" ]]; then
  [[ -n "$TLS_CERT" && -n "$TLS_KEY" ]] || die "--tls-cert 与 --tls-key 必须同时提供"
  [[ -r "$TLS_CERT" && -r "$TLS_KEY" ]] || die "证书文件不可读：$TLS_CERT / $TLS_KEY"
fi

detect_ip() {
  # 第一个非虚拟网卡上的全局 IPv4（跳过 docker*/br-*/veth*/tailscale*/cni*/flannel* 等）
  ip -4 -o addr show scope global 2>/dev/null \
    | awk '$2 !~ /^(docker|br-|veth|tailscale|cni|flannel|virbr|tun|zt|wg)/ && $3=="inet" {split($4,a,"/"); print a[1]; exit}' || true
}

detect_public_ip() {
  # 公网出口 IP（有 curl 时问外部服务，只用 https 防止明文被篡改；查不到退回本机地址）
  local ip=""
  if command -v curl >/dev/null; then
    for u in https://api.ipify.org https://api.ip.sb/ip https://myip.ipip.net; do
      ip="$(curl -fsS -m 4 "$u" 2>/dev/null | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' | head -1 || true)"
      [[ -n "$ip" ]] && break
    done
  fi
  printf '%s' "${ip:-$(detect_ip)}"
}

url_host() { local u="${1#*://}"; u="${u%%/*}"; u="${u%%@*}"; printf '%s' "${u%%:*}"; }

make_self_signed() {
  # 自签证书：CN/SAN 取 --url 的域名，否则公网 IP（或 --frps-addr / 探测值）；有效期 10 年
  local h san cnf
  h="$(url_host "$PUBLIC_URL")"
  [[ -n "$h" ]] || h="${FRPS_ADDR:-$(detect_public_ip)}"
  if [[ "$h" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then san="IP:$h"; else san="DNS:$h"; fi
  san="$san,DNS:localhost,IP:127.0.0.1"
  mkdir -p "$TLS_DIR"; chmod 700 "$TLS_DIR"
  if [[ -s "$TLS_DIR/cert.pem" && -s "$TLS_DIR/key.pem" ]]; then
    log "沿用已有自签证书 $TLS_DIR/cert.pem"
  else
    log "生成自签证书（$san）"
    cnf="$(mktemp)"; printf '[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=%s\n[ext]\nsubjectAltName=%s\nbasicConstraints=critical,CA:TRUE\n' "$h" "$san" > "$cnf"
    openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes -keyout "$TLS_DIR/key.pem" -out "$TLS_DIR/cert.pem" -config "$cnf" >/dev/null 2>&1
    rm -f "$cnf"
    chmod 600 "$TLS_DIR/key.pem"; chmod 644 "$TLS_DIR/cert.pem"
  fi
  TLS_CERT="$TLS_DIR/cert.pem"; TLS_KEY="$TLS_DIR/key.pem"
}

# 回填顺序：1) 命令行参数  2) 已有 console.env  3) 内置默认值
envf() { if [[ -f "$ENV_FILE" ]]; then sed -n "s/^$1=//p" "$ENV_FILE" | head -1; fi; }
for pair in PORT:FRP_PLANE_LISTEN_PORT HOST:FRP_PLANE_LISTEN_HOST PUBLIC_URL:FRP_PLANE_URL \
            DATA_DIR:FRP_PLANE_DATA_DIR FRPS_ADDR:FRP_PLANE_FRPS_ADDR FRPS_PORT:FRP_PLANE_FRPS_PORT \
            FRPS_TOKEN:FRP_PLANE_FRPS_TOKEN FRPS_VERSION:FRP_PLANE_FRPS_VERSION \
            TLS_CERT:FRP_PLANE_TLS_CERTFILE TLS_KEY:FRP_PLANE_TLS_KEYFILE PUBLIC_ADDR:FRP_PLANE_PUBLIC_ADDR; do
  var="${pair%%:*}"
  if [[ -z "${!var}" ]]; then printf -v "$var" '%s' "$(envf "${pair#*:}")"; fi
done
PORT="${PORT:-18000}"; HOST="${HOST:-127.0.0.1}"; DATA_DIR="${DATA_DIR:-/var/lib/frp-plane}"; FRPS_PORT="${FRPS_PORT:-8443}"
FRP_VERSION="${FRP_VERSION:-${FRPS_VERSION:-0.72.1}}"; FRPS_VERSION="${FRPS_VERSION:-$FRP_VERSION}"
# 首次安装且未指定 --frps-addr：frps 行的 addr 默认是 127.0.0.1，客户端配置会连不上，
# 所以用公网出口 IP 兜底（升级重跑时上面已沿用 console.env 的旧值，不会走到这里）
if [[ -z "$FRPS_ADDR" && ! -f "$ENV_FILE" ]]; then FRPS_ADDR="$(detect_public_ip)"; fi
if [[ $SELF_SIGNED -eq 1 ]]; then
  [[ -n "$PUBLIC_URL" ]] || PUBLIC_URL="https://${PUBLIC_ADDR:-$FRPS_ADDR}:$PORT"
  make_self_signed
fi
if [[ -n "$TLS_CERT" ]]; then
  [[ -r "$TLS_CERT" && -r "$TLS_KEY" ]] || die "证书文件不可读：$TLS_CERT / $TLS_KEY"
  # 控制台以 https 运行时，对外 URL 必须是 https（否则安装命令会把 token 明文发出去）
  [[ "$PUBLIC_URL" == https://* ]] || PUBLIC_URL="https://$(url_host "${PUBLIC_URL:-http://$FRPS_ADDR:$PORT}"):${PUBLIC_URL##*:}"
  PUBLIC_URL="${PUBLIC_URL%:443}"   # 443 可省略
  SCHEME=https
else
  [[ "$PUBLIC_URL" == https://* ]] && log "WARN: --url 是 https 但未提供证书：请确认前置反向代理已终止 TLS，否则请去掉 --url 的 https"
  SCHEME=http
fi
[[ -n "$PUBLIC_URL" ]] || PUBLIC_URL="http://$FRPS_ADDR:$PORT"

log "安装目录 $INSTALL_DIR，数据目录 $DATA_DIR，监听 $HOST:$PORT（$SCHEME）"
mkdir -p "$INSTALL_DIR" "$DATA_DIR"
chmod 700 "$DATA_DIR" || true

log "创建 venv 并安装 frp-plane（需要能访问 PyPI）"
if [[ ! -x "$INSTALL_DIR/venv/bin/python" ]]; then
  "$PY" -m venv "$INSTALL_DIR/venv"
fi
"$INSTALL_DIR/venv/bin/pip" install --upgrade pip wheel --quiet
"$INSTALL_DIR/venv/bin/pip" install "$SRC_DIR" --quiet
CLI="$INSTALL_DIR/venv/bin/frp-plane"

log "写环境文件 $ENV_FILE"
# 首次安装：URL 与 frps 地址都默认公网出口 IP（客户端在别的网络里也要能连上）
umask 077
{
cat <<EOF
FRP_PLANE_DATA_DIR=$DATA_DIR
FRP_PLANE_URL=$PUBLIC_URL
FRP_PLANE_LISTEN_HOST=$HOST
FRP_PLANE_LISTEN_PORT=$PORT
FRP_PLANE_SESSION_IDLE_MINUTES=15
FRP_PLANE_OFFLINE_AFTER=90
FRP_PLANE_FRPS_ADDR=$FRPS_ADDR
FRP_PLANE_FRPS_PORT=$FRPS_PORT
FRP_PLANE_FRPS_TOKEN=$FRPS_TOKEN
FRP_PLANE_FRPS_VERSION=$FRPS_VERSION
EOF
[[ -n "$PUBLIC_ADDR" ]] && echo "FRP_PLANE_PUBLIC_ADDR=$PUBLIC_ADDR"
if [[ -n "$TLS_CERT" ]]; then
  cat <<EOF
FRP_PLANE_TLS_CERTFILE=$TLS_CERT
FRP_PLANE_TLS_KEYFILE=$TLS_KEY
EOF
fi
cat <<'EOF'
# 单 frps 部署：FRP_PLANE_FRPS_ADDR 为控制台生成的客户端配置里的 frps 地址
# （公网可达 IP/域名）；FRP_PLANE_FRPS_TOKEN 必须与 frps.toml 的 auth.token 一致
# FRP_PLANE_PUBLIC_ADDR：隧道对外地址（IP 或域名），首次 init 时写入 frps.public_addr；之后用 `frp-plane frps set --public-addr` 改
# FRP_PLANE_TLS_CERTFILE/KEYFILE：控制台 https 证书；配置后 cookie 自动带 Secure，/ca.crt 提供证书供客户端下载
# FRP_PLANE_TRUST_PROXY=1：仅当控制台前面有反向代理终止 TLS 时打开（才会信任 X-Forwarded-For/Proto）
EOF
} > "$INSTALL_DIR/console.env"
chmod 600 "$INSTALL_DIR/console.env"

log "初始化数据库（已存在则只补缺；首次安装会打印一次随机管理员密码）"
set +e; "$CLI" init --yes 2>&1

log "写 systemd 服务（root 运行 + 沙箱加固：文件系统只读、无额外 capability）"
cat > /etc/systemd/system/frp-plane.service <<EOF
[Unit]
Description=frp-plane control plane
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=$INSTALL_DIR/console.env
ExecStart=$CLI serve
Restart=always
RestartSec=3
User=root
WorkingDirectory=$DATA_DIR
UMask=0077
# 加固：控制台只读写自己的数据目录与安装目录；其余文件系统只读，/home /root 不可见，/tmp 私有
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$DATA_DIR $INSTALL_DIR
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
AmbientCapabilities=CAP_NET_BIND_SERVICE

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --quiet frp-plane.service
systemctl restart frp-plane.service

log "健康检查"
ok=0
for i in $(seq 1 20); do
  if curl -fsS -m 3 -k "$SCHEME://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
[[ $ok -eq 1 ]] || { journalctl -u frp-plane -n 30 --no-pager || true; die "服务未能在 20s 内就绪"; }
echo "    /healthz OK"

if [[ $FETCH_FRP -eq 1 ]]; then
  log "预取 frp 发行包 $FRP_VERSION（失败不影响控制台运行，之后可手动 frp fetch）"
  set +e
  env $(grep -o 'FRP_PLANE_[A-Z_]*=[^ ]*' "$INSTALL_DIR/console.env" | tr '\n' ' ') \
    "$CLI" frp fetch "$FRP_VERSION" || echo "    WARN: frp fetch 失败（无外网？）。控制台内新建客户端前需先 frp fetch。"
  set -e
fi

cat <<EOF

==============================================================================
 frp-plane 已启动
  地址：     $PUBLIC_URL  （面板：$PUBLIC_URL/ ）
  监听：     $HOST:$PORT  $([[ "$SCHEME" == https ]] && echo "（TLS：$TLS_CERT）" || echo "（明文 HTTP：建议尽快配置证书，见 deploy/install-server.sh --tls-* / --self-signed）")
  本机 CLI：$CLI <命令>（无需密码，写入仅本机 CLI）
  远程访问：默认仅监听 $HOST；用 SSH 隧道，例如：ssh -N -L $PORT:127.0.0.1:$PORT root@<服务器> 后打开 http://127.0.0.1:$PORT/
            如确信有防火墙保护，也可显式 --host 0.0.0.0 重新执行安装脚本
  管理端口： $PORT（healthz: /healthz，agent API: /api/v1/agent/*）
  管理员：   admin，初始密码见上方 init 输出（只显示一次；请在本机执行 $CLI passwd 修改）
             忘记密码：$CLI passwd（服务器 shell 上执行）
  数据目录： $DATA_DIR（SQLite + 快照 + frp 发行包缓存）
  服务管理： systemctl {status,restart} frp-plane
------------------------------------------------------------------------------
 下一步：
   1. 浏览器打开 $PUBLIC_URL 登录并修改初始密码
   2. 确认 $INSTALL_DIR/console.env 中 FRP_PLANE_FRPS_*（地址/端口/token/版本）正确
   3. 新建客户端 → 复制一键接入命令，到目标机器执行即可
EOF
if [[ $SELF_SIGNED -eq 1 ]]; then
  cat <<EOF
   自签证书：客户端接入命令需追加 --ca $TLS_DIR/cert.pem（或在目标机器
             curl -fsSLk $PUBLIC_URL/ca.crt -o /etc/frp-plane/ca.crt 后使用）
EOF
fi
cat <<'EOF'
==============================================================================
EOF
