"""Per-type tunnel configuration documentation.

Single source of truth consumed by three surfaces:
- the tunnel form (tunnels/form.html renders every entry as <details> blocks,
  app.js auto-expands the one matching the selected kind/type);
- the CLI (`frp-plane tunnel types` prints the same content as text);
- tests (assert every kind/type combination is documented).

Keys are ``"{kind}-{type}"``. Each entry explains what the type is for, which
form fields are required/optional and what they map to in frpc.toml, common
pitfalls, and a rendered-config example matching what frp-plane generates.
"""
from __future__ import annotations

DOCS: dict[str, dict] = {
    # ---------------------------------------------------------------- proxies
    "proxy-tcp": {
        "title": "tcp · 端口映射",
        "summary": "最常用的类型：把 frps 服务器上的一个端口原样转发到这台机器的本地 TCP 服务。"
                   "适合 SSH、远程桌面、数据库、NAS 管理界面等任意 TCP 服务。",
        "fields": [
            ("本地地址 local_ip", "本地服务所在地址，一般 127.0.0.1；转发同网段其它机器时填内网 IP"),
            ("本地端口 local_port", "本地服务监听的端口"),
            ("远端端口 remote_port", "在 frps 服务器上开放的端口；同一 frps 内全局唯一（控制台数据库层强制）"),
        ],
        "required": "local_ip / local_port / remote_port",
        "notes": [
            "remotePort 冲突会在发布时被 precheck 拦下，不用等 frpc 报错",
            "想加密/压缩传输可在高级参数里加 transport.useEncryption=true / transport.useCompression=true",
            "公网暴露的端口会被扫描器持续探测，建议只在需要时开、配合防火墙限制来源 IP",
        ],
        "example": '[[proxies]]\nname = "ssh"\ntype = "tcp"\nlocalIP = "127.0.0.1"\nlocalPort = 22\nremotePort = 6022',
    },
    "proxy-udp": {
        "title": "udp · UDP 端口映射",
        "summary": "与 tcp 相同的端口映射，但转发 UDP 流量。适合 DNS、游戏、监控上报等 UDP 服务。",
        "fields": [
            ("本地地址 local_ip", "本地服务地址"),
            ("本地端口 local_port", "本地 UDP 服务端口"),
            ("远端端口 remote_port", "frps 上开放的 UDP 端口，同一 frps 内全局唯一"),
        ],
        "required": "local_ip / local_port / remote_port",
        "notes": [
            "UDP 无连接，frpc 靠健康检查判断后端是否存活：建议高级参数里加 healthCheck.type=udp",
            "大包场景可调 transport.udpPacketSize（默认 1500）",
        ],
        "example": '[[proxies]]\nname = "dns"\ntype = "udp"\nlocalIP = "127.0.0.1"\nlocalPort = 53\nremotePort = 6053',
    },
    "proxy-http": {
        "title": "http · HTTP 反向代理（按域名路由）",
        "summary": "不走独立端口，而是复用 frps 的 vhostHTTPPort，按访问的域名把请求转发到本地 HTTP 服务。"
                   "适合把多个 Web 服务挂在同一个 80 端口上。",
        "fields": [
            ("本地地址/端口", "本地 HTTP 服务地址与端口"),
            ("自定义域名 custom_domains", "完整域名（逗号分隔），需要把域名解析到 frps 服务器"),
            ("子域名 subdomain", "简写方式：填 test 即 test.<frps 的 subdomainHost>；与自定义域名二选一即可"),
        ],
        "required": "local_ip / local_port，且 custom_domains 与 subdomain 至少填一个",
        "notes": [
            "前提：frps 必须配置了 vhostHTTPPort，否则域名路由不生效",
            "可加简单认证：高级参数里 httpUser / httpPassword（frp 原生字段）",
            "常配的高级参数：locations（同域名按路径分流）、hostHeaderRewrite（改写转发给后端的 Host 头）",
        ],
        "example": '[[proxies]]\nname = "web"\ntype = "http"\nlocalIP = "127.0.0.1"\nlocalPort = 8080\ncustomDomains = ["app.example.com"]',
    },
    "proxy-https": {
        "title": "https · HTTPS 反向代理（TLS 透传）",
        "summary": "同 http 一样按域名路由，但 frps 不解密流量：TLS 握手原样转发，证书由你的本地服务持有。"
                   "适合本地服务自己终结 TLS（如 Nginx/Caddy 挂了证书）的场景。",
        "fields": [
            ("本地地址/端口", "本地 HTTPS 服务地址与端口"),
            ("自定义域名 custom_domains", "完整域名，SNI 匹配用"),
            ("子域名 subdomain", "配合 frps 的 subdomainHost"),
        ],
        "required": "local_ip / local_port，且 custom_domains 与 subdomain 至少填一个",
        "notes": [
            "前提：frps 必须配置了 vhostHTTPSPort",
            "证书在本地服务侧；如果想让 frps 统一挂证书，改用 tcpmux 或在 frps 前面放网关",
            "本地只有 HTTP 服务、想对外 HTTPS：在本地服务前加一层 Nginx/Caddy，或用 tcpmux https2http 插件方案",
        ],
        "example": '[[proxies]]\nname = "web-tls"\ntype = "https"\nlocalIP = "127.0.0.1"\nlocalPort = 8443\ncustomDomains = ["app.example.com"]',
    },
    "proxy-stcp": {
        "title": "stcp · 安全隧道（不暴露公网端口）",
        "summary": "和 tcp 一样转发本地服务，但 frps 上不开放任何公网端口；只有持有相同 secret_key 的"
                   "访问端（visitor）能连进来。适合数据库、内网管理界面等不想暴露公网的服务。",
        "fields": [
            ("本地地址/端口", "要被安全访问的本地服务"),
            ("secret_key", "共享密钥：服务端与访问端必须一致；留空表示不加密（不建议）"),
        ],
        "required": "local_ip / local_port / secret_key",
        "notes": [
            "只有 stcp 代理还不够——访问方那边要建一条「方向=访问端」的 stcp 隧道才能连",
            "密钥走明文匹配，请用足够长的随机串；两端配好后公网上没有可探测端口",
        ],
        "example": '[[proxies]]\nname = "mysql-safe"\ntype = "stcp"\nlocalIP = "127.0.0.1"\nlocalPort = 3306\nsecretKey = "请改成随机长密钥"',
    },
    "proxy-sudp": {
        "title": "sudp · 安全隧道（UDP）",
        "summary": "stcp 的 UDP 版本：不暴露公网端口、凭 secret_key 访问，转发 UDP 流量。",
        "fields": [
            ("本地地址/端口", "本地 UDP 服务"),
            ("secret_key", "与访问端一致的共享密钥"),
        ],
        "required": "local_ip / local_port / secret_key",
        "notes": [
            "访问方同样需要一条 sudp visitor 隧道",
            "UDP 经隧道传输无重传，丢包敏感的业务慎用",
        ],
        "example": '[[proxies]]\nname = "dns-safe"\ntype = "sudp"\nlocalIP = "127.0.0.1"\nlocalPort = 53\nsecretKey = "请改成随机长密钥"',
    },
    "proxy-xtcp": {
        "title": "xtcp · P2P 打洞隧道",
        "summary": "stcp 的 P2P 版：两端直接打洞互联，流量不过 frps 中转（打洞失败时回落中转）。"
                   "适合两端都是家庭/办公宽带、想省服务器带宽的点对点场景。",
        "fields": [
            ("本地地址/端口", "要被访问的本地服务"),
            ("secret_key", "与访问端一致的共享密钥"),
        ],
        "required": "local_ip / local_port / secret_key",
        "notes": [
            "打洞成功率取决于两端 NAT 类型（对称 NAT 打不通，会回落到走 frps 中转）",
            "回落中转的带宽受 frps 配置限制；frps 侧需允许（新版默认支持）",
            "访问端也要建 xtcp visitor；两端 frpc 版本建议一致",
        ],
        "example": '[[proxies]]\nname = "p2p-ssh"\ntype = "xtcp"\nlocalIP = "127.0.0.1"\nlocalPort = 22\nsecretKey = "请改成随机长密钥"',
    },
    "proxy-tcpmux": {
        "title": "tcpmux · 单端口多域名（HTTP CONNECT 多路复用）",
        "summary": "和 http/https 一样按域名路由，但复用 frps 的 tcpmuxHTTPPort 单一端口，"
                   "常用于「一个 443 端口挂多个 HTTPS 站点」：外层网关统一挂证书后按域名分流。",
        "fields": [
            ("本地地址/端口", "本地服务地址与端口"),
            ("自定义域名 custom_domains", "路由依据的域名"),
            ("子域名 subdomain", "配合 frps 的 subdomainHost"),
        ],
        "required": "local_ip / local_port，且 custom_domains 与 subdomain 至少填一个",
        "notes": [
            "前提：frps 配置了 tcpmuxHTTPPort，且 routeByHTTPType 相关设置就绪（控制台固定 multiplexer=http）",
            "典型用法：frps 前放 Caddy/Nginx 监听 443 终结 TLS，用 HTTP CONNECT 按 SNI 转给 tcpmuxHTTPPort",
            "本地是 HTTP 服务而想对外 HTTPS，可用本地侧 plugin https2http（在高级参数里配 plugin 对象）",
        ],
        "example": '[[proxies]]\nname = "web-mux"\ntype = "tcpmux"\nmultiplexer = "http"\nlocalIP = "127.0.0.1"\nlocalPort = 8080\ncustomDomains = ["app.example.com"]',
    },
    # --------------------------------------------------------------- visitors
    "visitor-stcp": {
        "title": "stcp 访问端 · 去连别人的 stcp 服务",
        "summary": "放在「访问方」的 frpc 上：连到对端的 stcp 代理，并在本机开一个访问入口端口。"
                   "访问 127.0.0.1:绑定端口 等价于访问对端的本地服务。",
        "fields": [
            ("要访问的 stcp 代理名 server_name", "对端那条 stcp 隧道的名称"),
            ("secret_key", "与对端 stcp 代理完全一致"),
            ("绑定端口 bind_port", "本机访问入口端口（访问它即到达对端服务）"),
            ("绑定地址 bind_addr", "入口监听地址，默认 127.0.0.1；给局域网其它人用时改成 0.0.0.0"),
        ],
        "required": "server_name / secret_key / bind_port",
        "notes": [
            "方向选「访问端」、类型选 stcp；不需要填本地服务字段",
            "server_name 必须与对端代理名一字不差；密钥不一致会连接被拒",
            "高级参数可加 transport.useEncryption=true（stcp 本身已有加密，一般不必重复开）",
        ],
        "example": '[[visitors]]\nname = "mysql-visitor"\ntype = "stcp"\nserverName = "mysql-safe"\nsecretKey = "与对端一致"\nbindAddr = "127.0.0.1"\nbindPort = 13306',
    },
    "visitor-sudp": {
        "title": "sudp 访问端 · 去连别人的 sudp 服务",
        "summary": "sudp 的访问端：在本机开 UDP 入口，转发到对端的 sudp 代理。",
        "fields": [
            ("要访问的 sudp 代理名 server_name", "对端那条 sudp 隧道的名称"),
            ("secret_key", "与对端一致"),
            ("绑定端口 bind_port", "本机 UDP 访问入口端口"),
            ("绑定地址 bind_addr", "默认 127.0.0.1"),
        ],
        "required": "server_name / secret_key / bind_port",
        "notes": [
            "入口是 UDP 端口，测试用 dig @127.0.0.1 -p 绑定端口 而不是 curl",
            "对端与访问端两台 frpc 都要保持在线；UDP 会话有超时，空闲后首包可能略慢",
        ],
        "example": '[[visitors]]\nname = "dns-visitor"\ntype = "sudp"\nserverName = "dns-safe"\nsecretKey = "与对端一致"\nbindAddr = "127.0.0.1"\nbindPort = 1053',
    },
    "visitor-xtcp": {
        "title": "xtcp 访问端 · P2P 访问",
        "summary": "xtcp 的访问端：尝试与对端打洞直连（不走 frps 带宽）；打洞失败自动回落中转。",
        "fields": [
            ("要访问的 xtcp 代理名 server_name", "对端那条 xtcp 隧道的名称"),
            ("secret_key", "与对端一致"),
            ("绑定端口 bind_port", "本机访问入口端口"),
            ("绑定地址 bind_addr", "默认 127.0.0.1"),
        ],
        "required": "server_name / secret_key / bind_port",
        "notes": [
            "两端 NAT 都是对称型时打不通，自动走 frps 中转（体验同 stcp）",
            "两端 frpc 版本不一致可能导致打洞失败，建议同版本",
        ],
        "example": '[[visitors]]\nname = "p2p-ssh-visitor"\ntype = "xtcp"\nserverName = "p2p-ssh"\nsecretKey = "与对端一致"\nbindAddr = "127.0.0.1"\nbindPort = 6022',
    },
}

# Shared notes appended to every entry on render.
COMMON_NOTES = [
    "名称规则：字母/数字开头，可含 . _ -，最长 64 字符；同一客户端内唯一",
    "所有类型都支持「高级参数 JSON」：transport.*（加密/压缩/限速）、healthCheck.*、loadBalancer.*、"
    "metadatas.*、annotations.*，以及 plugin 对象（配了 plugin 就不需要本地端口，由 frpc 内置插件提供服务，"
    "如 static_file / http_proxy / socks5 / unix_domain_socket / https2http）",
    "改完任何隧道都要点「下发配置」才会生成新 frpc.toml 并通知客户端热加载",
]


def get(kind: str, typ: str) -> dict | None:
    return DOCS.get(f"{kind}-{typ}")


def ordered() -> list[tuple[str, dict]]:
    """Stable display order: proxies first (matches PROXY_TYPES), then visitors."""
    order = [f"proxy-{t}" for t in ("tcp", "udp", "http", "https", "stcp", "sudp", "xtcp", "tcpmux")]
    order += [f"visitor-{t}" for t in ("stcp", "sudp", "xtcp")]
    return [(k, DOCS[k]) for k in order if k in DOCS]
