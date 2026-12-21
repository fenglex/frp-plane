#!/usr/bin/env bash
# =============================================================================
# frp-plane 客户端一键安装脚本（在目标机器上以 root 执行）
#
# 典型用法（命令由控制台生成）：
#   curl -fsSL http://<console>/install.sh | bash -s -- --console http://<console> --token <token>
#
# 其他用法：
#   卸载：   ... | bash -s -- --console http://<c> --token <t> --uninstall
#   换 token：... | bash -s -- --console http://<c> --token <new-token>   # 幂等重跑即可
#
# 脚本做四件事：
#   1) 用 token 向控制台取客户端元信息（名字 / frp 版本 / 管理端口与口令）
#   2) 从控制台下载对应平台的 frpc 发行包（sha256 校验）
#   3) 安装共享 agent 脚本 + 本客户端的 init 服务与 30s 轮询定时器
#      （systemd 主流发行版；OpenWrt/iStoreOS 等 procd 系统自动用 procd init + cron 轮询）
#   4) 立即执行一轮 agent：拉配置 → frpc verify → 原子替换 → reload → 回执
# =============================================================================
set -euo pipefail

CONSOLE="" TOKEN="" UNINSTALL_NAME="" FORCE=0 INTERVAL=""
LIB_DIR=/usr/local/lib/frp-plane
ETC_DIR=/etc/frp-plane
VAR_DIR=/var/lib/frp-plane

usage() { sed -n '2,14p' "$0"; exit "${1:-0}"; }
die() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "==> $*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --console) CONSOLE="${2:?}"; shift 2 ;;
    --token) TOKEN="${2:?}"; shift 2 ;;
    --interval) INTERVAL="${2:?}"; shift 2 ;;
    --ca) CA="${2:?}"; shift 2 ;;   # 私有 CA / 自签证书：控制台走 https 时用
    --force) FORCE=1; shift ;;
    --uninstall) UNINSTALL_NAME="${2:?}"; shift 2 ;;
    -h|--help) usage 0 ;;
    *) die "未知参数: $1（--help 查看用法）" ;;
  esac
done

[[ $EUID -eq 0 ]] || die "请以 root 运行"
command -v curl >/dev/null || die "缺少 curl"
command -v tar >/dev/null || die "缺少 tar"
command -v sha256sum >/dev/null || die "缺少 sha256sum"

# ---------------------------------------------------------------- uninstall
# init 检测：有 systemctl 用 systemd；否则 procd（OpenWrt/iStoreOS），服务走 /etc/init.d，轮询走 cron
if command -v systemctl >/dev/null 2>&1; then
  INIT=systemd
else
  command -v service >/dev/null 2>&1 || die "需要 systemd 或 procd（service 命令）二者之一"
  INIT=procd
fi

if [[ -n "$UNINSTALL_NAME" ]]; then
  N="$UNINSTALL_NAME"
  echo "==> 卸载客户端 $N（init=$INIT）"
  if [[ $INIT == systemd ]]; then
    systemctl stop "frp-plane-agent-$N.timer" "frp-plane-agent-$N.service" "frpc-$N.service" 2>/dev/null || true
    systemctl disable "frp-plane-agent-$N.timer" "frp-plane-agent-$N.service" "frpc-$N.service" 2>/dev/null || true
    rm -f "/etc/systemd/system/frpc-$N.service" \
          "/etc/systemd/system/frp-plane-agent-$N.service" \
          "/etc/systemd/system/frp-plane-agent-$N.timer"
    systemctl daemon-reload 2>/dev/null || true
  else
    /etc/init.d/"frp-plane-agent-$N" stop 2>/dev/null || true
    /etc/init.d/"frpc-$N" stop 2>/dev/null || true
    /etc/init.d/"frp-plane-agent-$N" disable 2>/dev/null || true
    /etc/init.d/"frpc-$N" disable 2>/dev/null || true
    rm -f "/etc/init.d/frpc-$N" "/etc/init.d/frp-plane-agent-$N"
    sed -i "/frp-plane-agent-$N/d" /etc/crontabs/root 2>/dev/null || true
    /etc/init.d/cron restart 2>/dev/null || true
  fi
  rm -rf "$VAR_DIR/$N" "$LIB_DIR/$N" "$ETC_DIR/$N.creds" "$ETC_DIR/$N.env"
  echo "已卸载 $N（共享 agent 脚本保留：$LIB_DIR/agent.sh；控制台上请用界面删除该客户端）"
  exit 0
fi

[[ -n $CONSOLE ]] || die "缺少 --console <url>"
[[ -n $TOKEN ]] || die "缺少 --token <token>"
CONSOLE="${CONSOLE%/}"
[[ "$CONSOLE" =~ ^[A-Za-z0-9_.:/-]+$ ]] || die "--console 含非法字符"
[[ "$TOKEN" =~ ^[A-Za-z0-9_-]+$ ]] || die "--token 含非法字符"
# 访问控制台的 curl 统一带上 --cacert（未指定 --ca 时为空数组）
CURL_OPTS=()
if [[ -n "${CA:-}" ]]; then
  [[ -r "$CA" ]] || die "--ca 文件不可读：$CA"
  CURL_OPTS=(--cacert "$CA")
fi
ccurl() { curl ${CURL_OPTS[@]+"${CURL_OPTS[@]}"} "$@"; }

env_load() {  # 严格解析控制台返回的 KEY=VALUE：只认白名单键，值限定安全字符集，绝不 source 执行
  local f="$1" line k v
  while IFS= read -r line; do
    [[ "$line" =~ ^([A-Z_]+)=(.*)$ ]] || continue
    k="${BASH_REMATCH[1]}"; v="${BASH_REMATCH[2]}"
    case "$k" in CLIENT_NAME|FRP_VERSION|FRP_OS_ARCH|FRPS_NAME|ADMIN_PORT|ADMIN_USER|ADMIN_PASSWORD|PULL_INTERVAL) ;; *) continue ;; esac
    [[ "$v" =~ ^[A-Za-z0-9_.:@/+:-]*$ ]] || die "控制台返回的 $k 含非法字符"
    printf -v "$k" '%s' "$v"
  done <"$f"
}

TMP=$(mktemp -d /tmp/frpc-install.XXXXXX)
trap 'rm -rf "$TMP"' EXIT

log "获取客户端信息"
ccurl -fsS -m 15 -H "Authorization: Bearer $TOKEN" "$CONSOLE/api/v1/agent/info" -o "$TMP/info.env" \
  || die "无法访问控制台 $CONSOLE（网络/地址/TLS 证书错误？自签证书请加 --ca <ca.pem>）"
grep -q '^CLIENT_NAME=' "$TMP/info.env" || die "token 无效或客户端不存在"
env_load "$TMP/info.env"
NAME="${CLIENT_NAME:?}"
VAR_DIR="$VAR_DIR/$NAME"   # per-client state dir (matches agent.sh)
log "客户端：$NAME  frp=$FRP_VERSION  arch=$FRP_OS_ARCH  admin=127.0.0.1:$ADMIN_PORT"

install -d -m 700 "$ETC_DIR" "$VAR_DIR"

UNITS_HEAD="frpc"

# ---------------------------------------------------------------- download frpc
OS="${FRP_OS_ARCH%%_*}"; ARCH="${FRP_OS_ARCH##*_}"
log "下载 frpc 发行包（$OS/$ARCH）"
ccurl -fsS -m 300 -H "Authorization: Bearer $TOKEN" -D "$TMP/frp.tgz.headers" \
  "$CONSOLE/api/v1/agent/frp/$OS/$ARCH" -o "$TMP/frp.tgz" \
  || die "控制台未缓存 $OS/$ARCH 发行包（先在控制台执行 frp fetch $FRP_VERSION）"
EXPECT_SHA=$(awk 'tolower($1)=="x-sha256:"{print $2; exit}' "$TMP/frp.tgz.headers" | tr -d '\r')
ACTUAL_SHA=$(sha256sum "$TMP/frp.tgz" | awk '{print $1}')
[[ "$EXPECT_SHA" =~ ^([0-9a-f]{64})$ ]] || die "控制台未返回有效的 sha256 校验和，拒绝安装"
[[ "$EXPECT_SHA" == "$ACTUAL_SHA" ]] || die "frp 发行包 sha256 校验失败（期望 $EXPECT_SHA，实际 $ACTUAL_SHA）"

FRPC_BIN_DIR="$LIB_DIR/$NAME"
install -d -m 755 "$FRPC_BIN_DIR"
tar -xzf "$TMP/frp.tgz" -C "$TMP"
FRPC_SRC=$(find "$TMP" -type f -name frpc | head -1)
[[ -n "$FRPC_SRC" ]] || die "发行包内未找到 frpc"
install -m 755 "$FRPC_SRC" "$FRPC_BIN_DIR/frpc"
FRPC_VER="$("$FRPC_BIN_DIR/frpc" --version 2>/dev/null | head -1 || echo "$FRP_VERSION")"
log "frpc $FRPC_VER -> $FRPC_BIN_DIR/frpc"

# ---------------------------------------------------------------- agent script (shared)
install -d -m 755 "$LIB_DIR"
cat > "$LIB_DIR/agent.sh" <<'AGENT_EOF'
#!/usr/bin/env bash
# =============================================================================
# frp-plane agent —— 单轮轮询（由 systemd timer 或 cron 每 30s~1min 调一次）
#   用法: agent.sh <client-name>
# 流程: 刷新元信息 -> 拉期望配置(ETag) -> 校验 -> 原子替换 -> reload/重启 -> 回执
# 设计要点: 任何一步失败都会把原因回传控制台（X-Error-B64），控制台页面直接可见。
# =============================================================================
set -u
NAME="${1:?usage: agent.sh <client-name>}"
LIB_DIR=/usr/local/lib/frp-plane
VAR_DIR="/var/lib/frp-plane/$NAME"
CREDS="/etc/frp-plane/$NAME.creds"
ENVF="$VAR_DIR/info.env"
CFG="$VAR_DIR/config.toml"
TMPD="$VAR_DIR/.tmp"

[[ -r "$CREDS" ]] || exit 0
# shellcheck disable=SC1090
. "$CREDS"
[[ -n "${CONSOLE:-}" && -n "${TOKEN:-}" ]] || exit 0
CURL_OPTS=()
[[ -n "${CA:-}" ]] && CURL_OPTS=(--cacert "$CA")
ccurl() { curl ${CURL_OPTS[@]+"${CURL_OPTS[@]}"} "$@"; }
# init 适配：systemd 与 procd（OpenWrt/iStoreOS）统一走 svc.sh
svc_is_running() { "$LIB_DIR/svc.sh" is_running "$1" >/dev/null 2>&1; }
svc_restart()    { "$LIB_DIR/svc.sh" restart "$1"; }

mkdir -p "$TMPD" 2>/dev/null || true
LOG="$VAR_DIR/agent.log"
say() { printf '%s %s[%s] %s\n' "$(date '+%F %T')" "agent" "$NAME" "$*" >> "$LOG" 2>/dev/null || true; }
b64() { printf '%s' "$1" | base64 -w0 2>/dev/null || openssl base64 2>/dev/null | tr -d '\n'; }
sha() { sha256sum "$1" 2>/dev/null | awk '{print $1}' || true; }
env_load() {  # 严格解析 KEY=VALUE（白名单键 + 安全字符集），绝不 source 执行
  local f="$1" line k v
  while IFS= read -r line; do
    [[ "$line" =~ ^([A-Z_]+)=(.*)$ ]] || continue
    k="${BASH_REMATCH[1]}"; v="${BASH_REMATCH[2]}"
    case "$k" in CLIENT_NAME|FRP_VERSION|FRP_OS_ARCH|FRPS_NAME|ADMIN_PORT|ADMIN_USER|ADMIN_PASSWORD|PULL_INTERVAL) ;; *) continue ;; esac
    [[ "$v" =~ ^[A-Za-z0-9_.:@/+:-]*$ ]] || { say "ERROR bad value in info.env: $k"; return 1; }
    printf -v "$k" '%s' "$v"
  done <"$f"
}

AUTH="Authorization: Bearer $TOKEN"

# ---- 1. refresh meta (admin port / credentials may change on the console)
if ! ccurl -fsS -m 10 -H "$AUTH" "$CONSOLE/api/v1/agent/info" -o "$TMPD/info.env" 2>>"$LOG"; then
  say "ERROR fetch /info"; exit 1
fi
mv -f "$TMPD/info.env" "$ENVF"
env_load "$ENVF" || { say "ERROR parse /info"; exit 1; }
ADMIN_PORT="${ADMIN_PORT:-7400}"; ADMIN_USER="${ADMIN_USER:-frpadmin}"; ADMIN_PASSWORD="${ADMIN_PASSWORD:-}"
FRPC_BIN="$LIB_DIR/$NAME/frpc"
CFG="$VAR_DIR/config.toml"

# ---- 2. collect current frpc runtime state
RUNNING=0
svc_is_running "frpc-$NAME" && RUNNING=1
FRPC_V=""
[[ -x "$FRPC_BIN" ]] && FRPC_V="$($FRPC_BIN --version 2>/dev/null | head -1)"
STATUS_BODY=""
if [[ $RUNNING -eq 1 && -n "$ADMIN_PASSWORD" ]]; then
  curl -fsS -m 5 -u "$ADMIN_USER:$ADMIN_PASSWORD" "http://127.0.0.1:$ADMIN_PORT/api/status" -o "$TMPD/status.json" 2>/dev/null \
    && STATUS_BODY="$TMPD/status.json" || STATUS_BODY=""
fi

# ---- 3. pull desired config (304 = unchanged)
HDR="$TMPD/desired.hdr"; NEW="$TMPD/desired.toml"
CODE=$(ccurl -m 15 -H "$AUTH" -H "If-None-Match: \"$(sha "$CFG")\"" \
        -D "$HDR" -o "$NEW" -w '%{http_code}' "$CONSOLE/api/v1/agent/desired" 2>>"$LOG" || echo 000)
case "$CODE" in
  200) NEW_SHA=$(sha "$NEW");;
  304) NEW_SHA=$(sha "$CFG");;
  *)   say "ERROR fetch /desired http=$CODE";
       ccurl -fsS -m 10 -H "$AUTH" -H "X-Frpc-Running: $RUNNING" -H "X-Frpc-Version: $FRPC_V" \
            -H "X-Applied-Hash: $(sha "$CFG")" -H "X-Error-B64: $(b64 "desired fetch http=$CODE")" \
            --data-binary "@$STATUS_BODY" "$CONSOLE/api/v1/agent/report" >/dev/null 2>&1 || true
       exit 1;;
esac
CUR_SHA=$(sha "$CFG")
RESTART_FLAG=$(awk 'tolower($1)=="x-frp-restart:"{print $2; exit}' "$HDR" | tr -d '\r')

report() { # $1 applied_hash $2 changed $3 verify_ok $4 reload_ok $5 repaired $6 error
  local args=(-X POST -fsS -m 10 -H "$AUTH" -H "X-Applied-Hash: $1" -H "X-Changed: $2"
              -H "X-Verify-Ok: $3" -H "X-Reload-Ok: $4" -H "X-Repaired: $5"
              -H "X-Running-Hash: $(cat "$VAR_DIR/running.sha" 2>/dev/null)"
              -H "X-Frpc-Running: $RUNNING" -H "X-Frpc-Version: $FRPC_V")
  local err="${6:-}"
  [[ -n "$err" ]] && args+=(-H "X-Error-B64: $(b64 "$err")")
  [[ -n "$STATUS_BODY" ]] && args+=(--data-binary "@$STATUS_BODY")
  ccurl "${args[@]}" "$CONSOLE/api/v1/agent/report" >/dev/null 2>>"$LOG" || say "WARN report failed"
}

if [[ "$CODE" == "304" || "$NEW_SHA" == "$CUR_SHA" ]]; then
  # 配置文本没变，但冷段语义可能变了（X-Frp-Restart=1）：正在跑的 frpc 用的还是旧冷段值，必须重启。
  RELOAD_OK=1; RESTARTED=0; ERR=""
  if [[ $RUNNING -eq 1 && "$RESTART_FLAG" == "1" ]]; then
    say "cold change flagged on unchanged config -> restart frpc"
    svc_restart "frpc-$NAME" && RESTARTED=1 || { RELOAD_OK=0; ERR="restart frpc failed (cold change)"; }
    [[ $RESTARTED -eq 1 ]] && sha "$CFG" > "$VAR_DIR/running.sha" 2>/dev/null
    sleep 1
    svc_is_running "frpc-$NAME" && RUNNING=1 || RUNNING=0
    if [[ $RUNNING -eq 1 && -n "$ADMIN_PASSWORD" ]]; then
      curl -fsS -m 5 -u "$ADMIN_USER:$ADMIN_PASSWORD" "http://127.0.0.1:$ADMIN_PORT/api/status" -o "$TMPD/status.json" 2>/dev/null \
        && STATUS_BODY="$TMPD/status.json" || STATUS_BODY=""
    fi
    [[ $RESTARTED -eq 1 ]] && say "frpc restarted"
  fi
  # nothing new; just tell the console we are alive (drift check happens server-side).
  # The report must reflect the restart outcome — an aborted script here would leave the
  # console without any heartbeat and the client silently stale.
  report "$CUR_SHA" 0 1 "$RELOAD_OK" 0 "$ERR"
  [[ $RELOAD_OK -eq 1 ]] || exit 1
  exit 0
fi

# ---- 4. verify then atomically replace
VERIFY_OK=1; VERIFY_ERR=""
if [[ ! -x "$FRPC_BIN" ]]; then
  report "$CUR_SHA" 0 0 0 0 "frpc binary missing at $FRPC_BIN"
  say "ERROR frpc binary missing"; exit 1
fi
if ! "$FRPC_BIN" verify -c "$NEW" >"$TMPD/verify.out" 2>&1; then
  VERIFY_OK=0; VERIFY_ERR="$(tr '\n' ' ' < "$TMPD/verify.out" | cut -c1-500)"
  say "ERROR verify failed: $VERIFY_ERR"
  report "$CUR_SHA" 0 0 1 0 "verify failed: $VERIFY_ERR"
  exit 1
fi
PREV_SHA="$CUR_SHA"
install -d -m 700 "$VAR_DIR"
cp "$NEW" "$CFG.new" && chmod 600 "$CFG.new" && mv -f "$CFG.new" "$CFG"
CHANGED=1
REPAIRED=0
[[ -n "$PREV_SHA" ]] && REPAIRED=1   # there WAS a config that differed -> drift repair
say "config updated: $PREV_SHA -> $(sha "$CFG")"

# ---- 5. reload or (re)start frpc
RELOAD_OK=1; RESTARTED=0
if [[ $RUNNING -eq 1 && "$RESTART_FLAG" != "1" ]]; then
  if ! "$FRPC_BIN" reload -c "$CFG" >"$TMPD/reload.out" 2>&1; then
    say "reload failed, fallback to restart: $(tr '\n' ' ' < "$TMPD/reload.out" | cut -c1-200)"
    svc_restart "frpc-$NAME" && RESTARTED=1 || RELOAD_OK=0
  fi
else
  svc_restart "frpc-$NAME" && RESTARTED=1 || RELOAD_OK=0
fi
sleep 1
svc_is_running "frpc-$NAME" && RUNNING=1 || RUNNING=0
[[ $RESTARTED -eq 1 ]] && say "frpc restarted"
[[ $RESTARTED -eq 1 ]] && sha "$CFG" > "$VAR_DIR/running.sha" 2>/dev/null

# ---- 6. re-read status after reload and report
if [[ $RUNNING -eq 1 && -n "$ADMIN_PASSWORD" ]]; then
  curl -fsS -m 5 -u "$ADMIN_USER:$ADMIN_PASSWORD" "http://127.0.0.1:$ADMIN_PORT/api/status" -o "$TMPD/status.json" 2>/dev/null \
    && STATUS_BODY="$TMPD/status.json" || STATUS_BODY=""
fi
report "$(sha "$CFG")" "$CHANGED" "$VERIFY_OK" "$RELOAD_OK" "$REPAIRED" ""
[[ $RELOAD_OK -eq 1 ]] || exit 1
exit 0
AGENT_EOF
chmod 755 "$LIB_DIR/agent.sh"

# init 适配层：agent.sh 内不直接调 systemctl，procd 系统走 /etc/init.d
cat > "$LIB_DIR/svc.sh" <<'SVC_EOF'
# usage: svc.sh {is_running|restart|start} <service-base-name>   # name w/o .service suffix
init_kind() { command -v systemctl >/dev/null 2>&1 && echo systemd || echo procd; }
case "$1" in
  is_running)
    if [ "$(init_kind)" = systemd ]; then systemctl is-active --quiet "$2.service"; else /etc/init.d/"$2" status >/dev/null 2>&1; fi ;;
  restart|start)
    if [ "$(init_kind)" = systemd ]; then systemctl "$1" "$2.service"; else /etc/init.d/"$2" "$1"; fi ;;
  *) exit 2 ;;
esac
SVC_EOF
chmod 755 "$LIB_DIR/svc.sh"
log "agent 脚本 -> $LIB_DIR/agent.sh"

# ---------------------------------------------------------------- credentials + units
umask 077
cat > "$ETC_DIR/$NAME.creds" <<EOF
CONSOLE='$CONSOLE'
TOKEN='$TOKEN'
CA=$(printf '%q' "${CA:-}")
EOF
chmod 600 "$ETC_DIR/$NAME.creds"

INTERVAL="${INTERVAL:-30}"

if [[ $INIT == systemd ]]; then
cat > "/etc/systemd/system/frpc-$NAME.service" <<EOF
[Unit]
Description=frp client $NAME (managed by frp-plane)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# running.sha = hash of the config frpc is about to load. Written on EVERY start (boot, crash
# recovery, manual restart) so the console's "running config" stays truthful; frpc reload
# (ExecReload) keeps the old cold section running and deliberately does not touch it.
ExecStartPre=/bin/sh -c 'test -f $VAR_DIR/config.toml && sha256sum $VAR_DIR/config.toml > $VAR_DIR/running.sha || true'
ExecStart=$FRPC_BIN_DIR/frpc -c $VAR_DIR/config.toml
Restart=always
RestartSec=5
# frpc 没有真正的 SIGHUP 热重载；agent 优先用 frpc reload（admin API），失败才 restart
ExecReload=$FRPC_BIN_DIR/frpc reload -c $VAR_DIR/config.toml
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF

cat > "/etc/systemd/system/frp-plane-agent-$NAME.service" <<EOF
[Unit]
Description=frp-plane agent poll for $NAME
After=network-online.target frpc-$NAME.service
Wants=frpc-$NAME.service

[Service]
Type=oneshot
ExecStart=$LIB_DIR/agent.sh $NAME
Nice=5
EOF

cat > "/etc/systemd/system/frp-plane-agent-$NAME.timer" <<EOF
[Unit]
Description=Poll frp-plane every ${INTERVAL}s for $NAME

[Timer]
OnBootSec=20s
OnUnitActiveSec=${INTERVAL}s
AccuracySec=5s
Unit=frp-plane-agent-$NAME.service

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --quiet "frpc-$NAME.service" "frp-plane-agent-$NAME.timer"
STATUS_HINT="systemd: systemctl status frpc-$NAME / frp-plane-agent-$NAME.timer；journalctl -u frp-plane-agent-$NAME.service"
else
  # ---- procd (OpenWrt / iStoreOS) ----
  # running.sha 逻辑与 systemd 版一致：每次启动前先记录将要加载的配置哈希
  cat > "/etc/init.d/frpc-$NAME" <<EOF
#!/bin/sh /etc/rc.common
START=99
STOP=10
USE_PROCD=1
start_service() {
    test -f $VAR_DIR/config.toml && sha256sum $VAR_DIR/config.toml > $VAR_DIR/running.sha 2>/dev/null || true
    procd_open_instance
    procd_set_param command $FRPC_BIN_DIR/frpc -c $VAR_DIR/config.toml
    procd_set_param respawn 3600 5 0
    procd_set_param stdout 1
    procd_set_param stderr 1
    procd_close_instance
}
reload_service() {
    "$FRPC_BIN_DIR/frpc" reload -c $VAR_DIR/config.toml >/dev/null 2>&1 || restart
}
EOF
  chmod 755 "/etc/init.d/frpc-$NAME"

  cat > "/etc/init.d/frp-plane-agent-$NAME" <<EOF
#!/bin/sh /etc/rc.common
START=99
USE_PROCD=1
start_service() { "$LIB_DIR/agent.sh" "$NAME" >> "$VAR_DIR/agent.log" 2>&1; }
EOF
  chmod 755 "/etc/init.d/frp-plane-agent-$NAME"

  /etc/init.d/frpc-$NAME enable
  /etc/init.d/frp-plane-agent-$NAME enable
  # 轮询：cron 每 $INTERVAL 秒触发一轮（cron 最小粒度 1 分钟，秒级靠循环展开成 60s 内多次）
  CRON_LINE="*/1 * * * * /etc/init.d/frp-plane-agent-$NAME start >/dev/null 2>&1"
  touch /etc/crontabs/root
  grep -qF "frp-plane-agent-$NAME" /etc/crontabs/root || echo "$CRON_LINE" >> /etc/crontabs/root
  STATUS_HINT="procd: /etc/init.d/frpc-$NAME {status,restart}；日志 $VAR_DIR/agent.log"
fi

# ---------------------------------------------------------------- first cycle now
log "立即执行第一轮 agent（拉配置并启动 frpc）"
if [[ $FORCE -eq 1 && -f "$VAR_DIR/config.toml" ]]; then rm -f "$VAR_DIR/config.toml"; fi
if ! "$LIB_DIR/agent.sh" "$NAME"; then
  echo "WARN: 第一轮 agent 未完全成功，详见 $VAR_DIR/agent.log（轮询会持续重试）" >&2
fi
if [[ $INIT == systemd ]]; then
  systemctl start "frp-plane-agent-$NAME.timer"
else
  /etc/init.d/frpc-$NAME start
  /etc/init.d/cron restart 2>/dev/null || true
fi

log "完成。客户端 $NAME 已接入，配置由 $CONSOLE 统一管理（init=$INIT）。"
echo "  - $STATUS_HINT"
echo "  - 卸载:    curl -fsSL $CONSOLE/install.sh | bash -s -- --console $CONSOLE --uninstall $NAME"
