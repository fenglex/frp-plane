# frp-plane 设计方案

| 项 | 内容 |
|---|---|
| 文档版本 | v0.4（草案） |
| 日期 | 2026-12-11 |
| 状态 | 待评审 |
| 技术栈 | Python 3.11+ / FastAPI / SQLite(WAL) / Jinja2 / 原生 JS / Typer |
| 变更记录 | v0.4：补官方原生界面边界（1.6.1 节），明确禁用 `[store]` 并落入 4.2/9.2/11/17/附录 A；新增待确认问题 6<br>v0.3：明确 Web 界面为一级目标（G7），CLI 降为启动器与运维工具；新增 G7、页面路由、界面结构要点、功能对等表，M1 范围改为以界面最小闭环为准<br>v0.2：第 1 章扩写为 8 节（场景、问题根源、痛点、替代路径、前提条件、约束、术语）<br>v0.1：初版 |
| 技术栈 | Python 3.11+ / FastAPI / SQLite(WAL) / Jinja2 / Typer |
| 依赖对象 | fatedier/frp v0.72.0（当前最新稳定版，2026-11-04 发布） |

---

## 1. 背景

### 1.1 一句话定位

frp-plane 是 frp 的一个**旁路控制面**：它不参与任何数据转发，只在服务端集中托管隧道定义，为每台客户端渲染出 `frpc.toml`，借助 frp 官方提供的校验与重载能力让变更生效。它**不修改 frp 一行源码，也不内嵌 frp 的 Go 包**。

### 1.2 使用场景与现状拓扑

典型部署形态如下（若与实际环境不符，需在评审时纠正，因为这会影响第 6 章的字段设计与第 13 章的信任边界）：

- **一端**是部署在边界或公网的 `frps`，作为唯一入向暴露点；
- **另一端**是分散在内网各处的若干台机器，每台运行 `frpc`，把本地端口反向暴露出去，常见目标为 SSH（22）、内网 Web 服务（如 8080/3000）、数据库（3306/5432）、远程桌面（3389）等；
- **中间**没有统一的配置管理中心。每台客户端的 `frpc.toml` 是**独立演化**的，由当初部署它的人按需手改，此后无人维护。

frp 本身是优秀的传输层实现，本方案不对它做任何评价。问题不在 frp，而在于「配置由谁持有」这件事在规模扩大后会失控——原因见下一节。

### 1.3 问题的技术根源：配置归属模型

frp 的设计把**转发目标的定义权**完全交给了客户端。三条从源码核实的事实共同锁死了这一点（详见附录 A）：

| 事实 | 直接后果 |
|---|---|
| `ServerConfig` 的字段集里**不存在** `proxies` / `visitors` / `routes`；frps 端只能配 `bindPort`、`allowPorts`、`vhostHTTPPort`、`subDomainHost`、`transport`、`httpPlugins` 等 | 服务端无法声明「把 frps:60022 转发到客户端 A 的 22 端口」这类规则 |
| `httpPlugins` 的 `NewProxy` 钩子能拒绝或改写载荷，但**载荷中不含 `localIP` / `localPort`** | 即便写服务端插件，也只能做准入裁决，不能改变流量落点 |
| 管理 API（`/api/reload`、`/api/config`、`/api/status`）挂在 **frpc** 的 `webServer` 上，不在 frps 上 | 想改配置必须能访问到客户端，服务端没有反向控制通道 |

因此「在 frps 的配置文件里指定转发到哪个客户端」在当前架构下**不可实现**，这不是配置项没找到，而是模型上不提供。可行的近似机制（STCP/XTCP + visitor、VirtualNet、SSH Tunnel Gateway）都不是等价替换，取舍已在第 4.2 节说明。

> 需要澄清一个常见误解：frps 能做的是**准入**——用 `allowPorts` 限制可申请的远程端口区间、用插件按 token 或用户名拒绝登录、用 `maxPortsPerClient` 限制单客户端隧道数量。这些都属于「允许/不允许」，而不是「转发到哪里」。本方案利用前者做安全兜底，但不指望后者。

### 1.4 直接运维后果

在上述模型下，隧道数量与客户端数量一旦增长，会依次暴露五类问题：

| 编号 | 痛点 | 具体表现 |
|---|---|---|
| P1 | 变更路径长 | 新增一条隧道要 SSH 到对应客户端 → 编辑 TOML → 重启 frpc 或用 curl 触发 reload → 人工回 frps 侧确认端口已占用。一次变更 5 分钟起步，且依赖操作者记得每步 |
| P2 | 配置漂移 | 客户端上的文件被手工改过、被别处脚本覆盖、或与文档不符。没人能回答「现在这条隧道到底是怎么配的」 |
| P3 | 无审计 | 谁在什么时候改的、改了什么、为什么改，全部缺失。出故障只能靠猜 |
| P4 | 无回滚 | 改错了只能凭记忆改回去。若原文件没备份，等于不可恢复 |
| P5 | 版本不一致 | 各客户端的 frpc 二进制版本参差，同一条配置在不同版本上行为不同，故障难以复现 |

这五点的共同特征：**它们都不是 frp 的缺陷，而是缺少一层配置托管**。P1/P4 需要「集中定义 + 快照」，P2/P5 需要「期望态与实际态的比对」，P3 需要「变更留痕」。这正是本项目的范围。

### 1.5 评估过的替代路径及放弃理由

在确定「零源码改动」这一约束之前，以下三条路径都被评估过，逐条记录以便后续回溯：

| 路径 | 做法 | 放弃理由 |
|---|---|---|
| A. 内嵌 frp 的 Go 包 | 用 `client.NewService(ServiceOptions)` + 自定义 `source.Source` 实现配置源，把控制面直接编进 frpc | 可行且最优雅，但需要修改构建方式并长期跟随 frp 上游 API 演进（`ConfigSourceAggregator`、`UpdateAllConfigurer` 等接口在版本间有变动）。**违背本次的硬约束** |
| B. 换用 nps | nps 原生支持服务端定义隧道（这正是本项目的目标形态） | 三个否决点：许可证为 **GPL-3.0**（有传染性，闭源内嵌有法律风险）；上游 `ehang-io/nps` 最后提交为 2024-05，已实质停更（虽有 `djylb/nps` 等活跃分支，但属社区分叉，长期支持无保证）；需要整体迁移隧道配置并重做客户端分发，迁移成本高于自建 |
| C. 采用现成 frp 管理面板 | `VaalaCat/frp-panel`（Master + Agent）、`jiqinga/frp-web`、`dreamstation625/dfpanel`、`27260102/frp-admin`、`frpc-operator` 等 | 这些项目都完整解决本问题，但代价是要么引入一套常驻 Agent（frp-panel 需 HTTP 9881 + gRPC 9882）、要么采用 AGPL-3.0、要么绑定 Kubernetes CRD。本项目真实需求只占其能力的很小一部分（无多租户、无流量统计、无图形化拓扑），引入整套系统反而扩大运维面与安全面 |

选择自建的理由不是「造轮子更好」，而是：**需求边界窄 + 约束明确 + 官方已备齐原语**，三点同时成立时，自建的总成本低于引入与适配。

### 1.6 使本方案成立的前提条件

frp 官方已提供以下运行时能力，本方案完全建立在其上，不自造机制：

| 原语 | 能力 | 在本方案中的角色 |
|---|---|---|
| `frpc verify -c <file>` | 离线静态校验，与 reload **共用同一代码路径**（`LoadClientConfig` + `ValidateAllClientConfig`），会展开 `includes`，失败退出码非 0 | **唯一的校验权威**。控制面在渲染后调它做 dry-run，客户端在落盘后调它做二次确认 |
| `GET /api/reload?strictConfig=true` | 从配置文件重新加载 → 校验 → 通过才原子应用 | **唯一的生效触发器** |
| `PUT /api/config` | 仅把请求体写入配置文件（权限 0600），**不触发生效** | 只做「写文件」，与 reload 解耦，因此顺序由本方案掌控 |
| `GET /api/status` / `GET /api/config` | 回读各代理的 `WorkingStatus` 与当前配置原文 | 生效后的一致性核对与漂移检测 |

同时必须承认这套机制的**能力边界**，它们直接决定了非目标（第 2.2 节）：

1. **热更新范围有限**：只有 `[[proxies]]` / `[[visitors]]` 段可热更；`serverAddr`、`serverPort`、`auth.*`、`transport.*`、`featureGates`、`webServer`、`log` 改动必须重启进程。
2. **只能生成，不能扩展**：无法新增代理类型，无法改变 frp 的转发语义，无法介入数据面。
3. **校验不等于可用**：`verify` 只证明配置「合法」，不证明 frps 会准入、不证明远程端口空闲、不证明目标端口真的在监听。这三件事必须在 reload 之后用 `/api/status` 与 frps 侧观测补上。

#### 1.6.1 官方原生界面与本项目的关系（避免重复建设，也避免冲突）

frp 自带两个 Web 界面和一个动态配置机制，必须先厘清各自的能力边界，否则会出现「做了两套重叠的东西」或「两套东西互相覆盖」：

| 官方能力 | 开启方式 | 能力 | 与本项目的关系 |
|---|---|---|---|
| frps Dashboard | `frps.toml` 的 `webServer.addr/port/user/password`（默认 7500） | **只读**：`/api/serverinfo` 看版本与流量、`/api/proxy/{type}` 按类型列代理、`/api/traffic/{name}` 看单代理流量；唯一的写操作是 `DELETE /api/proxies?status=offline` 清理离线代理 | **不替代控制面**。它看得到「谁连上来了」，看不到也改不了「谁该连到哪里」。保留启用，作为第 15 章之外的旁证观测点；不接入其 API，避免多一条耦合 |
| frpc Admin UI | `frpc.toml` 的 `webServer.addr/port`（默认 7400） | 浏览器内查看本机代理状态、触发 reload、改写配置文件 | 本方案**正是依赖它**（`/api/reload`、`/api/status`），但只听 `127.0.0.1`，不对外暴露 |
| frpc Store | `frpc.toml` 的 `[store] path = "./db.json"` | 运行时通过 Admin UI 或 API 增删改 proxies/visitors，无需重启；条目持久化，重启自动恢复；**与配置文件并存，重名时 Store 优先** | **本方案明确禁用**，理由见下 |

关于 Store，必须单独说明为什么禁用而不是采用。它是官方提供的「动态代理管理」，看起来正好是所需能力，但与「文件即真相」这条原则直接冲突：

1. **优先级反了**。Store 条目在重名时优先于配置文件。控制面渲染出的文件配置会被一条陈旧的 Store 条目静默覆盖，而控制面看到的 hash 与回执一切正常——这是最难定位的一类故障。
2. **离线校验失效**。`frpc verify` 只校验文件，看不见 `db.json` 里的条目，等于把一部分生效配置放到了校验体系之外。
3. **回滚不完整**。整文件快照回滚无法覆盖 Store，回滚后实际行为可能与快照不一致。

因此本方案的处理是：渲染的主配置**不包含** `[store]` 段；`doctor` 与客户端执行体在每次运行前检查该段是否存在、`db.json` 是否非空，命中即上报 `failed` 并告警（第 9、11 章）。若未来确需动态条目，宁可扩展本项目的渲染与下发通道，也不引入第二个配置源。

### 1.7 项目约束

以下六条是方案设计时的硬边界，所有取舍都以其为前提：

| 编号 | 约束 | 影响的设计决定 |
|---|---|---|
| C1 | **不修改 frp 源码，不内嵌 Go 包** | 只能用文件 + HTTP API 交互（第 4.2 节） |
| C2 | **控制面不得成为运行依赖** | 采用「客户端按最后配置自启」+ 客户端侧缓存，控制面停机不影响隧道（G5） |
| C3 | 单机部署，规模为数十台客户端量级 | 存储选 SQLite 而非 PostgreSQL（第 4.2 节） |
| C4 | 第一版不做常驻长连接 Agent | 拉取式轮询 + 极薄执行体，规避 NAT 与连接管理 |
| C5 | 不引入前端构建链 | Jinja2 服务端渲染，去掉 Node 工具链 |
| C6 | frp 二进制与被管理对象版本必须一致 | 校验时强制使用对应版本，找不到匹配版本即拒绝校验，不回落 latest（第 8 章） |

### 1.8 术语

| 术语 | 含义 |
|---|---|
| 控制面 | 本项目，即 frp-plane 服务本体 |
| 客户端 / 节点 | 运行 frpc 的被管理机器，也是配置落地的对象 |
| 隧道 / tunnel | 一条转发规则，渲染后对应一个 proxy 或 visitor 段 |
| 期望态（desired） | 控制面数据库中定义的目标配置及其实体 hash |
| 实际态（applied） | 客户端最近一次成功 reload 并回执的配置 hash |
| 漂移（drift） | 期望态与实际态 hash 不一致 |
| 快照（snapshot） | 某次变更前的完整配置存档，用于回滚 |
| 执行体 | 客户端侧定时运行的极薄脚本/程序，负责拉取、校验、替换、重载、回执 |

## 2. 目标与非目标

### 2.1 目标

| 编号 | 目标 | 验收口径 |
|---|---|---|
| G1 | 服务端集中定义隧道 | 所有转发规则在控制面（Web 界面或 API）CRUD，客户端不手工改配置 |
| G2 | 变更自动生效 | 无需重启 frpc 进程，代理段变更在 60 秒内生效 |
| G3 | 变更前可校验 | 推送前静态校验通过率 100%，坏配置不落盘 |
| G4 | 变更可回滚 | 任一时刻可退回到历史快照，操作可追溯 |
| G5 | 控制面非运行依赖 | 控制面不可用时，客户端仍可按最后配置正常启动并工作 |
| G6 | 二进制自管理 | 自动获取指定/最新 frp 发行包，校验完整性，多版本共存 |
| **G7** | **服务端 Web 管理界面** | **日常全部操作（新增客户端、增删改隧道、下发生效、查看状态与差异、回滚、查审计）均可在浏览器内完成，无需登录服务器** |

G7 是**一级目标**，不是 G1 的附属品。判定方式很直接：部署完成后，运维人员从「打开浏览器」到「一条新隧道在客户端生效」，中间不需要打开终端。

### 2.2 非目标

- 不实现 frp 协议的替代或扩展，不新增代理类型；
- 不做多租户计费、配额结算；
- 不做常驻长连接 Agent（第一版为拉取式）；
- 不引入前端构建链（Vue/React + Node 工具链）：界面采用 Jinja2 服务端渲染 + 原生 JS（必要时引入单个 HTMX 脚本文件），保持零 npm 依赖、零 `node_modules`。**注意：限制的是构建链，不是界面本身——Web 界面是主要交互入口**；
- 第一版不含 Windows 执行体（若确实存在 Windows 客户端，执行体改为 Go 单二进制，界面对此无影响）。

> 关于 CLI 的定位，需要说明以免误读：本项目提供 `frp-plane` 命令行，但它只承担**启动与运维**（首次初始化、拉取二进制、启动服务、健康自检、批量应急操作）。**日常管理走 Web 界面**。两者共用同一个服务层，不存在「只能 CLI 做」的功能。

## 3. 设计原则

1. **文件即真相**：配置始终以客户端磁盘上的 `frpc.toml` 为唯一真相源，控制面只负责生成与校验。
2. **失效安全**：任何一步失败都必须回退到「可用状态」，不允许出现「配置已改但不可用」的中间态。
3. **单一校验权威**：配置合法性只由官方 `frpc verify` 判定，不在 Python 侧重写字段规则；Python 侧只做结构性预检。
4. **可追溯**：每次生效都对应一条快照记录 + 一条回执记录，事后可完整还原「谁、何时、改了什么、是否生效」。
5. **界面与 CLI 同源**：所有业务能力实现在 `service.py` 一层，Web 路由与 CLI 子命令都只是它的调用方。禁止把逻辑写进视图函数或命令回调——否则「界面上能做、CLI 上做不到」这类割裂会立刻出现。
6. **界面优先**：新增任何能力，先确定它在 Web 界面上落成什么形态（哪个页面、哪个操作、失败如何提示），再决定是否需要 CLI 入口。反过来做的结果是界面变成事后拼接的表单，与领域模型错位。

## 4. 总体架构

```
┌─────────────────┐
│ 浏览器 Web 界面  │  ← 运维人员日常操作入口
└────────┬────────┘
         │ HTTPS + session
┌────────▼───────────────────────────┐
│        控制面 frp-plane          │
│  FastAPI（HTML 页面 + JSON API）    │
│  SQLite(WAL) · Jinja2 · service.py │
│  data/bin/  多版本 frpc 缓存        │
│  data/snaps/ 历史快照               │
└─────────────┬──────────────────────┘
              │  HTTPS，客户端主动拉取
              │  GET /desired  ·  POST /ack
      ┌───────┴────────┐
      │                │
┌─────▼──────┐   ┌─────▼──────┐
│ 客户端 A    │   │ 客户端 B    │
│ frpc        │   │ frpc        │
│ timer 执行体│   │ timer 执行体│
└─────┬──────┘   └─────┬──────┘
      │  frp 协议        │
      └───────┬─────────┘
         ┌────▼─────┐
         │   frps   │  ← 公网入口，官方二进制
         └──────────┘
```

### 4.1 组件职责

| 组件 | 职责 | 不负责 |
|---|---|---|
| 控制面 | 隧道定义、渲染、校验、快照、下发、回执核对、审计；渲染 HTML 页面与提供 JSON API | 不代理流量、不转发数据 |
| Web 界面 | 浏览器内的客户端/隧道/变更/快照/审计操作，状态可视化、diff 展示、失败原因呈现 | 不直接访问数据库、不直接调 frpc，一律经 `service.py` |
| 客户端执行体 | 拉取期望配置、本地校验、原子替换、触发重载、上报回执 | 不决定配置内容 |
| frpc | 建立隧道、执行代理、提供管理 API | 不管理配置来源 |
| frps | 公网入口与中继、准入控制 | 不定义转发规则 |

### 4.2 关键决策与取舍

| 决策点 | 选择 | 备选 | 理由 |
|---|---|---|---|
| 下发模式 | 客户端轮询拉取 | 控制面推送 / 长连接 | 无 NAT 问题、无连接管理、天然自愈；代价是 30–60s 延迟 |
| 生效机制 | 写文件 + `GET /api/reload` | 内嵌 frp 库调 API | 满足「不改源码」约束；reload 与启动同源，行为一致 |
| 写入通道 | 单一文件源，**禁用** `[store]` | 用 frpc Store API 做运行时 CRUD | Store 重名时优先于文件，会让控制面的期望态被静默覆盖；且 `verify` 看不到它，回滚也覆盖不到（1.6.1 节） |
| 校验时机 | 推送前（控制面 dry-run）+ 落盘后 reload 前（客户端本地） | 仅依赖 reload 校验 | 双保险；坏配置永不落到正式文件 |
| 配置组织 | `includes` 分片，一客户端一目录 | 单一整文件 | 变更粒度小、diff 可读、删文件即下线 |
| 存储 | SQLite 单文件 | PostgreSQL / MySQL | 规模匹配、零运维；写入串行化即可满足 |
| 页面形态 | Jinja2 服务端渲染 + 原生 JS | Vue/React SPA | 零 npm 依赖、无构建产物、升级只需换 Python 包；单机数十客户端的交互复杂度远达不到需要 SPA 的程度 |
| 交互增强 | 局部刷新用原生 `fetch` + 服务端返回 HTML 片段 | 引入 HTMX / Alpine | 先不加依赖；若表单校验与局部刷新代码重复过多，再引入单个 `htmx.min.js`（约 48KB）作为可回收的技术债 |
| 界面入口 | Web 为日常主入口 | CLI 为日常入口 | 见 2.2 定位：CLI 只做启动与运维，避免「会敲命令才能用」 |

## 5. 模块划分

```
frp-plane/
├── cli.py                  # Typer 入口，子命令注册
├── app/
│   ├── main.py             # FastAPI 应用装配：中间件、路由挂载、模板引擎
│   ├── pages/              # HTML 路由（浏览器）—— 主交互面
│   │   ├── dashboard.py    # 总览：客户端状态矩阵、告警、最近变更
│   │   ├── clients.py      # 客户端列表 / 详情 / 新建 / 编辑
│   │   ├── tunnels.py      # 隧道列表 / 新建 / 编辑 / 启停 / 删除
│   │   ├── changes.py      # 变更记录、下发、回执、diff 查看
│   │   ├── snapshots.py    # 快照列表、内容预览、回滚确认
│   │   ├── audit.py        # 审计查询
│   │   └── auth_pages.py   # 登录、登出、改密
│   ├── api/                # JSON API：客户端拉取 + 自动化对接
│   ├── auth.py             # 会话、密码哈希、CSRF、角色
│   ├── models.py           # SQLAlchemy 模型
│   ├── db.py               # 连接、WAL 设置、PRAGMA user_version 迁移
│   ├── render.py           # 配置渲染（主配置 + 分片）
│   ├── validate.py         # 调用 frpc verify，解析退出码与输出
│   ├── frpbin.py           # 版本解析、下载、sha256 校验、解压、manifest
│   ├── service.py          # 领域逻辑：变更编排、快照、回滚、状态核对（唯一实现层）
│   └── audit.py            # 操作审计
├── templates/
│   ├── frpc/               # 生成 frpc 配置（输出 TOML）
│   │   ├── frpc.main.toml.j2
│   │   └── frpc.proxy.toml.j2
│   └── pages/              # 界面模板（输出 HTML）
│       ├── base.html       # 布局、导航、flash 消息
│       ├── dashboard.html
│       ├── clients/        # list / detail / form
│       ├── tunnels/        # list / form
│       ├── changes/        # list / diff
│       ├── snapshots/      # list / preview
│       └── partials/       # 局部刷新片段：表格行、状态徽标、diff 块
├── static/
│   ├── app.css             # 单文件样式，无预处理器
│   └── app.js              # 表单校验、局部刷新、危险操作二次确认
└── data/
    ├── console.db
    ├── bin/                # frp_<ver>_<os>_<arch>/
    ├── staging/            # 渲染中间产物
    └── snaps/              # 快照原文（与 DB 双写，便于人工查看）
```

## 6. 数据模型

### 6.1 client

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PK | |
| name | TEXT UNIQUE | 客户端标识，分片目录名，命名规范 `[a-z0-9-]{3,32}` |
| grp | TEXT | 灰分组别，如 `default` / `canary` |
| server_addr | TEXT | 该客户端连接的 frps 地址 |
| server_port | INTEGER | 默认 8443（CLI `frps set --port` 修改持久生效） |
| token_hash | TEXT | 认证 token 的哈希，明文不入库 |
| frp_version | TEXT | 固定版本，如 `0.72.0`，校验与下发必须一致 |
| os_arch | TEXT | 如 `linux_amd64` |
| admin_port | INTEGER | frpc 本地 admin 端口，默认 7400 |
| desired_hash | TEXT | 控制面期望的配置摘要 |
| applied_hash | TEXT | 客户端回执的实际生效摘要 |
| last_seen | DATETIME | 最后一次心跳/拉取时间 |
| state | TEXT | `pending` / `ok` / `drift` / `failed` |

### 6.2 tunnel

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PK | |
| client_id | INTEGER FK | |
| name | TEXT | 代理名，同客户端内唯一 |
| type | TEXT | `tcp` / `udp` / `http` / `https` / `stcp` / `sudp` / `xtcp` / `tcpmux` |
| local_ip | TEXT | 默认 127.0.0.1 |
| local_port | INTEGER | |
| remote_port | INTEGER | tcp/udp 必填 |
| custom_domains | TEXT | http/https，逗号分隔或 JSON 数组 |
| subdomain | TEXT | http/https，依赖 frps 的 subDomainHost |
| enabled | INTEGER | 0/1，对应配置里的 `enabled` 字段 |
| extra_json | TEXT | 插件、健康检查、限速等扩展字段 |
| rev | INTEGER | 版本号，每次修改 +1 |

### 6.3 snapshot

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PK | |
| client_id | INTEGER FK | |
| rev | INTEGER | 对应隧道集合的版本 |
| config_text | TEXT | 完整渲染结果（主配置 + 展开后的分片） |
| sha256 | TEXT | 内容摘要，下发幂等的依据 |
| created_by | TEXT | 操作人 |
| created_at | DATETIME | |
| note | TEXT | 变更说明 |

### 6.4 push / ack

| 表 | 字段 | 说明 |
|---|---|---|
| push | id, snapshot_id, channel, result, error, at | 一次下发尝试的记录 |
| ack | id, push_id, verify_ok, reload_ok, applied_hash, proxies_json, at | 客户端回执，含 `/api/status` 快照 |

### 6.5 约束与索引

- `UNIQUE(client_id, name)` on tunnel —— 同客户端内代理名唯一；
- `UNIQUE(server_addr, remote_port)` on tunnel，仅对 `type in (tcp, udp)` 生效 —— 防止跨客户端抢占同一 frps 的端口；
- `INDEX(desired_hash)`、`INDEX(client_id, created_at)`。

> 说明：frp 加载阶段会做重名检查，任意两条 proxy/visitor 重名会导致整次 reload 失败。因此上述约束必须落在数据库层，不能只靠应用层校验。

## 7. CLI 设计

CLI 的定位是**启动器 + 运维工具**，不是管理主入口。日常的客户端录入、隧道增删改、下发生效、回滚、查审计都在 Web 界面上完成（G7）；CLI 负责那些「界面还没起来」或「界面不该承担」的事：首次初始化、拉取二进制、启动服务、CI 里的批量校验、故障时的应急回滚。

### 7.1 命令面

| 命令 | 作用 | 主要参数 |
|---|---|---|
| `init` | 建库、建目录、写入默认模板 | `--force` |
| `frp fetch` | 下载 frp 发行包（默认 latest） | `--version` `--os` `--arch` `--mirror` `--offline` |
| `frp list` | 列出已缓存版本与校验状态 | — |
| `frp import` | 从本地压缩包导入（离线环境） | `--file` |
| `serve` | 启动服务（Web 界面 + API 同一进程同一端口；默认仅监听 127.0.0.1:18000） | `--host` `--port` `--workers` |
| `render` | 只渲染不落快照 | `--client` `--out` |
| `verify` | 对期望配置做静态校验 | `--client` `--strict` |
| `push` | 渲染 → 校验 → 快照 → 标记 desired | `--client` `--all` `--dry-run` |
| `rollback` | 回退到历史快照 | `--client` `--snapshot` |
| `status` | 打印客户端期望/实际状态差异 | `--client` |
| `doctor` | 自检：DB、模板、二进制版本、端口冲突 | — |

### 7.2 约定

- 全部子命令支持 `--dry-run`（只算不写）与 `--json`（机器可读输出），便于接入自动化。
- 退出码：`0` 成功；`1` 参数或环境错误；`2` 校验失败；`3` 下发失败；`4` 状态不一致。
- `push` 的顺序固定为：渲染 → 校验 → 落快照 → 更新 desired，**任一步失败即中止且不改变 desired**。
- 变更类操作要求 `--note` 说明原因，写入审计。

### 7.3 功能对等要求

| 能力 | Web 界面 | CLI | 同源实现 |
|---|---|---|---|
| 客户端 增 / 改 / 删 | ✅ 必需 | ✅ 必需 | `service.clients.*` |
| 隧道的增删改、启停 | ✅ 必需 | ✅ 必需 | `service.tunnels.*` |
| 下发生效 | ✅ 必需 | ✅ 必需 | `service.push.*` |
| 回滚 | ✅ 必需 | ✅ 必需 | `service.rollback.*` |
| 状态与差异查看 | ✅ 必需 | ✅ 必需 | `service.status.*` |
| 审计查询 | ✅ 必需 | ✅ 必需 | `service.audit.*` |
| 首次初始化、拉取二进制 | ❌ 不做 | ✅ 必需 | `bootstrap.*` |
| 用户与角色管理 | ✅ 必需 | ❌ 不做 | `service.users.*` |

规则：**任何写操作必须能在 Web 上完成**；CLI 缺少某命令可以接受，但若某能力只在 CLI 上提供，视为缺陷（意味着界面无法覆盖日常运维）。`init`、`frp fetch`、`doctor` 这类不涉及数据变更的**引导类**能力只在 CLI 提供，不上界面。

## 8. frp 二进制管理

### 8.1 版本解析

1. 请求 `repos/fatedier/frp/releases/latest`，取 `tag_name`（当前 `v0.72.0`），去前缀 `v` 得版本号；
2. 支持 `--version` 钉死版本，生产环境**建议钉死**，不跟随 latest；
3. 版本号与客户端 `frp_version` 必须一致，否则拒绝用该二进制做校验（详见 8.4）。

### 8.2 资产命名规则（已核对 v0.72.0 实际资产）

| 平台 | 文件名模式 |
|---|---|
| Linux | `frp_<ver>_linux_<arch>.tar.gz` |
| macOS | `frp_<ver>_darwin_<arch>.tar.gz` |
| Windows | `frp_<ver>_windows_<arch>.zip` |
| 校验和 | `frp_sha256_checksums.txt`（固定名，不含版本号） |

注意三点：

- 架构集合含 `amd64` `arm64` `arm` `arm_hf`（硬浮点）`mips` `mipsle` `mips64` `mips64le` `riscv64` `loong64`；
- **官方已不再产出 386 构建**，旧设备需自行编译；
- `arm_hf` 是唯一带变体标记的包，选择架构时必须显式区分。

### 8.3 完整性与落盘

1. 先取 `frp_sha256_checksums.txt`，解析出目标包的 SHA-256；
2. 下载压缩包，边下边算摘要，与清单比对，不一致立即删除并报错；
3. 解压到 `data/bin/frp_<ver>_<os>_<arch>/`，仅保留 `frpc`（需要时保留 `frps`）与 `manifest.json`；
4. `manifest.json` 记录：版本、平台、SHA-256、下载 URL、下载时间、来源（官方/镜像/导入）；
5. 维护 `data/bin/current` 软链指向最近使用版本，仅供人工排查，不作为选择依据。

### 8.4 版本选择规则

- 校验某客户端配置时，只允许使用 `version == client.frp_version` 的二进制；
- 缺失时**报错退出**，不允许回落到 latest——不同版本的字段定义与严格模式行为会变，用错版本得到的「校验通过」是错误结论；
- `doctor` 检查：所有 client 引用的版本是否都已缓存、manifest 是否完整。

### 8.5 网络与离线

- `--mirror <prefix>`：替换下载前缀，适配内网镜像；
- `--offline`：只允许使用本地缓存，缺失即失败；
- `frp import`：从内网介质导入，导入后同样计算摘要并写 manifest；
- 生产建议：预置所需版本，禁止运行时依赖外网可达。

## 9. 配置组织与渲染

### 9.1 分片结构

```
/etc/frp/
├── frpc.toml                      # 主配置，稳定不变
└── conf.d/
    └── <client-name>/
        ├── ssh.toml               # 一条隧道一个文件
        └── web-api.toml
```

主配置负责 `serverAddr`、`serverPort`、`auth`、`includes`、`webServer`、`log`；分片只含 proxy/visitor。

**reload 时会重新展开 `includes` 的通配路径**，因此：新增隧道=新增文件，下线=删文件，修改=改对应文件。主配置无需变动。

### 9.2 渲染规则

| 规则 | 说明 |
|---|---|
| 命名 | `<租户>-<服务>-<协议>`，小写字母数字与连字符，全局唯一 |
| 软删除 | 下线用 `enabled = false`，不立即删文件，保留可回滚窗口 |
| 转义 | 所有注入值做 TOML 字符串安全处理，禁止直接拼接 |
| 密钥 | `auth.token` 由模板变量注入，不写入数据库、不进日志 |
| 确定性 | 同一输入必须产出字节级一致的输出，否则哈希幂等失效；分片按名称排序渲染 |
| 禁用 Store | 主配置**不渲染** `[store]` 段。渲染前若发现该段存在、或客户端 `db.json` 非空，判为不合规并拒绝下发（1.6.1 节） |

### 9.3 热配置与冷配置边界

| 类别 | 字段 | 生效方式 |
|---|---|---|
| 热 | `[[proxies]]`、`[[visitors]]` 全部字段 | `GET /api/reload` 生效 |
| 冷 | `serverAddr`、`serverPort`、`auth.*`、`transport.*`、`featureGates`、`webServer`、`log` | 必须重启 frpc 进程 |

控制面对冷配置变更走独立流程：生成文件 → 人工确认 → 编排重启（`systemctl restart frpc`）→ 回执核对，且必须选择维护窗口。第一版可以只做「检测并告警，不自动执行」。

## 10. 变更流程与状态机

### 10.1 正常流程

| 步骤 | 执行方 | 动作 | 失败处理 |
|---|---|---|---|
| 1 | 控制面 | 修改隧道记录，`rev+1` | 回滚事务 |
| 2 | 控制面 | 渲染主配置 + 分片到 `staging/` | 中止，状态 `failed` |
| 3 | 控制面 | `frpc verify`（对应版本，严格模式） | 中止，保留旧 desired |
| 4 | 控制面 | 写 snapshot，计算 sha256 | 中止 |
| 5 | 控制面 | 更新 `desired_hash`，client 状态置 `pending` | 中止 |
| 6 | 客户端 | timer 轮询 `GET /desired`，比对 hash | 下次重试 |
| 7 | 客户端 | hash 相同 → 直接退出（**不 reload**） | — |
| 8 | 客户端 | 下载到临时文件（同目录） | 丢弃，下次重试 |
| 9 | 客户端 | 本地 `frpc verify` | 丢弃临时文件，正式文件不动，上报失败 |
| 10 | 客户端 | `rename` 覆盖 → `GET /api/reload?strictConfig=true` | 回滚文件 + 重新 reload，上报失败 |
| 11 | 客户端 | 采集 `/api/status`，`POST /ack` | 重试上报 |
| 12 | 控制面 | 比对 applied_hash 与 proxies 状态 | 不一致则自动 rollback + 告警 |

### 10.2 状态定义

| 状态 | 含义 | 进入条件 |
|---|---|---|
| `ok` | 期望与实际一致且全部代理运行中 | applied_hash == desired_hash 且无异常代理 |
| `pending` | 已下发未回执 | desired_hash 更新后 |
| `drift` | 回执 hash 与期望不符，或存在非运行态代理 | 核对失败 |
| `failed` | 校验或重载失败 | 客户端上报错误 |

### 10.3 关键约束

- **hash 相同必须直接退出**：否则 60 秒一次的定时任务会周期性重建代理，造成连接抖动。
- **先校验后替换**：任何情况下都不允许把未通过校验的配置 rename 到正式路径。
- **reload 必带 `strictConfig=true`**：默认是非严格模式，字段名错误会被静默忽略。
- **reload 失败必须回滚文件**：reload 校验失败不会改变运行状态，但磁盘上已是坏配置，若不回滚，下次重启即失败。

## 11. 客户端执行体规范

| 项 | 要求 |
|---|---|
| 触发 | systemd timer，30–60 秒，`Persistent=true` 保证宕机后补跑 |
| 并发 | 全局文件锁，避免两次执行交叠 |
| 拉取 | 带 client token，`Accept: text/plain`；支持 `If-None-Match` 减少传输 |
| 临时文件 | 与正式文件同目录，命名 `frpc.toml.tmp.<pid>` |
| 原子替换 | 同文件系统 `rename`，不做跨分区移动 |
| 校验 | 本机 `frpc verify -c <tmp>`，必须显式传路径（不传会以 0 退出，误导脚本） |
| 重载 | 本地 `GET http://127.0.0.1:<admin_port>/api/reload?strictConfig=true` |
| 上报 | `POST /ack`，含 applied_hash、reload 结果、`/api/status` 精简结果；失败进本地队列重试 |
| 配置源一致性 | 每次运行前检查主配置是否含 `[store]` 段、`db.json` 是否存在且非空；命中即上报 `failed` 并告警，本次不执行任何替换 |
| 离线 | 控制面不可达时静默退出，不触碰现有配置，不重启 frpc |
| 日志 | 结构化单行，脱敏 token，保留最近 7 天 |

## 12. 接口与界面

### 12.1 JSON API

| 端点 | 方法 | 用途 | 鉴权 |
|---|---|---|---|
| `/api/v1/clients/{id}/desired` | GET | 返回期望配置（文本）与 hash | client token |
| `/api/v1/clients/{id}/ack` | POST | 上报回执 | client token |
| `/api/v1/clients` | GET/POST | 客户端 CRUD | session |
| `/api/v1/tunnels` | GET/POST/PUT/DELETE | 隧道 CRUD | session |
| `/api/v1/snapshots` | GET | 历史快照列表/详情 | session |
| `/api/v1/push` | POST | 触发下发（渲染+校验+标记） | session |
| `/api/v1/rollback` | POST | 回退到指定快照 | session |
| `/api/v1/healthz` | GET | 健康检查 | 无 |
| `/api/v1/metrics` | GET | 指标（可选） | 内网 |

约定：所有写操作返回审计 ID；错误统一为 `{code, message, detail}`，`detail` 不回显密钥。API 与页面共用同一批 `service.py` 函数，页面上的每次提交最终都落到这些端点背后的同一段逻辑。

### 12.2 页面路由

HTML 页面与 JSON API 挂在同一进程、同一端口，通过路径前缀区分（`/` 为页面，`/api/` 为接口）。

| 路由 | 页面 | 核心内容 |
|---|---|---|
| `GET /` | 总览看板 | 客户端状态矩阵（`ok`/`pending`/`drift`/`failed` 计数与色块）、待处理告警、最近 10 次变更、frp 版本分布 |
| `GET /clients` | 客户端列表 | 名称、frps 地址、版本、状态徽标、最后上报时间、隧道数；支持按状态与分组筛选 |
| `GET /clients/new` `GET /clients/{id}/edit` | 客户端表单 | 名称、frps 地址/端口、frp 版本、`os/arch`、admin 端口、分组、token（只写不回显） |
| `GET /clients/{id}` | 客户端详情 | 该客户端的隧道表、期望/实际 hash 对比、最近回执、`/api/status` 代理运行态、操作按钮（下发、回滚、编辑） |
| `GET /clients/{id}/tunnels/new` `GET /tunnels/{id}/edit` | 隧道表单 | 按 `type` 动态显示字段（tcp/udp 显示 `remotePort`；http/https 显示域名/子域名），提交前就地做结构性预检 |
| `GET /changes` | 变更记录 | 每次 push：谁、何时、哪台、结果、校验输出、错误原因 |
| `GET /changes/{id}` | 变更详情 | 渲染前后 diff（TOML 逐行对比）、`frpc verify` 原始输出、回执明细 |
| `GET /snapshots` | 快照列表 | rev、sha256 前 8 位、操作人、时间、备注 |
| `GET /snapshots/{id}` | 快照预览 | 完整配置文本（只读、等宽字体），带「回滚到此版本」按钮 |
| `GET /audit` | 审计 | 按操作人/对象/时间过滤 |
| `GET /login` `POST /login` `POST /logout` | 认证 | 用户名密码登录；失败次数限速 |
| `GET /users`（M3） | 用户管理 | 账号、角色（`admin`/`operator`/`viewer`） |

### 12.3 界面结构要点

1. **状态优先于表单**。首页第一屏是状态矩阵而非操作按钮；运维最常做的动作是"看现在是否正常"，其次才是"改"。（2026-12-21 起：独立「总览」页已移除，首页即「客户端」列表，每行直接显示 连接/配置/运行 三个状态。）
2. **危险操作必须显式确认**。下发、回滚、删除隧道、删除客户端统一走二次确认弹层，并要求填写变更说明（写入审计，与 CLI 的 `--note` 同义）。
3. **失败必须可诊断**。校验失败时，页面上直接展开 `frpc verify` 的原始 stderr，并把出错字段用锚点定位到表单对应输入框；不允许只显示"操作失败"。
4. **差异可视化**。变更详情页给出"上次生效版本 vs 本次期望版本"的逐行 diff，字段级高亮新增/修改/删除。
5. **不引入图表库**。流量与状态趋势用 CSS 柱状/色块表达即可；真需要时序图时读 `frps` 的 `/metrics`（Prometheus），不在本项目内重造监控。
6. **无 JS 也能完成核心流程**。所有表单为原生 `POST` + 重定向（PRG 模式），JS 只做体验增强；这样界面在弱终端、无脚本环境下仍可用，也避免了前端状态与后端不一致。

### 12.4 交互约定

- 表单提交采用 Post/Redirect/Get，避免刷新重复提交；
- 浏览器写操作使用会话绑定的 CSRF token 并校验同源；JSON API 只认浏览器会话（API Key 已于 2026-12-21 / 0.10.0 移除）；服务端本机 CLI 直接操作数据库、无需密码；
- 长耗时操作（下发、回滚）先落任务记录再异步执行，页面轮询任务状态，**不允许**让浏览器请求挂住等待客户端 60 秒的拉取周期。

## 13. 安全设计

| 面 | 风险 | 措施 |
|---|---|---|
| 网络 | 控制面暴露公网 | 仅监听 127.0.0.1 或内网；前置反代 + IP 白名单；可选 mTLS |
| 认证 | 客户端 token 泄露 | 每客户端独立 token，可轮换，只读自己的 desired；token 哈希入库 |
| 界面/API 登录 | 未授权访问管理面 | 用户名密码（scrypt 哈希）+ 会话 Cookie（`HttpOnly`、`Secure`、`SameSite=Lax`）；登录失败按来源 IP 限速（10 分钟 5 次 → 429，账号不锁死）；初始管理员随机密码仅首次打印，强制首登修改；JSON API 只认会话，无长期 API Key（已移除） |
| 会话与 CSRF | 跨站提交 | 浏览器写操作校验 CSRF token（会话绑定）与同源（`Sec-Fetch-Site`/`Origin`）；Cookie 与会话默认空闲 15 分钟超时；`serve` 默认只监听 `127.0.0.1`，对外必须经反代/TLS |
| 权限 | 误操作与越权 | 单账号 admin；Web/API 写操作需认证（会话 Cookie + CSRF 同源）；服务端本机 CLI 免认证直接操作数据库；agent 仅能读取所属客户端 desired 并上报 |
| 密钥 | 配置含 `auth.token` | 模板变量注入，不落库、不进日志、不回显页面 |
| 存储 | SQLite 泄露 | 文件权限 0600，目录 0700，定期备份 |
| 注入 | 渲染时拼接 | 严格转义；命名白名单；`extra_json` 只允许白名单键 |
| 越权 | 客户端拉取他人配置 | token 与 client_id 绑定校验，禁止跨 ID 访问 |
| 审计 | 变更不可追溯 | 每次写操作记录操作人、前后值、快照 ID、结果 |

> 信任边界：控制面拥有所有客户端的配置注入权，等价于内网横向移动能力。它必须被视为最高权限系统对待——不暴露公网、最小权限、全量审计。

## 14. 部署与运维

### 14.1 控制面

- 单机部署，`systemd` 单元 + `uvicorn`；或容器（普通 bridge 网络即可）。
- 启动方式：`frp-plane serve --host 127.0.0.1 --port 8000`。
- 首次部署顺序：`init` → `frp fetch --version 0.72.0` → `serve` → 页面录入客户端与隧道。

### 14.2 客户端

- 目录：`/etc/frp/frpc.toml`、`/etc/frp/conf.d/<name>/`、`/var/lib/frp-plane/`（状态与锁）。
- 服务：`frpc.service`（`-c /etc/frp/frpc.toml`，`webServer` 只听 127.0.0.1）+ `frp-plane-pull.timer`。
- 权限：配置文件 0600，属主为运行 frpc 的账号。

### 14.3 备份与升级

- 备份对象：`console.db`、`data/bin/manifest`、`data/snaps/`；
- 升级 frp 版本：控制面先 `frp fetch` 新版本 → 用新版本对目标客户端做 dry-run 校验 → 灰度一台 → 更新 `client.frp_version` 并重启该客户端 → 观察 → 全量；
- **模板与二进制版本绑定**：每次升级需同步评审模板字段，`doctor` 负责发现不匹配。

## 15. 可观测性

| 指标 | 采集方式 | 告警阈值（建议） |
|---|---|---|
| 客户端最近拉取时间 | `last_seen` | 超过 3 个周期未上报 |
| 期望/实际 hash 不一致 | `state == drift` | 立即告警 |
| 校验失败次数 | push/ack 记录 | 5 分钟内 ≥ 3 次 |
| 代理非运行态 | ack 中的 proxies 状态 | 任一代理非 running 超过 2 分钟 |
| 回滚发生 | 审计记录 | 立即通知 |
| 控制面自身 | `/healthz`、进程存活 | 1 分钟探测 |

日志分级：控制面记录变更全链路（请求 → 渲染 → 校验输出 → 下发 → 回执）；客户端本地日志按周期滚动。

## 16. 里程碑

| 阶段 | 范围 | 交付 | 预估 |
|---|---|---|---|
| M1 | 服务骨架 + **Web 最小闭环**：登录、客户端列表/表单、隧道列表/表单、下发、状态查看；`init`/`frp fetch`/`serve` 三个 CLI 引导命令；client 与 tunnel 两表 | 浏览器内从零录入一台客户端与一条隧道，点「下发」后能在同一页面看到生效 | 1.5 周 |
| M2 | 界面补全：总览看板、变更记录与 diff、快照预览与回滚、审计查询、用户与角色；CLI 补 `push`/`rollback`/`status` 对等命令 | 界面覆盖全部日常操作，多人协作可用 | 1.5 周 |
| M3 | 灰度分组、`doctor` 自检、告警、多版本模板治理、Prometheus 指标 | 可上生产 | 1–2 周 |

> M1 的界面只做「够用」：列表 + 表单 + 状态徽标，不做看板图表、不做 diff 高亮。但**必须从 M1 起就是可用的**，不能留到 M2 再补——否则界面会变成对已定型后端的适配层。

### 16.1 验收标准（M1）

1. 新增一条 tcp 隧道，60 秒内在客户端生效，`/api/status` 显示 running；
2. 故意写入非法字段，下发在控制面被 `verify` 拦截，客户端文件未被修改，界面直接显示 `frpc verify` 的报错原文；
3. 故意制造重名代理，整次 reload 失败且旧配置继续工作，控制面状态转为 `failed`；
4. 停掉控制面，客户端重启后仍能按最后配置正常建立隧道；
5. 回滚到上一快照，60 秒内恢复原状态；
6. **全程不打开终端**：从未登录的浏览器开始，完成「登录 → 新建客户端 → 新建隧道 → 下发 → 看到 `ok`」，仅用界面即可。

## 17. 风险登记

| 编号 | 风险 | 影响 | 应对 |
|---|---|---|---|
| R1 | frp 内部行为变更（API/字段/校验规则） | 模板与校验失效 | 版本钉死 + 模板按版本目录化 + 升级前 dry-run |
| R2 | 冷配置误改导致客户端断连 | 隧道中断 | 冷配置只告警不自动执行；变更走维护窗口 |
| R3 | SQLite 写并发冲突 | 变更失败 | WAL + 单写入者 + 变更串行化 + 重试 |
| R4 | 客户端磁盘写满或权限错误 | 配置无法更新 | 下发前检查空间与属主；失败回执 + 告警 |
| R5 | 控制面被攻破 | 全量内网暴露 | 不暴露公网、mTLS、最小权限、审计、双人确认 |
| R6 | 定时任务与手工操作并发 | 状态错乱 | 客户端文件锁 + 控制面变更锁 + 版本比较 |
| R7 | GitHub 不可达 | 无法获取二进制 | 镜像前缀 + 离线导入 + 预置缓存 |
| R8 | 客户端已启用 `[store]`，Store 条目覆盖文件配置 | 期望态被静默覆盖，hash 与回执均正常，故障极难定位 | 渲染不产出该段；执行体与 `doctor` 检测即拒发并告警；上线前对存量客户端做一次普查 |

## 18. 待确认问题

1. 客户端规模与分布（决定是否需要把轮询周期降到 10s，或改为长连接）；
2. 是否存在 Windows 客户端（决定执行体是否改用 Go）；
3. frps 是否多台、是否分环境（影响 `(server_addr, remote_port)` 唯一约束与灰度策略）；
4. 是否需要与现有 CMDB / 审批流对接（影响 API 与审计字段）；
5. `auth.token` 的现有分发方式（决定是模板注入还是外部 secret 管理）；
6. 现网客户端是否已启用 `[store]`（存在 `db.json`）。若已有，需先做一次清理与迁移，否则上线后会出现「文件已改但行为不变」的静默冲突。

---

## 附录 A：frp 相关事实清单（本方案依赖）

| 事实 | 依据 |
|---|---|
| frps 配置无 `proxies` / `routes` 字段，转发目标由 frpc 声明 | 官方 `ServerConfig` 字段清单 |
| frps Dashboard 为只读：查看服务器信息、按类型列代理、单代理流量；唯一写操作是清理离线代理 | 官方文档「Web 界面」+ `server/dashboard_api.go` |
| frpc 启用 `[store]` 后可运行时 CRUD 代理；Store 条目与配置文件并存，**重名时 Store 优先**；需开启 `webServer` 才能通过界面/API 修改 | 官方文档「Web 界面 · 动态代理管理 (Store)」 |
| `frpc verify` 与 reload 共用 `LoadClientConfig` + `ValidateAllClientConfig` | frpc 源码 `cmd/frpc/sub/verify.go` 与 `client/config_manager.go` |
| `frpc verify` 离线、失败退出码非 0；**不传 `-c` 时打印提示并以 0 退出** | 同上 |
| `PUT /api/config` 仅写文件（0600），**不触发生效** | `client/http/controller.go` |
| `GET /api/reload` 从文件重新加载、校验、原子生效；`strictConfig` 默认 false | `client/config_manager.go` |
| reload 会重新展开 `includes`；重名会导致整次 reload 失败 | `pkg/config/load.go` |
| 非代理段公共参数（除 start 外）无法热更新 | 官方文档「客户端」章节 |
| 最新版本 v0.72.0；资产名 `frp_<ver>_<os>_<arch>.tar.gz`，Windows 为 zip；校验和文件名固定 `frp_sha256_checksums.txt`；已无 386 构建 | GitHub Releases 资产清单 |

---

## 12. 实现状态（v0.5.0，2026-12-16）

方案已完整实现并通过端到端验证。代码结构：

```
src/frp_plane/
├── settings.py            # env 配置（数据目录、外部URL、离线阈值、锁定阈值等）
├── main.py                # create_app()：挂路由/静态/错误页
├── cli.py                 # init/serve/frps/client/tunnel/push/verify/status/history/
│                          # rollback/frp/user/agent/doctor/audit 子命令
├── app/
│   ├── db.py              # SQLAlchemy（SQLite WAL）：六张表 + init/migrate/备份
│   ├── models.py          # User/Frps/Client/Tunnel/Snapshot/AuditLog/Push/Report
│   ├── auth.py            # scrypt 密码、会话 cookie、CSRF、登录锁定、角色
│   ├── service.py         # 全部业务流（bootstrap/frps/client/tunnel/push/rollback/
│   │                      # publish_flow/render/ingest_report/user_*）
│   ├── frpbin.py          # frp 发行包：GitHub fetch / 离线 import / 二进制寻址
│   ├── validate.py        # frpc verify / precheck
│   ├── rendersnippet.py   # 表单扩展字段渲染（tcp/http/stcp/visitor 公共参数）
│   └── deps.py            # FastAPI 依赖（登录态/角色/CSRF）
├── web/                   # pages.py/json_api.py/agent_api.py + templates/ + static/
└── deploy/install-server.sh  # 服务端一键部署（venv+init+systemd+healthz+预取frp）
install.sh                 # 客户端一键接入（/install.sh 动态生成）
```

与设计的主要偏差（均为实现中确认的更优做法）：

| 设计 | 实现 | 原因 |
|---|---|---|
| Starlette `TemplateResponse(name, {"request": ...})` | 新签名 `TemplateResponse(request, name, ctx)` | starlette 新版必须 |
| desired 由 push 时刻渲染存库 | **每次 GET /desired 实时渲染** | 渲染确定性已保证，免双写不一致 |
| disabled 隧道渲染 `enabled=false` | **直接从应用配置剔除** | frpc 会忽略未知键 enabled，写 false 等于没禁用 |
| X-Frp-Restart 任意变更都置位 | 仅冷段（common/admin）变更置位 | 代理段 reload 即可，重启范围最小化 |
| 回滚保留隧道 | 回滚**过期(Expire)现有隧道**再按快照重建（新 rev、走完整 verify） | 语义简单可审计；旧行为保留在快照里 |
| frpc unknown 字段容错 | desired 渲染前 precheck 白名单 | frpc 对 enabled 等未知键静默忽略，靠不住 |
| 会话存内存 | 会话入库（console.db sessions 表）+ 每请求惰性过期清理 | systemd 重启不掉线 |

验证记录：38 个单测（渲染/发布/回滚/状态机/agent API/Web/角色）全绿；
端到端（本机）：console(18000) + frps(17000) + node1 一键接入 → 面板加隧道 →
30s 内自动生效（frpc status running）→ 改 remote_port 自动同步 → 篡改配置文件被
agent 自动恢复 → 回滚生效。安装脚本幂等重装通过（含第二实例 18001）。
