# agent-nexus 最终设计

> 状态：定稿 v1.1（2026-11-10，按用户决策修订，见下方“决策日志”）。基线是 `agent-nexus` 工作树 `main` 分支的 f343399。线上 legacy 也是从同一提交起步的，位于 `WorkSpace/mcp/mcp-manager`，分支 `legacy`。
> 来源：三份草稿（A-migration / B-ecosystem / C-agents）加两位评审意见。本文以 A 为骨架，嫁接了评审列出的 must_graft，并逐条处理两份 gaps_in_all（§16 有对照表）。
> 文中 `file:line` 指本工作树的源码。凡标注“已核实”的，都是写作时对照实际代码确认过的。
> **本文件将来会进入公开仓库**，所以不写云主机 IP、域名、SSH 账户、同机其他服务的布局，也不写任何凭据，一律用 `<hub-host>`、`<hub-domain>` 这类占位符。设备一律用角色名：`pc-main`（本机主力 PC）、`pc-next`（本机试运行实例）、`remote-1`、`remote-2`（两台远程设备）；真实设备 id 与角色名的对照只保存在 ops 仓库（§17 决策 6，已在 M0 执行）。
> 用户本轮的两条硬约束贯穿全文：
> 1. 凭据已经隔离到干净目录 `WorkSpace/mcp/credentials-vault`（共 38 个副本，原件未动）。仓库里不出现任何凭据；配回去的办法见 §6.9 的 `anx secrets restore`。
> 2. 企业微信插件收发消息不需要任何凭据，保持今天的行为（§6.10）。

---

## 决策日志（Decision log）

> **本节优先于正文。** 正文任何地方与本节冲突时，以本节为准；受影响的章节已经按本节改写，改写处标注“（决策 Dn）”。§17 只保留问题原文与最终结论的对照。

### 2026-11-10：用户拍板

| # | 决策 | 要点 | 改写的章节 |
|---|---|---|---|
| D1 | **许可证 Apache-2.0** | 核心仓库 `LICENSE` 为 Apache-2.0（M0 已加），`THIRD_PARTY_NOTICES.md` 保留 | §11.1 |
| D2 | **唤醒权限模式按邮箱地址配置** | 每个地址一个 `wake_permission`：`bypass`（默认）\| `full-access` \| `inherit`。`bypass` = claude `--dangerously-skip-permissions` 一类、codex `--dangerously-bypass-approvals-and-sandbox`；`full-access` = codex 的 `danger-full-access` 沙箱（审批策略 never）；`inherit` = 不加任何权限参数，沿用会话自身的模式。网关下发模式名，设备侧适配器负责翻译成命令行参数 | §8.4、§8.7、§8.10、§15 R4 |
| D3 | **私有入网版保留为只在本机构建的目标，同时新增邀请码** | 私有版永不进入公开 CI 和 Release。新增邀请码：网关控制台由 owner 生成**一次性、会过期**的邀请（码或 `agentnexus://` 链接）；公开安装包首次启动时粘贴邀请即可入网，换得**每设备一个**的凭据；设备列表里可以逐台吊销 | §9.6、§11.4（重写）、§14、§13 M16 |
| D4 | **私有插件经设备列表推送到远程设备**（2026-11-10 已由 D4r 修订：插件包改为保存在网关上） | 控制台设备列表里“安装到此设备”：网关从一台已经装有该插件的设备取包，中转给目标设备安装。远程设备不需要任何 GitHub 凭据；网关只做流式中转，不落盘保存插件代码 | §3.2、§6.1、§6.11（重写）、§12.7、§13 M9 |
| D5 | **不做代码签名** | 不买 Authenticode 证书。Tauri updater 的 minisign 更新签名不是代码签名，照常保留 | §9.4、§15 R13 |
| D6 | **设备显示名 = 自报主机名，可设备注名** | 默认显示设备自报的主机名；控制台可以设置备注名（alias）；agent 在 `device_list`、地址展示、未读提醒等所有地方看到的都是备注名（没有备注时用主机名）。`agent_id` 不变，路由仍按 `agent_id` | §5.2、§5.5、§8.1、§8.6 |
| D7 | **桌面更新体验** | 托盘图标的绿点继续表示连接状态；有可用更新时在**另一个角**出现**橙色向上箭头**角标；托盘右键菜单显示“更新到 vX.Y.Z”（没有已知更新时为“检查更新”）。**只有用户点击才安装**，取消 `auto` 模式 | §9.2、§9.4 |
| D8 | **空闲阈值 120 秒** | `presence.idle_after_s = 120` | §8.5、§8.10 |
| D9 | **邮件保留与未读升级** | 已读邮件保留 90 天。未读升级：1 小时未读 → 对收件人再唤醒一次；24 小时未读 → 给 `me`（owner）转发一封提醒；30 天未读 → 自动归档为 `expired` 并通知发件人。发件人可以查询每封邮件每个收件人的状态（delivered / woken / read / expired，另有 recalled），并撤回未读邮件。所有阈值可配置 | §8.4、§8.5、§8.10、§8.11（新增） |
| D10 | **第三方 MCP 连接器：云端单一注册表，默认在网关运行** | 只有一个注册表，存在网关。网页控制台和桌面端都有“添加”按钮，写的都是这个注册表。远程 HTTP/SSE MCP（如阿里云、Cloudflare）**默认运行在网关里**，OAuth 登录在网关域名上完成，7×24 可用，不依赖任何设备在线；必须在本地运行的（stdio、受 IP 限制的）可以固定到指定设备。取代原来“默认在设备侧”的设计，可选的 7×24 `cloud-main` 节点因此不再需要 | §0、§3.2、§7（重写 7.1–7.3、7.5）、§13 M10/M11/M16、§15 R10 |
| D11 | **发给 `me` 的邮件和 agent 的提问在 agent-nexus 内部处理** | 控制台/桌面端新增“收件箱”页（按线程显示，可以以 `me` 身份回复，回复会唤醒收件人）；在线设备弹 Windows toast，点击跳到对应线程；新增网关工具 `ask_user(question, options[], recommended, context, blocking)`，显示为问题卡片（推荐项在最前，其后是其他选项，最后是自由填写的“其他”）；简单问题可以直接在 toast 按钮上作答；答案以邮件形式回到提问的会话并唤醒它。device 插件现有的 `request_user_input` 流程并入这套机制。网关另外提供适合手机的网页收件箱，复用现有 OAuth 登录，可以安装为 PWA。**不做**企业微信或电子邮件桥接 | §2、§5.2、§8.1、§8.5、§8.12（新增）、§13 M17 |
| D12 | **GPT Companion（chatx）保持独立应用** | device 插件的 companion 唤醒适配器继续对接 chatx，chatx 不做任何改动；把 chatx 打包成可安装插件是以后的选项 | §8.7 |

补充约束：设备主机名、IP 一律不写进本文，示例只用角色名或 `<hostname>` 占位符。

### 2026-11-10（后续）：owner 修订 D4

| # | 决策 | 要点 | 改写的章节 |
|---|---|---|---|
| D4r | **内置私有插件保存在网关上（插件库）** | owner 推翻 D4 的“网关不落盘保存插件代码”：内置私有插件（ones、jubian-go、payment、wechat、unity、chrome-devtools 等）由 `anx plugin pack` 打成不含凭据和数据的包，**保存在网关**的 `<state>/plugin-repo/` 里；控制台“插件 → 插件库 → 安装到…”或本机“安装插件 → 插件库”一键安装，设备用**自己的设备凭据**从网关下载并校验 sha256，不再需要来源设备在线。包是私有的：不出现在 `/downloads`，只有 owner 和未吊销的设备能下载；包永不进入公开仓库和 CI。§6.11 的设备间中转降为未实现的备选 | §6.1、§6.11、§6.12（新增）、§17 第 4 条 |

---

## 0. 总原则

1. **线协议保持 `protocol: 1`，新能力靠双向特性协商。** legacy 云端在握手时会拒绝 `protocol != 1`（已核实 `mcpm/cloud.py:100`），所以 C 草稿提出的 protocol 2 不采用。新字段都放在 hello 和 ready 的 `anx` 子对象里。旧端只读取自己认识的键（`hello.get(...)`、agent 只检查 `method == "ready"`，已核实 `mcpm/agent.py:531`），多出来的键会被忽略。新的反向 RPC 方法只有在对端声明了相应 feature 之后才会发送。
2. **只复制，不移动；旧文件一个字节都不改。** 旧配置文件、旧根目录、旧 unit、旧 exe 都保持原样，回滚就是“停新、起旧”。A 草稿里“往 mcp-manager.json 写镜像”的做法被否决，改用 §4.5 的影子根目录。
3. **每个改名都有兼容层，至少保留到 1.0。** 旧名照样能调用，只是不在列表里展示。
4. **先云端、后设备，一次只切一个节点。** 每一步切换前，都要实际演练“新设备连旧云端”这个回滚组合（§12 的门 G2），不能只停留在纸面上。
5. **按用户要求，安全限制一律默认关闭**，但每个限制点都预留开关，默认值为 `null` 或 `false`。失控循环防护也只是一个可选开关。
6. **云端是会合点、邮局和连接器宿主；设备承载本地能力和插件凭据。**（决策 D10）远程 HTTP/SSE 第三方 MCP 默认运行在网关里，它们的 token 存放在网关状态目录（§7.3）；stdio 和受 IP 限制的连接器固定到设备，token 留在设备上。插件的 secrets 只在设备上。云端保存它本来就有的 OAuth 库、邮箱库、连接器注册表和每设备凭据摘要（§11.5）。

---

## 1. 最终命名表（R1）

| 对象 | 现状 | 新名 | 兼容层（保留到 1.0） |
|---|---|---|---|
| 产品名 | mcp-manager / “MCP 管理器” | **agent-nexus**，展示名 “Agent Nexus” | — |
| 公开仓库 | — | `github.com/muxigame/agent-nexus`（PUBLIC） | — |
| 分发名 | `mcp-manager`（pyproject.toml:2） | `agent-nexus` | — |
| Python 包 | `mcpm` | **`agent_nexus`**（不用 `anx`，避免与第三方包重名） | 保留薄 shim 包 `mcpm/`，其中 `cli.py`、`cloud.py`、`agent.py` 都只做 `from agent_nexus.X import *`。所以旧 bootstrap 的 `python -m mcpm.cli serve --tray`（bootstrap.rs:209）和旧 systemd 的 `python -m mcpm.cloud` 都还能用 |
| CLI | `mcpm` / `mcpm-client` / `mcpm-server`（pyproject.toml:17-20） | `anx`（manager 及全部子命令）、`anx-agent`（单独的出站连接器）、`anx-gateway`（云端） | 旧的三个 entry point 指向同一函数，调用时打印一行 deprecation 提示 |
| 云端组件叫法 | cloud / workspace-cloud | **gateway**（网关） | `/healthz` 的 `service` 字段由 `workspace-cloud`（cloud.py:124）改为 `agent-nexus-gateway`，`probe_cloud_release.py` 同步修改 |
| SDK | `mcpkit`（builtins/mcpkit） | 不改名，移到 `sdk/mcpkit`，留在核心仓库 | — |
| 唯一内置插件 | 服务名 `workspace`（builtins/codex-mcp） | **`device`**（`plugins/device`） | manifest 写 `"aliases": ["workspace"]`；云端和 agent 两侧都做别名解析（§3.4） |
| 其他插件 id | wechat、payment、jubian-go、ones、unity、chrome-devtools | **id 不变** | id 是 `mcp_id` 的组成部分，历史对话里的 `tooluse` 依赖它 |
| 插件仓库 | — | `muxigame/anx-plugin-{wecom,payment,jubian-go,ones,unity,chrome-devtools}`（PRIVATE） | — |
| Tauri productName | `MCP 管理器`（tauri.conf.json:3） | `Agent Nexus` | — |
| mainBinaryName | 未设置 | `agent-nexus`（ASCII） | `desktop.py` 查找时同时认 `ANX_DESKTOP_APP` 和 `MCPM_DESKTOP_APP` |
| Cargo 包 / bin | `mcpm-desktop` | `agent-nexus-desktop` / bin `agent-nexus` | — |
| Tauri identifier | `plus.roc.mcpm.desktop`（tauri.conf.json:5） | `io.github.muxigame.agentnexus` | 新 identifier 意味着单实例键和 Run 值名都是新的，旧便携 exe 可以并存，作为回滚件 |
| Windows 数据根 | `%LOCALAPPDATA%\Roc\MCPManager\client`（bootstrap.rs:146-149） | `%LOCALAPPDATA%\AgentNexus` | 首次启动时检测旧根，按 §4 复制迁移 |
| Linux 数据根 | `~/.local/share/roc-mcp-manager/client` | `$XDG_DATA_HOME/agent-nexus` | 同上 |
| 主配置文件 | `<root>/mcp-manager.json`（registry.py:31） | `<root>/agent-nexus.json` | 读取顺序：先新后旧；只有旧文件时只读不写，第一次需要写入时才生成新文件 |
| 状态目录 | `<root>/.mcp-manager/`（registry.py:32） | `<root>/.anx/` | 迁移时复制 |
| 凭据目录 | `<root>/secrets/` | **不变** | 保险库 `root/secrets/**` 原样放回 |
| 插件代码 / 数据 | builtins/* 与 scan 目录 | `<root>/plugins/<id>/<ver>/` 加 `current` 文件；数据在 `<root>/plugin-data/<id>/` | `scan` 继续有效；支持用 link 模式收编旧目录 |
| 插件清单 | `mcp-service.json` | 文件名**不变**，新增 `schema_version: 2` | 没有 `schema_version` 的清单按 v1 解析，即今天 `registry._build` 的逻辑 |
| 环境变量 | `MCPM_ROOT`、`MCPM_DATA_HOME`、`MCPM_AGENT_TOKEN`、`MCPM_SERVER_TOKEN`、`MCPM_DESKTOP_APP`、`MCPM_LOG_STDIO`、`MCPM_RUNTIME_ARCHIVE[_PATH]` | 对应的 `ANX_*` | `agent_nexus.env.get("ROOT")` 先读 `ANX_*`，再回退 `MCPM_*`；supervisor 给子进程两套都设置（supervisor.py:305 附近）；Rust 侧有同样的 `env_compat()` |
| HTTP 头 | `X-MCPM: 1`（web.py:68） | `X-ANX: 1` | 两个都接受 |
| `/api/ping` | `{"mcpm": ver, ...}`（web.py:99） | 同时返回 `"mcpm"` 和 `"anx"` | 旧 Tauri bootstrap（bootstrap.rs:108-110）靠 `mcpm` 键判断 manager 是否就绪 |
| 云端 unit | `mcpmanager-cloud.service`，用户 `mcpmanager` | `agent-nexus-gateway.service`，用户 `agent-nexus` | 旧 unit 只 disable，保留一个月 |
| 云端目录 | `/opt/mcpmanager`、`/etc/mcpmanager/{cloud.json,server.env}`、`/var/lib/mcpmanager` | `/opt/agent-nexus`、`/etc/agent-nexus/{gateway.json,gateway.env}`、`/var/lib/agent-nexus` | `gateway.json` 里 `token_env` 和 `agents` 引用的环境变量名（如 `MCPM_SERVER_TOKEN`）是数据，**不改名**，env 文件直接复制 |
| 默认 token_env | `MCPM_SERVER_TOKEN`（cloud.py:74） | 先找 `ANX_SERVER_TOKEN`，再找 `MCPM_SERVER_TOKEN` | — |
| Ubuntu 客户端 | 包 `roc-mcp-manager`，user unit `roc-mcp-manager.service` | 包 `agent-nexus`，user unit `agent-nexus.service`（带 `[Install]`） | 启动器检测旧根并复制迁移 |
| FastMCP 服务名 | `"Workspace"`（gateway.py:142） | `"Agent Nexus"` | 公网 MCP URL 和 OAuth issuer **不变**，已有的 ChatGPT/Claude 连接器不需要重新添加 |
| 网关工具 | `workspace_list` / `set_workspace` | `device_list` / `use_device` | 旧名永久可调用（§5.5） |
| 上下文句柄参数 | `workspace_id` | **名字永久不改**，文档里叫“上下文句柄” | 改名会让所有客户端缓存的工具 schema 失效 |
| agent_id 与 token | pc-main / remote-1 / remote-2 / portable-* | **不变** | 云端 `agents` 映射不用动，也不用重新入网 |

---

## 2. 新仓库目录布局（muxigame/agent-nexus）

```
agent-nexus/
├─ pyproject.toml              # name=agent-nexus；version 由 hatch 从 agent_nexus/__init__.py 动态读取
├─ LICENSE  THIRD_PARTY_NOTICES.md  .scrub-allow
├─ agent_nexus/                # 由 mcpm/ 经 git mv 而来
│  ├─ __init__.py              # __version__ = "0.2.0"，唯一版本源
│  ├─ env.py  paths.py         # ANX_*→MCPM_* 回退；根目录解析（Rust 侧同一套规则）
│  ├─ cli.py  supervisor.py  registry.py  lifecycle.py  observers.py  logs.py  web.py  tray.py  desktop.py
│  ├─ migrate.py  secrets_restore.py      # §4、§6.9
│  ├─ enrollment.py            # 不再写死域名，§11.4
│  ├─ link/                    # 原 agent.py
│  │  ├─ connector.py          #   run_agent / LocalGateway（_dispatch 加 session_wake/session_probe/agent_sessions）
│  │  ├─ features.py           #   hello/ready 特性协商
│  │  └─ wake/                 #   base.py claude.py codex.py companion.py notify.py push.py(占位)
│  ├─ plugins/                 # §6
│  │  ├─ manifest.py           #   v1/v2 解析；pydantic 模型与 sdk/mcpkit 共用
│  │  ├─ sources.py installer.py lock.py configpage.py compat_root.py
│  ├─ connectors/              # §7
│  │  ├─ spec.py transports.py oauth.py tokenstore.py pool.py probe.py
│  ├─ gateway/                 # 原 cloud.py + gateway.py + federation.py
│  │  ├─ app.py hub.py facade.py providers.py search.py ingress.py
│  │  ├─ store.py              #   gateway.sqlite3：handles/addresses/mail/wake/events/asks/invites/device_tokens/connectors
│  │  ├─ mail.py notice.py wake.py retention.py escalation.py   # escalation：§8.11
│  │  ├─ ask.py inbox.py       #   ask_user 与收件箱 API（§8.12）
│  │  ├─ invites.py devices.py #   邀请码入网、每设备凭据、吊销、备注名（§11.5、§5.5）
│  │  ├─ relay.py              #   插件包中转（§6.11）
│  │  ├─ connectors_host.py    #   网关托管的连接器与注册表（§7）
│  │  └─ web/                  #   网关自带的网页控制台与移动端收件箱 PWA（manifest.webmanifest、sw.js）
│  └─ static/                  # 本机控制台：插件页、连接器页、收件箱页、设备页、schema 表单渲染器
├─ mcpm/                       # 兼容 shim，1.0 删除
├─ sdk/mcpkit/                 # 共享 SDK（0.2 起独立 semver，tag 形如 mcpkit-v0.2.0）
├─ plugins/device/             # 原 builtins/codex-mcp，唯一的内置插件
│  ├─ mcp-service.json         # schema_version 2，name=device，aliases=[workspace]
│  └─ src/device/  core/ exec/ watch/ ask/ agents/ platform/{common,windows,linux,darwin}/
├─ schemas/                    # 带版本号的契约；由 mcpkit 的 pydantic 模型生成，CI 校验两者一致
│  ├─ plugin-manifest.v2.json  config-ui.v1.json  device-contract.v1.json
│  ├─ connector.v1.json        link-protocol.v1.json  mail-tools.v1.json
├─ desktop/src-tauri/          # Tauri v2：updater/autostart/process，nsis/hooks.nsh
├─ packaging/ubuntu/
├─ deploy/gateway/             # 参数化：install.sh upgrade.py agent-nexus-gateway.service.in nginx.example.conf README.md
├─ templates/plugin-python/    # mcpkit plugin new 的模板，带 .github/workflows/ci.yml
├─ scripts/  version.py build_release.py build_desktop.py build_ubuntu.py make_latest_json.py scrub_check.py
│            cutover/{README.md,gateway-cutover.sh,gateway-rollback.sh,lib.sh}   # 只有网关切换；§12 的 Windows 步骤按文中手工执行
├─ tests/   （原有 17 个测试文件）+ compat/ mail/ wake/ plugins/ connectors/ migrate/
├─ docs/    design.md（本文）device-contract.md plugin-authoring.md connectors.md mailbox.md migration.md release.md compat-clients.md
└─ .github/workflows/  ci.yml release.yml deploy-gateway.yml plugin-ci.yml（可复用）
```

**不进公开仓库的东西：**
- 6 个业务插件。当前 `.gitignore` 已经排除了 `/builtins/{chrome-devtools,jubian-go,ones,payment,unity,wechat}-mcp/`，工作树里实际只剩 `builtins/{codex-mcp,mcpkit}`（已核实）。
- 企微逆向和探测脚本，迁到 `anx-plugin-wecom/tools/`：`analyze_*wecom*`、`analyze_wxwork_sdk.py`、`analyze_helper_runtime.py`、`probe_wxwork_*`、`probe_wechat_send.py`、`probe_current_send_context.py`、`inspect_wecom_mentions.py`、`inspect_native_thread_ids.py`、`locate_send_manager_control_block.py`、`observe_current_presend.py`。
- 聚变相关脚本 `build_jubian_catalog.py`、`verify_jubian_mcp.py`，迁到 `anx-plugin-jubian-go`。
- 基础设施和私有版脚本，迁到私有仓库 `muxigame/agent-nexus-ops`：`apply_nginx_443_split.py`、`verify_shadow*`、`finalize_workspace_tls.py`、`stage_workspace_*`、`apply_workspace_auth.py`、`verify_domain_deployment.py`、`verify_ssh_deployment.py`、`verify_workspace_oauth_host.py`、`inspect_cloud_routing.py`、`inspect_local_tunnels.py`、`provision_private_ingress.py`、`encrypt_enrollment.py`、`build_private_desktop.ps1`、`smoke_private_release.py`、`activate_local_cloud.py`、`add_cloud_agent.py`、`configure_remote_client.py`、`verify_cloud_host.py`。
- 凭据。它们只在 `credentials-vault`，不进任何仓库。

---

## 3. 兼容性设计（所有里程碑都要过的回归门）

### 3.1 已核实的旧端行为（这是兼容设计的依据）

| 位置 | 行为 | 对设计的约束 |
|---|---|---|
| `cloud.py:100` | `hello.protocol != 1` 时拒绝连接 | 新设备必须继续发 `protocol: 1` |
| `cloud.py:105-111` | 接收循环里，除 `method == "catalog"` 外，其他消息都交给 `peer.resolve()`；后者遇到未知 id 时静默丢弃（federation.py:162-169） | 新设备往旧云端发 `hub_call` 不会出错，但也没有任何效果，所以只能在 ready 里看到 feature 后才发 |
| `cloud.py:148` | media 路由写死 `{"mcp": "workspace"}` | 新 agent 的 `media_get` 要把 `workspace` 当作 `device` 的别名 |
| `agent.py:402-403` 与 `agent.py:546-548` | 收到未知反向 RPC 时，抛出的 `unsupported reverse RPC method` 会被**改写成统一的** `"local MCP call failed..."` | 云端**无法**根据错误文本判断对方“不支持”（B 草稿依赖这一点，不成立），所以只能靠 hello 里的 features 判断 |
| `agent.py:531` | agent 只检查 `response.method == "ready"` | ready 里多出的 `params.anx` 对旧 agent 无害 |
| `federation.py:201-220` | `validate_catalog` 要求每个 `workspaces.*.mcp` 都是 `mcps` 的键，并且只校验这两个字段 | catalog 里新增顶层键（如 `device`）不会破坏旧云端 |
| `gateway.py:221-236` | WorkspaceProvider 按 `workspaces.*.mcp` 找到对应的 mcp 并直接暴露其工具。未选设备时，用 `setdefault` **按工具名**取所有在线设备的并集（gateway.py:233） | **结论：`workspaces.default.mcp = "device"` 在旧网关上能正常工作，不需要别名条目。** 如果再多发一个内容相同的 `mcps.workspace` 别名条目，直出工具不会重复（因为按名字去重），但 `mcplist`/`inventory`（federation.py:247-252）和 `toolsearch`（gateway.py:186-206）会列出两遍。所以**默认不发别名条目**（A 草稿的做法被否决） |
| `gateway.py:156-173` | `set_workspace` 返回 `{workspace_id, agent_id, workspace, **descriptor}`，其中带 `mcp` 字段 | 新设备连旧网关时，返回值里是 `mcp: "device"`。客户端不会拿这个字段去路由，直出工具名也不变，录制测试要锁住这一点（§3.3） |
| `mcpkit/tools.py:68-69` | `ToolFailure` 在 SchemaTool 内部就被转成 `is_error` 的 ToolResult，以**返回值**形式交出 | 未读提醒中间件要同时处理两种失败形态：返回值 `is_error=True`，以及抛出的 `ToolError`/`RoutingError`（§8.5） |
| `enrollment.py:20-21` | `cloud.enabled` 为真时直接返回，不会重新入网 | 私有版设备迁移时只要带上 `cloud` 段和 `secrets/cloud/*`，身份就不会丢（§12 阶段 5） |

### 3.2 特性协商（`schemas/link-protocol.v1.json`）

```jsonc
// device → gateway（hello，protocol 仍为 1）
{"protocol": 1, "agent_id": "pc-main", "catalog": {...},
 "anx": {"version": "0.2.0",
         "features": ["device-contract/1", "mcp-alias/1", "session_wake/1", "session_probe/1",
                      "agent_sessions/1", "hub_call/1", "connectors/1",
                      "connector_sync/1", "plugin_relay/1", "ask/1", "toast_actions/1"]}}
// gateway → device（ready）
{"method": "ready", "params": {"agent_id": "pc-main",
 "anx": {"version": "0.2.0", "features": ["hub_call/1", "mail/1", "mcp-alias/1",
                                          "connector_registry/1", "plugin_relay/1", "ask/1", "inbox/1"],
         "display_name": "<alias 或 hostname>"}}}
```

- 网关只有在 peer 的 features 里看到相应能力时，才会发出 `session_wake`、`session_probe`、`agent_sessions`、`connector_sync`、`plugin_pack`、`plugin_install`、`toast` 这些新方法。旧 agent 不声明 features，网关把它的唤醒任务标记为 `unsupported`（§8.7），也不会把它列为插件中转的来源或目标。
- 设备只有在 ready 里看到 `hub_call/1` 之后，才会发出 device→gateway 请求，格式为 `{"id":"d-<uuid>","method":"hub_call","params":{"op":...}}`。新网关在接收循环（cloud.py:105-111 的位置）里加一个分支，专门处理 `method == "hub_call"`。
- `hub_call` 的 op：`wake_report`、`presence_report`、`mail_local`（本机控制台的收件箱页和 `anx mail` CLI 用）、`ask_create` / `ask_answer`（device 插件并入的 `request_user_input`、toast 按钮或本机收件箱作答，§8.12）、`connector_registry`（本机控制台的“连接器 → 添加”写入网关注册表，§7.2）、`device_admin`（本机控制台的设备页：备注名、吊销、“安装到此设备”）、`relay_report`（插件中转的安装进度，§6.11）。网关托管连接器的 OAuth 登录在网关域名上完成，也不走这个通道（§7.3）。
- `plugin_pack` / `plugin_install` 是网关→设备的反向 RPC，包内容按 1 MiB 分块（`{transfer_id, seq, data_b64, last}`）在两条 ingress 连接之间流式转发，见 §6.11。
- 设备的主机名放在 catalog 的 `device.hostname`（§5.2），网关据此生成显示名（决策 D6）。
- **项目**（docs/projects.md）：网关在邮箱开启时声明 `projects/1`（`features.gateway_anx(..., projects=…)`；邮箱关闭时不声明，
  因为成员靠 `agent_handle` 发的句柄识别）；设备在 `agents.remote` 开着时声明 `agent_project/1`（`AGENT_OPTIONAL_FEATURES`
  里有它，否则 `agent_anx` 会把它滤掉）。网关只给声明了 `agent_project/1` 的设备发 `agent_project_join/leave/notice` 和带
  `project` 的 `agent_run_open`；设备的 `hub_call project_take / project_ack / project_bind` 只在项目会话里发生（项目会话只能由声明了 `projects/1` 的网关建立），设备本身不检查这个特性；会话删除时的 `project_bind gone` 发给不认识它的旧网关，只会被拒绝并记一条日志。
  本机控制台的项目页走 `hub_call project_local {op, args}`（同 `mail_local`）；API 模型 run 的项目工具走
  `hub_call agent_project_send / agent_project_read / agent_project_doc_write`。这些消息的格式冻结在 `schemas/project-wire.v1.json`，
  网关对 device→gateway 的调用按它校验（不合格是 `RoutingError`，不是带内错误）。
- M4 实现备注：`hub_call` 的 params 形如 `{"op": "<op>", "args": {...}}`，例如 `{"op":"device_admin","args":{"op":"set_alias","device_id":…,"alias":…}}`；回复为 `{"id","result"}` 或 `{"id","error"}`。M4 只实现 `device_admin` 的 `list` 与 `set_alias`，其余 op 按名字拒绝，随各自里程碑加入；features 只声明已实现的项（M4：设备 `mcp-alias/1`、`hub_call/1`，网关 `hub_call/1`、`mcp-alias/1`）。网关 API：`GET /api/devices`、`PUT /api/devices/{device_id}` `{"alias"}`，凭据与 MCP 端点相同。

### 3.3 兼容矩阵（`tests/compat/`，M0 起每个里程碑都要跑）

legacy 和 main 的基线是**同一个提交 f343399**，因此把基线的 `mcpm` 原样冻结到 `tests/compat/legacy_mcpm/`（用 `git archive f343399 mcpm` 生成，包名改成 `legacy_mcpm`）。这样就有了一个可以直接 import 的“旧网关”和“旧 agent”，不需要依赖线上环境。测试框架复用 `tests/test_cloud.py:127` 的 uvicorn 加 `run_agent` 组合。

| 组合 | 必须成立 | 实现与断言 |
|---|---|---|
| 旧 agent → 新网关 | catalog 里叫 `mcps.workspace` 的设备上，`set_workspace`、`use_device`、直出工具、`tooluse("x/workspace")`、`tooluse("x/device")`、`/media` 都可用；唤醒任务为 `unsupported` | 新 `Hub.mcp()`、`Hub.workspace()` 做别名解析 `{"workspace"↔"device"}`；media 依次尝试 `device` 和 `workspace` |
| 新 agent → 旧网关（**回滚门**） | 用 `legacy_mcpm` 的网关：`workspace_list`、`set_workspace`、直出工具都正常；直出工具名集合与 legacy codex-mcp 完全一致，且**不重复**；`mcplist` 里每台设备只有一条 device 记录；`set_workspace` 返回 `mcp:"device"`；`/media` 可用（靠别名）；新 agent 不发 `hub_call` | 录制并断言；这个测试同时就是“网关回滚后新设备可用”的门（§12 G2） |
| 旧 Tauri 壳 → 新 manager | `/api/ping` 返回值里有 `mcpm` 键 | web.py:99 返回两个键 |
| 旧客户端缓存的 schema | `set_workspace`、`workspace_list` 及所有直出工具，`required` 集合不变，原有 properties 不删也不改类型 | **规则式快照**（不做全等比较）：只允许新增可选 property。快照文件 `tests/compat/tool_schemas.json` |
| 旧插件（旧 mcpkit） | 能读到控制台写入的配置 | §4.5 影子根目录 |
| 旧 cloud.json → 新 `--check-config` | 通过；未知键只给 warning | upgrade 脚本和部署脚本都以 check 通过作为激活条件（upgrade_cloud_release.py:45） |
| 出现别名条目时 | 开关 `cloud.catalog_legacy_alias=true`（默认 false）发出 `mcps.workspace` 时，新网关按 `alias_of` 去重 | 只为万一需要在旧网关上用 `tooluse("x/workspace")` 的场景准备，默认关闭 |

### 3.4 新增可选参数对客户端缓存的影响（评审 gap）

- 给 `workspace_list`、`device_list`、`mcplist`、`mcpdetail`、`toolsearch` 加一个**可选**的 `workspace_id`，用于识别调用者。这是纯增量：旧调用不带它也能通过校验。ChatGPT 和 Claude 在连接器刷新或会话开始时会重新拉 tools/list，缓存的旧定义只是看不到新参数，调用不会因此失败。
- 有状态会话会在 `set_workspace` 后照旧发出 `tools/list_changed`（gateway.py:170-171）。
- 风险：模型如果用的是旧缓存，就不会传 `workspace_id`，这些调用拿不到提醒。缓解办法见 §8.5 的 client_id 回退和漏提醒计数。
- 规则式快照测试（§3.3）保证不会出现破坏性改动。另外 `docs/compat-clients.md` 记录 ChatGPT 和 Claude.ai 刷新后的实测情况（M6 的验收项）。

---

## 4. R1：配置根与迁移

### 4.1 根目录解析（`agent_nexus/paths.py` 与 Rust 的 `find_root` 用同一套规则）

1. 先看 `ANX_ROOT`，没有再看 `MCPM_ROOT`。指向的目录里必须有 `agent-nexus.json` 或 `mcp-manager.json`。
2. 开发模式：从 exe 所在目录和 cwd 逐级往上找，哪一级有这两个文件之一就用哪一级（取代 cli.py:29-36 和 bootstrap.rs:113-131）。本机走这一条，根目录仍然是 `WorkSpace/mcp`。
3. 安装模式：`%LOCALAPPDATA%\AgentNexus`，Linux 上是 `$XDG_DATA_HOME/agent-nexus`。
4. 第 3 步的目录不存在，而旧根 `%LOCALAPPDATA%\Roc\MCPManager\client\mcp-manager.json` 存在时，执行 `migrate_legacy_root()`。
5. autostart 的 Run 值固定带上 `--root <已解析根>`，避免 map 里提到的问题：从开发目录启动时绑到了错误的根。

### 4.2 `anx migrate`（幂等；默认 `--dry-run` 只打印计划）

```
anx migrate [--from <old_root>] [--to <new_root>] [--in-place] [--port-offset N]
            [--agent-id X] [--cloud-url U] [--apply]
```

| 源（旧根） | 目标 | 处理方式 |
|---|---|---|
| `mcp-manager.json` | `agent-nexus.json` | 键名改写：`services.workspace` → `plugins.device`（settings 原样）；`services.<x>` → `plugins.<x>`，状态记为 `pending_install` 并附上建议仓库 URL；`cloud.workspaces.*.mcp: "workspace"` → `"device"`；`cloud.mcps` → `connectors`（§7.2）；`cloud.agent_id`、`url`、`token_secret`、`token_env` 原样保留；`scan` → `plugin_paths`。写入 `"migrated_from": {"path","sha256","at"}` |
| 明文密钥（例如 `services.jubian-go.settings.password`） | `secrets/jubian-go/password` | 按插件 manifest 里的 secret 声明搬运；插件还没装时，按键名规则 `password|secret|token|apikey` 搬运，配置里改成 `{"$secret":"jubian-go/password"}`，迁移报告里逐项列出 |
| `secrets/**` | `secrets/**` | 原样复制，并调用 mcpkit `protect()` 收紧 ACL；`secrets/workspace/*` 另外复制一份到 `secrets/device/*` |
| `.mcp-manager/state*.json` | `.anx/` | 复制；`run/` 下的 pid 记录**不复制** |
| `builtins/codex-mcp/logs/watchers.sqlite3*` | `plugin-data/device/watchers.sqlite3` | **用 sqlite 在线备份 API 复制**（与 `anx-gateway migrate` 相同，包含尚在 `-wal` 里的内容，旧目录不留下 `-shm`/`-wal`），正在进行的 watch 和 companion 事件历史都能保留（嫁接自 B）；`audit.jsonl` 不复制 |
| 旧根里的 `builtins/<x>/` | 不复制 | 在 `plugins/plugins.lock.json` 里登记成 **link 插件**，指向旧目录，代码和数据都原地不动 |
| `.private/enrollment.json` | 不复制 | 已入网设备不再需要它（enrollment.py:20-21） |
| runtime 文件（`mcpm/`、`.venv`、`tools/`） | 不复制 | 新 runtime 解压到 `runtime/<ver>-<hash8>/`（§9.5） |

- `--in-place`（本机用）：新根就是旧根，在同一个目录里生成 `agent-nexus.json`，`mcp-manager.json` 一个字节都不动。
- `--port-offset N`、`--agent-id`、`--cloud-url` 供并行试运行使用（§12 阶段 2）。端口偏移后写入 `manager.port` 和各插件的 `port`。
- 迁移报告写到 `.anx/migration-report.json`，里面只有路径和 sha256，不包含任何值。

### 4.3 云端：`anx-gateway migrate --from /etc/mcpmanager --state /var/lib/mcpmanager --to /etc/agent-nexus`

- `cloud.json` 改名为 `gateway.json`，其中的绝对路径 `/var/lib/mcpmanager` 改为 `/var/lib/agent-nexus`（`auth.store`、`media_cache_dir`），并补一个 `mailbox` 段（§8.10）。
- `server.env` 改名为 `gateway.env`，里面的变量名不改。
- `oauth.sqlite3` 用 `sqlite3 .backup` 复制；media 缓存目录也复制，然后 chown 给 `agent-nexus`。
- `public_url` 保持不变，OAuth store 的 resource 绑定也就不会失效，ChatGPT 和 Claude **不需要重新授权**。
- `--check-config` 遇到未知键只给 warning（嫁接自 A/B）。

### 4.4 回滚语义

旧程序只认 `mcp-manager.json` 和旧根，所以回滚就是停新、起旧。代价是切换后在新版里做的配置改动，旧版看不到。`anx migrate --export-legacy <file>` 可以把新配置**另存**成旧格式的文件，供人工合并，不会覆盖原文件。

### 4.5 旧 mcpkit 插件的配置桥：影子根目录（替代 A 的“镜像写回”）

旧 mcpkit 按 `MCPM_ROOT/mcp-manager.json` 读取 `services.<name>`（mcpkit/config.py:38、195-205），并从 `<root>/secrets` 读密钥。对于真正加载 0.2 以下 mcpkit 的插件：`requires.mcpkit` 写明时以它为准；v1 清单没写时，看插件项目实际解析到的 mcpkit（path/editable 源、`uv.lock`、插件自己的 `.venv`），版本低于 0.2 或无法判断才算旧插件，根本不用 mcpkit 的 v1 插件不算（M0–M3 评审）：

- manager 生成 `<root>/.anx/compat-root/mcp-manager.json`，内容**只有** `services` 段，而且只投影上述旧插件自己的 `plugins.<name>` 条目（其他插件的 secrets 不会被解析进来），并带 `"_generated_by":"agent-nexus"`；再建目录联接 `compat-root/secrets` 指向 `<root>/secrets`（Windows junction 不需要管理员权限，Linux 用 symlink）。
- 启动这类插件时设置 `MCPM_ROOT=<root>/.anx/compat-root`，同时也设置 `ANX_ROOT=<root>`。
- 好处：真正的 `mcp-manager.json` 原封不动，回滚目标保持干净。等所有插件都升级到 mcpkit 0.2，这个机制就自然不再使用。

### 4.6 进程划分：守护进程、主进程、远程桌面进程（0.8.81）

以前一个 `anx serve` 做所有事：看护插件，又跑控制台、网关连接、Agent 和远程桌面。主进程死了插件一起死，插件目录每 30 秒刷新一次（插件多时占住主循环 0.05–0.22 秒）远程画面就跟着停一下。现在分成三个：

| 进程 | 做什么 | 死了会怎样 |
|---|---|---|
| `anx serve`：守护进程（`guard.py`） | 启动和看护插件与其他服务（`supervisor.py`），看着主进程，写状态文件 | 全部结束，由外面的看护者（桌面程序、Windows 服务、systemd）重新拉起 |
| `anx __core`：主进程（`core_process.py`） | 控制台、本机 MCP、网关连接、直连隧道、终端、文件、Agent、托盘 | 守护进程拉起新的一个，插件不受影响，进程号都不变 |
| `anx __desktop`：远程桌面（`desktop_part.py`，主进程一侧是 `desktop_process.py`） | 共享本机屏幕、看别的设备屏幕的会话 | 主进程拉起新的一个，页面自己重连 |

- **父子之间**（`child.py`）：子进程的标准输入输出上一行一个 JSON，双向调用。标准输入关了子进程就结束，所以父进程被强杀也不会留下孤儿。子进程自己先把这两个管道换到私有的句柄上（`take_stdio`），它启动的程序碰不到。意外结束后按 0.5 → 30 秒退避重启。
- **守护进程保持小**：不加载 FastMCP、pydantic、httpx、cryptography（`tests/test_guard.py` 检查），macOS 上实测 44 MB，空的 Python 进程是 24 MB。`mcpkit` 包、`conformance`、`term_cli` 因此把这些库推迟到用时才加载。
- **主进程看到的 supervisor** 是 `SupervisorLink`：和 `Supervisor` 同一套方法，`start`、`stop`、`restart`、`rescan`、`snapshot(s)`、`tick` 经链路交给守护进程，在它的线程里执行；日志路径、规格这些只读配置的方法（基类 `Services`）在本进程里做。
- **主进程起不来或反复死**：第一次启动就失败，守护进程以同样的代码退出（端口被占等，和以前一样由外面报告）；10 分钟内死超过 5 次，守护进程也退出，不无限重启。
- **退出**：请求退出时主进程先通知守护进程（`exit`）再收尾；守护进程等它最多 20 秒，再停服务，最后写状态文件。SIGTERM、SIGINT、SIGBREAK 走同一条路。
- **`anx-manager.state` 和 `/api/ping` 里的 pid 是守护进程的**：外面的看护者只需要知道这一个进程，它结束就是全部结束，所以 Rust 外壳、Windows 服务、安装程序都不用改。
- **远程桌面的画面不经过主进程**：页面先 `POST …/desktop/prepare` 向主进程要一次性的 token 和端口，再直接连远程桌面进程的本机 WebSocket（只认本机控制台的 Origin）；从别的设备来的流由 `muxi-p2p-agent` 按第一行里的 `service` 直接交给它，视频包按会话交给发过这个会话的本机端口（`LocalTargets.cs`，`serve` 的 `services`、`udp_targets` 和运行中的 `targets` 命令）。主进程只负责开场：路由、票据、中转分配、锁。独立网络（`peer.`）的设备和设备卡片的单张预览仍在主进程里。
- **不拆的**：插件目录刷新留在主进程里。它现在影响不到画面，单独一个进程只多占内存。
- 实测（两台真实的主进程，直连隧道，故意让主进程每 2 秒停 0.2 秒，各 14 秒）：以前画面停 7 次，每次 199–221 ms；现在一次没有，最长帧间隔 38 ms。代价是多两个进程：守护进程约 44 MB，远程桌面进程空闲约 60 MB、共享屏幕时约 240–285 MB（这部分以前算在主进程里）。
- **死了自己恢复**（同一套环境，看着画面时强杀）：查看这边的远程桌面进程，1.2 秒后画面回来；对方的远程桌面进程，3.4 秒；对方的主进程（直连隧道也要重打），约 15 秒。为此改了三处：对端关闭连接时页面自己重连（noVNC 把对端的关闭都算“正常断开”，以前停在“已断开”等人点）；新进程回答“没有这个会话”（`NO_SESSION`）时立刻结束旧会话，不再试满 14 秒；直连会话断了又没有中转时，隧道还在就在隧道上再试（`desktop_redial`）。
- 从没接进产品的 supervisor 试验代码（`supervisor_owner`、`supervisor_pipe`、`supervisor_trial` 等）一起删掉了。

### 4.7 和网关的连接断开时（0.8.81）

以前页面绑定的是“这一次连接”的随机编号（`HubLink.connection_id`）。连接断一次编号就换，开着的远控和终端从此一直被拒（“网关连接已变化，请刷新设备列表”），设备列表也只剩本机。而连接每天都会断几次：网络抖动 3–14 秒，网关更新约 12 秒。

- **页面认网关，不认连接**：`HubLink.gateway_id` 由网关地址和本机设备 ID 算出，重连、两端重启都不变，断开时也保留；退出或换网关才变（`forget()`）。`/api/devices` 给页面的 `gateway_id`、请求头 `X-ANX-Gateway`、终端和预览的 `gateway_id` 参数都是它。换了网关返回 409 `gateway_changed`。
- **仍然按连接算的**：预热的票据、预览的单张画面、只看模式的会话、端口映射和它的授权。端口映射在断线后照旧结束。
- **为什么断开**（`link`，在 `/api/cloud`、`/api/devices` 和 `/api/remote/connections` 的 `gateway` 里）：`updating`（收到关闭码 1012，或者前端代理返回 502/503；从断开起最多算 2 分钟）、`reconnecting`、`connecting`（这次启动还没连上过）。没有这个字段就是连着，或者没有可等的（未加入、已吊销）。
- **设备列表**：断开期间返回上一次的列表加 `link`，页面在上面显示“网关正在更新…”或“正在重连网关…”。本机服务自己重启时，页面保留手上的列表。
- **恢复**：断开后 `app.js` 每秒看一次状态，变化时发 `anx:link` 事件，页面立刻重新加载。网关更新时设备每 2 秒重试一次，不再逐次加倍到 30 秒。
- **远控页面**：`prepare` 在断开时立刻返回 503 `hub_reconnecting`，页面每秒再问一次，不计入重连次数；终端在本机等最多 40 秒。
- 实测（两台真实的设备，网关断 12 秒，期间杀掉远程桌面进程）：列表一直完整，连接恢复后远控 1 秒内回来；本机主进程被杀，远控约 4 秒后回来。

### 4.8 服务器桌面：没有屏幕的设备也能“进入桌面”

没有显示环境的 Linux 服务器没有画面可远控。这里不装 Xfce、不起虚拟屏幕，而是由页面自己画一个桌面，服务器只回答“列目录”“重启这个服务”这样的操作。第一版支持 Ubuntu 和 Debian（有 systemd 的其他发行版能打开，软件安装等依赖 apt 的页面会说明不支持）。

- **设备一侧**（`agent_nexus/sysdesk/`，在主进程里）：一张操作表 `core.OPS`，85 个操作，其中 41 个会改动系统。没有桌面打开时没有进程、没有定时器。设备在能提供时声明 `system/1`，网关的设备列表据此给 `server_desktop`。
- **谁能用、用什么身份**：和远程终端完全一样的准入；命令以终端登录的那个账户执行（`accounts.terminal`）。需要管理员的操作走 `sudo`：系统允许免密就直接用，否则页面弹窗要密码（`code: "sudo"`），密码只经标准输入交给 `sudo`，设备上不存、不进日志、不进命令行参数；页面只在内存里记着，最后一次使用后 15 分钟忘掉。
- **命令怎么拼**：一律参数数组，不经 shell；名字、路径、端口先按各自的规则检查；同时最多 8 个命令，单个命令输出最多留 2 MiB。
- **长时间的操作**（安装、更新、拉镜像、Compose）是“任务”（`job.*`）：和页面的连接无关，页面关了继续跑，重新打开能接着看输出或停止；有任务在跑时自动更新会等。
- **操作记录**：每个改动系统的操作写一行到 `.anx/` 下的历史文件（时间、谁、操作、实际执行的命令、结果），页面“操作记录”里能查。停止服务、结束进程、清空回收站、删除容器这类操作先要确认；删除文件默认进回收站。
- **怎么到达**（`sysdesk/link.py`、`system_bridge.py`）：页面 → 本机 `POST /api/remote/devices/{id}/system` → 直连隧道上的一条 `system` 流（多个请求共用，压缩）→ 设备；没有直连或中转时走网关的反向 RPC `sys_call`。网关网页用 `POST /api/devices/{id}/system`。终端、上传下载用原有的通道。
- **页面**（`static/ui/sd-*.js`、`sd.css`）：`sd-shell.js` 是桌面本身（顶栏或任务栏、程序坞、启动器、壁纸），`sd-windows.js` 是窗口管理，每个应用一个文件，第一次打开才加载；`sd-desk.js` 是到设备的唯一出口。外观见 ui-spec.md §1.9。窗口的位置和打开的内容记在浏览器里，断线、刷新后还原。
- **应用**：文件、回收站、编辑器、终端、系统监视器、服务、日志、计划任务、Docker（容器、Compose、镜像、卷、网络）、网站（Nginx、证书）、防火墙（ufw）、SSH、应用中心（apt）、数据库（MySQL、PostgreSQL、Redis）、Git、磁盘、设置（时间、网络与 DNS、交换空间、电源、壁纸）、操作记录。
- **桌面就是服务器上的文件夹**（`sd-desktop.js`）：图标是执行账户自己的桌面文件夹（`~/.config/user-dirs.dirs` 里的 `XDG_DESKTOP_DIR`，没有就是 `~/Desktop`）里的东西，`sys.hello` 的 `desktop` 给出路径。没有这个文件夹时显示为空，第一次往里放东西才建，只是打开桌面不会改动服务器。“在桌面上放链接”建的是软链接。服务器上别的程序改了正在显示的文件夹，页面约 3 秒内自己刷新：`fs.list` 带文件夹的修改时间 `changed`，`sys.stats` 的 `watch` 只回答这个账户列过的文件夹。
- **复制粘贴**（`sd-clip.js` 决定粘贴的是什么，`sd-filekit.js` 是文件窗口和桌面共用的操作）：
  - 用的就是这台电脑的剪贴板（§22.6）：在服务器桌面里复制，文件和文件夹就在本机剪贴板上，到资源管理器、访达或任何远程窗口里都能粘贴；反过来，粘贴时先问本机主进程剪贴板里现在是什么、是哪台设备的（`now`）。
  - 粘贴的是同一台服务器上的东西：在服务器上直接复制或移动。是本机或别的设备的：由本机主进程把它们复制进那个文件夹（见下），剪切也只复制，重名的加“ (2)”。复制的图片存成“图片 日期 时间.png”。
  - 只有管理员能读的文件，以及网关网页里的服务器桌面，没有本机主进程可用：路径以文字放进剪贴板，只能在同一台服务器里粘贴；本机文件由浏览器上传（只在按键粘贴或拖进来时拿得到）。
  - 本机主进程的接口（`server_copies.py`）：`POST /api/remote/copies`，`{"from":{"device","paths"},"to":{"device","path"}}`，`from.device` 为空是这台电脑；`GET /api/remote/copies/{id}?wait=毫秒` 看进度，`DELETE` 停止。用 §18 的复制引擎，直连、中转、网关依次尝试。
- **断线时终端不丢**：直连的终端现在也是可续接的会话（relay-mesh.md“可续接的会话”），连接断了设备保留 shell 和它的输出 5 分钟，页面显示“正在重连…”，续上后一个字节不多不少。只有设备上的主进程本身重启（例如更新）、或者走的是网关中转时，断线仍会结束 shell。
- 实测（Ubuntu 22.04，32 线程主机；两台真实主进程之间的直连隧道）：打开桌面后主进程多用 4.4 MB 内存，关着时 0.3 MB（代码）；监视器开着占一个核的 0.4 %；桌面空闲时每秒 0.22 KB；窗口 32 ms 内出现；断开隧道 0.6 秒后续上，终端里正在跑的命令没断；安装包增加约 155 KB。
- 测试：`tests/test_sysdesk.py`、`tests/test_server_copies.py`、`tests/test_server_desktop_ui.cjs`、`tests/test_resume.py`（终端部分）；发布时 CI 在 Windows 上以 LocalSystem 验证别的电脑的文件能到登录用户的剪贴板，并由另一个程序读出来（`scripts/session_helper_smoke.py`）。

---

## 5. R2：device 插件与设备能力契约

### 5.1 节点形态（嫁接自 C，面向非 PC 设备）

| profile | 例子 | 进程模型 | 连接方式 | 唤醒 |
|---|---|---|---|---|
| `full` | Windows/Linux/macOS PC、Linux 服务器 | anx manager 加插件 | manager 出站 WSS `/ingress/{agent_id}` | manager 在本机启动进程 |
| `lite` | Android/iOS 手机、边缘盒子 | 单个原生 App 直接实现 link protocol 的子集（hello/ready/catalog/tool_call/media_get），只提供一个 MCP：`device` | 同一个入口，允许频繁断线 | 在线时用 App 通知；离线时用 `push` 适配器（先定义接口，后实现） |
| `relay` | 手表（经手机）、BLE 传感器 | 由宿主节点代理 | 宿主的 catalog 里多一个 MCP `device-<child>` | 由宿主转发 |

服务器就是 `profile=full, form=server`：没有 screen 和 uia 能力，`reachable: always`，适合托管长期运行的 codex/claude 会话。7×24 的远程连接器已经改为默认跑在网关里（决策 D10，§7.1），不再需要专门的服务器节点。

### 5.2 契约 `anx.device/1`（`schemas/device-contract.v1.json`）

**(a) catalog 新增 `device` 描述块**（旧网关会忽略它）：

```jsonc
"device": {
  "contract": "anx.device/1", "id": "pc-main",
  "hostname": "<hostname>",                      // 设备自报主机名（决策 D6），显示名的默认值
  "profile": "full", "form": "desktop",          // desktop|laptop|server|phone|tablet|watch|edge
  "platform": "windows", "os": "10.0.26200", "arch": "x86_64",
  "agent_version": "0.2.0", "mcp": "device", "reachable": "always",   // always|intermittent|push-only
  "capabilities": {
    "info": {"v": 1}, "notify": {"v": 1}, "files": {"v": 1}, "time": {"v": 1},
    "exec": {"v": 1}, "edit": {"v": 1}, "search": {"v": 1}, "plan": {"v": 1}, "media": {"v": 1}, "watch": {"v": 1}, "ask": {"v": 1},
    "screen": {"v": 1, "available": true}, "uia": {"v": 1, "available": true, "reason": null},
    "input": {"v": 1}, "agents": {"v": 1}, "companion": {"v": 1}
  },
  "agent_runtimes": {
    "claude": {"available": true, "path_known": true}, "codex": {"available": true},
    "companion": {"available": true, "routes": 4}
  }
}
```

agent 在 `refresh()`（agent.py:317）里调用 device 插件的 `device_info` 来填写这一块。插件没起来时，按 `sys.platform` 合成一个最小描述块，只声明 `info`，并标记 `degraded: true`。

**(b) 能力与标准工具名**（已有的工具名全部不变；新能力的工具一律带 `<capability>_` 前缀）：

| 层 | 能力 | 标准工具 | Windows 现状 |
|---|---|---|---|
| 核心，必须实现 | `info` | `device_info()` | 新增 |
| | `notify` | `notify(title, body, level="info"|"warn"|"urgent", actions?, dry_run?)` | 新增：Windows toast，失败时退回托盘气泡；Linux 用 notify-send |
| | `files` | `file_list`、`file_read(path, offset, limit)`、`file_write(path, content, mode)`、`file_stat` | 新增：遵守 policy.py 的 `allowed_roots`；手机上限制在 App 沙箱内 |
| | `time` | `curr_time`、`sleep` | 已有 |
| 标准，可选 | `exec` | `exec_command`、`write_stdin`、`exec_kill`、`exec_list`；可选 `exec_wait`（0.8.35，旧设备由网关代为提供） | 已有 |
| | `edit` | `edit_file`、`patch_file` | 取代原 `apply_patch` |
| | `search` | `file_glob`、`file_grep` | 新增。工具名沿用 `file_` 前缀而不是 `search_`，和 `file_read` 等排在一起 |
| | `plan` | `update_plan` | 已有 |
| | `media` | `view_image` + `media_get` 反向 RPC | 已有 |
| | `watch` | `watch_create/training/list/cancel/event/events` | 已有 |
| | `ask` | `request_user_input(_async/_result)` | 已有。工具名和 schema 不变，但网关声明 `ask/1` 时，实现改为经 `hub_call ask_create` 创建网关侧的 ask（§8.12），问题卡片出现在收件箱和 toast 上，`_result` 从网关取答案；网关不可用时退回今天的本机弹窗（决策 D11） |
| | `agents` | `agent_sessions(kind, workdir)`（§8.3） | 新增 |
| | `companion` | `companion_routes` | 已有（server.py:706-715） |
| 平台：windows | `screen` | `list_screens`、`screenshot`、`vision` | 已有 |
| | `uia` / `input` | `start_control`、`stop_control`、`control_status`、`read_ui`、`element` / `mouse`、`keyboard` | 已有 |
| 将来：android | `location`、`camera`、`sensors`、`clipboard`、`battery`、`apps` | `location_get`、`camera_capture`、`sensor_read`…… | — |
| 将来：watch | `health`、`haptics` | `health_read`；`notify` 加 `haptic` 字段 | — |
| 将来：server | `service` | `service_status`、`service_restart` | — |

规则：
1. 同名工具在所有平台上用同一个 inputSchema 公共子集，平台特有的参数只能以可选参数形式追加。
2. 每个工具的 `_meta` 写 `{"anx/capability": "<id>", "anx/contract": "anx.device/1"}`。网关据此给出可读的错误，例如 `device remote-2 lacks capability 'screen' (platform=linux)`，而不是 unknown tool。
3. 能力可以在运行时不可用。例如 UIA 需要交互式桌面，锁屏或断开远程桌面时报告 `available:false` 并附 `reason`。
4. 内部工具（`session_identity` 等）带 `_meta["anx/internal"]=true`，不出现在 tools/list 和 toolsearch 中。

**(c) 平台实现目录**：`plugins/device/src/device/platform/{common,windows,linux,darwin}/`，每个目录导出 `CAPABILITIES = {...}`。server 按这张表注册工具，也就是把今天 server.py:442-453 的 win32 门控泛化。现有的 TOOL_ANNOTATIONS（server.py:229-306）保持不变，由快照测试锁住。

**(d) 合规测试**：`anx device conformance <mcp-url>` 检查以下各项：核心工具是否齐全；`device_info` 能否通过 schema 校验；每个声明的能力，对应工具是否存在且带 `_meta`；`notify(dry_run=true)` 能否成功；每个工具是否都有 annotations。CI 在 windows 和 ubuntu 上对 `plugins/device` 各跑一遍。将来的 Android 实现通过 adb 端口转发跑同一套测试。

- M5 实现备注：插件目录仍是 `builtins/device`、内部包仍是 `src`（`src.*` → `device.*` 的包改名推迟，见 M5 提交说明），平台表在 `builtins/device/src/platform/{common,windows,linux,darwin}/`。契约 schema 在 `schemas/device-contract.v1.json`（打包进 wheel 的 `agent_nexus/schemas/`），其中 `x-anx-standard-tools` 是每个能力必须提供的工具，`x-anx-optional-tools` 收属于某个能力但不强制的工具（目前为空）。agent 在每次 refresh 时调用插件的 `device_info`，校验通过才发布，失败时发布 `degraded` 块；`cloud.hostname` 仍覆盖插件自报的主机名。设备新增 feature `device-contract/1`。网关：设备缺工具时，按其它设备工具的 `_meta` 或契约表找出能力名，报 `device <显示名> (<id>) lacks capability '<cap>' (platform=<p>): <reason>`；未声明能力的工具不直出（legacy 与 degraded 设备不过滤）；`_meta["anx/internal"]` 的工具不进 tools/list 与 toolsearch，但 `tooluse` 仍可调用；直出工具透传设备的 `_meta`。`/media` 优先用 `device.mcp` 指名的本地 MCP。`notify` 的 `actions` 为 `[{id, label, link?}]`（≤5 个），toast 按钮的回传（`toast_actions/1`、`ask_answer`）随 M17 实现，M5 不声明该 feature。

### 5.3 改名的机械步骤

- `git mv builtins/codex-mcp plugins/device`，内部包 `src.*` 改名为 `device.*`。清单改为 `name: device`、`aliases: ["workspace"]`。
- `registry.discover()`（registry.py:236 起）：如果 `plugins.device` 不存在而 `services.workspace` 存在，就用后者。
- mcpkit 0.2 的 `Service.load` 按 `aliases` 回退，所以 codex-mcp 的 settings.py 即使继续读 `services.workspace`，也能拿到配置。
- `configured_workspaces()` 的默认 mcp 从 `"workspace"` 改为 `"device"`（agent.py:157、167）。`LocalGateway._dispatch` 收到 `tool_call` 或 `media_get` 的 `mcp:"workspace"` 时，按别名解析到 `device`（agent.py:386、404）。
- OmniParser 权重（1.1 GB）不进仓库，也不进 NSIS 安装包。`vision` 第一次使用时下载到 `plugin-data/device/models/`。AGPL 依赖做成可选 extra，并写进 NOTICE。

### 5.4 网关暴露规则

- tools/list：选中了设备时，直出该设备 device MCP 的工具。没有选中时，取所有在线设备工具名的并集，保持 gateway.py:221-234 现有的行为。
- 新的 `DeviceProvider`（由 WorkspaceProvider 改名）按选中设备的 capabilities 过滤，不具备的能力不直出。如果调用落到了不具备该能力的设备上，返回带能力名的 RoutingError。
- 内部工具不暴露。

### 5.5 “workspace” 术语演进与向后兼容

| 新工具 | 旧工具（别名） | 说明 |
|---|---|---|
| `device_list(include_offline=false, capability=None, workspace_id=None)` | `workspace_list(workspace_id=None)` | 新工具返回 `{"devices":[{device_id, display_name, hostname, alias, profile, form, platform, online, capabilities, agent_runtimes, workdirs:[{name,path}], wakeable_kinds}]}`；旧工具返回原结构 `{"workspaces":[...]}`（gateway.py:150-154），每项只追加 `device_form`、`online`、`display_name` 三个字段 |
| `use_device(device_id, workdir="default", session_name=None, kind=None, resume_id=None, companion_route=None, wake="auto", workspace_id=None)` | `set_workspace(agent_id, workspace, + 同样的可选参数)` | 共用同一个实现。`workspace_id` 是调用方已经持有的句柄（§8.2 第 3 层用它改名）。返回旧字段的超集 `{workspace_id, agent_id, workspace, path, mcp, address, name_source, renamed_from?, mail:{unread}, hint}` |

- 配置开关 `gateway.legacy_tools`：`"listed"`（默认，新旧名都出现在 tools/list）| `"hidden"`（旧名不列出但可以调用，用 FastMCP `on_list_tools` 中间件过滤）| `"off"`。0.8.35 起默认是 `"hidden"`（§20.1），**永远不设为 `"off"`**。
- `RESERVED_TOOLS`（federation.py:13）新增：`device_list, use_device, mail_send, mail_inbox, mail_read, mail_wait, mail_who, mail_bye, mail_status, mail_recall, ask_user`（后来加了 `send_file`，§8.5）。同步修改 `tests/test_cloud.py:165` 的断言。
- **显示名（决策 D6）**：`display_name = alias or hostname or agent_id`。备注名存在网关 `devices.alias`，由网页控制台或本机控制台设备页（`hub_call device_admin {op:"set_alias"}`）设置。所有面向 agent 的输出（`device_list`、`workspace_list`、`mail_who`、`use_device` 返回值里的 `device_display`、未读提醒、唤醒提示词、系统邮件）都显示 `display_name`，并在第一次出现时附 `(<agent_id>)`；输入侧 `device_id`/`agent_id` 参数同时接受 agent_id 和 display_name（display_name 有重名时报错并列出候选）。地址仍是 `<name>@<agent_id>`，展示时写成 `<name>@<display_name>`。
- 网关 instructions（gateway.py:142-147）改写：先介绍 `device_list`/`use_device` 和邮箱用法；说明旧名仍然可用；要求在 `use_device` 时带上 `session_name` 和 `kind`，并且每次调用都传 `workspace_id`；不带 `session_name` 时会得到自动名，之后带 `session_name` 和手上的 `workspace_id` 再调一次即可连同邮件改名（§8.2）。

---

## 6. R3：插件平台

### 6.1 原则

- 插件就是“一个目录 + 一份 `mcp-service.json`”。v1 清单（没有 `schema_version`）照今天 `registry._build`（registry.py:270-318）的逻辑解析；v2 只在 v1 基础上增加字段。v2 的 JSON Schema 由 `sdk/mcpkit` 的 pydantic 模型生成，放在 `schemas/plugin-manifest.v2.json`，CI 校验二者一致（嫁接自 B）。
- 插件类型：`process`（HTTP MCP 进程，即现状）、`stdio`（由 manager 用 stdio 拉起，可以直接包装 npx/uvx MCP）、`observe`（只观察，即现状）。
- 内置插件只有 `device`，随 runtime 一起发布，可以禁用，不能卸载。其他插件**一律手动安装**，来源可以是 git URL、本地路径或压缩包。
- agent-nexus 不保存任何 GitHub token，私有仓库的认证交给用户的 git 凭据，而且只在“第一台”设备（通常是 pc-main）上需要。其他设备从网关的插件库一键安装（决策 D4r，§6.12），不需要任何 GitHub 凭据。

### 6.2 manifest v2 示例：企业微信插件（零凭据）

```json
{
  "$schema": "https://raw.githubusercontent.com/muxigame/agent-nexus/v0.2.0/schemas/plugin-manifest.v2.json",
  "schema_version": 2,
  "name": "wechat",
  "display_name": "企业微信",
  "version": "0.4.0",
  "description": "读取这台电脑上企业微信的会话、消息和附件，以登录身份发送消息，查看和提交周报。发送和提交会以你的身份真实生效。",
  "publisher": "muxigame",
  "repository": "https://github.com/muxigame/anx-plugin-wecom",
  "license": "MIT",
  "icon": "favicon.png",
  "kind": "process",
  "platforms": ["win32"],
  "requires": {
    "agent_nexus": ">=0.2,<1",
    "mcpkit": ">=0.2,<0.3",
    "python": ">=3.11",
    "tools": ["uv"],
    "binaries": [{"name": "WXWork.exe", "optional": false, "hint": "需要已登录的企业微信 Windows 客户端"}]
  },
  "aliases": [],
  "legacy": {"dirs": ["wechat-mcp"]},

  "install":   {"steps": [{"run": ["uv", "sync", "--frozen", "--extra", "mcp"]}], "timeout_s": 900},
  "update":    {"migrate": null},
  "uninstall": {"steps": [], "keep_data": true},

  "command": ["uv", "run", "--extra", "mcp", "python", "-m", "wecom_reader.mcp.server",
              "--transport", "http", "--host", "{host}", "--port", "{port}"],
  "port": 8402,
  "env": {
    "WECOM_READER_DECRYPTED_DIR": "{data}/runtime/decrypted",
    "WECOM_READER_DERIVED_DIR": "{data}/runtime/derived"
  },
  "health": {"path": "/healthz", "interval": 60, "startup_timeout_s": 90},
  "autostart": true,
  "autorestart": true,
  "logs": ["{data}/logs/*.log"],
  "mcp": {"path": "/mcp", "auth": "none", "expose": "search", "media": true},

  "settings": {"media_ttl_s": 86400},
  "config": {
    "schema": {
      "type": "object",
      "properties": {
        "media_ttl_s": {"type": "integer", "title": "附件链接有效期（秒）", "default": 86400, "minimum": 60},
        "public_url":  {"type": "string", "format": "uri", "title": "公网地址（可选）", "x-anx-target": "service"}
      },
      "required": []
    },
    "ui": {"groups": [{"title": "常用", "fields": ["media_ttl_s"]},
                      {"title": "高级", "fields": ["public_url"], "collapsed": true}]},
    "restart_on_change": ["media_ttl_s", "public_url"],
    "actions": [
      {"id": "status", "title": "运行状态", "http": {"method": "GET", "path": "/anx/status"}, "display": "kv"}
    ]
  },
  "secrets": [
    {"name": "journal-cookie", "title": "周报提交 Cookie（可选）", "required": false,
     "description": "只有 submit_weekly_report / check_journal_credentials 用到；收发消息不需要任何凭据"},
    {"name": "journal-sid", "title": "周报 sid（可选）", "required": false}
  ],
  "data": ["runtime/", "logs/"],
  "permissions": {"declared": ["ui-automation", "process-memory-read", "network:outbound"]}
}
```

周报相关的两个 secret 已经核实：插件读取的是 `wechat/journal-cookie` 和 `wechat/journal-sid`（legacy `wechat-mcp/wecom_reader/mcp/server.py:816-857`），收发消息的路径不读它们。两者都是 `required: false`，所以不会让插件进入 `needs_config`。

作为对照，一个需要凭据的插件（payment）这样写：

```json
"secrets": [
  {"name": "oauth-password", "title": "OAuth 授权口令", "required": true, "generate": true},
  {"name": "bearer-token",   "title": "Bearer Token",   "required": false, "generate": true}
],
"data": ["config.json", "qrcodes/", "secrets-backups/"],
"config": {"schema": {"type": "object", "properties": {
  "config_file": {"type": "string", "default": "{data}/config.json", "title": "收款目录文件"}}, "required": []}}
```

### 6.3 字段语义（写进 schema）

| 字段 | 说明 |
|---|---|
| `name` | `^[a-z0-9][a-z0-9-]{0,39}$`，同时是 `mcp_id` 的服务段（受 federation.py:11 的 ID_PATTERN 约束） |
| `version` | semver。git 来源的插件，tag 必须是 `v<version>` |
| `requires.agent_nexus` | semver 范围。不满足时拒绝安装或启动，并提示应该升级哪一边 |
| `requires.mcpkit` | `<0.2` 或缺省时走 §4.5 的影子根目录 |
| 占位符 | 保留 `{port}`、`{host}`、`{dir}`（registry.py:113-118）；新增 `{data}`（`plugin-data/<name>`）、`{root}`、`{secrets}`（`secrets/<name>`）、`{wheels}`（runtime 自带的 wheels 目录） |
| `install.steps[]` | 在 staging 目录里依次执行。可用的环境变量有 `ANX_ROOT`、`MCPM_ROOT`、`ANX_PLUGIN_ID`、`ANX_PLUGIN_DIR`、`ANX_PLUGIN_DATA`、`ANX_WHEELS`，以及共享的 `UV_CACHE_DIR`。步骤类型：`run`（argv，可以按平台写成 `{win32: [...], linux: [...]}`）、`uv`、`npm` |
| `config.schema` | JSON Schema 2020-12 的子集：string/integer/number/boolean/enum/基础类型数组/两层以内的 object；`format` 支持 `uri`、`path`、`email`、`multiline`、`secret` |
| `x-anx-target` | `settings`（默认，写入 `plugins.<n>.settings.<k>`）或 `service`（写入 `plugins.<n>.<k>`，只允许 mcpkit 的 `SERVICE_KEYS`） |
| `x-anx-widget` / `x-anx-advanced` / `x-anx-placeholder` | UI 扩展，定义在 `schemas/config-ui.v1.json` |
| `secrets[]` | 只声明名字、标题、是否必填，可选 `generate`（随机生成）。值存放在 `secrets/<name>/<secret>`，用 mcpkit `write_secret`/`protect` 写入。配置里只出现 `{"$secret": "<name>/<secret>"}`，控制台只显示“已设置/未设置”和 `updated_at` |
| `config.actions[]` | 控制台上的按钮，manager 只代理清单里声明过的 path |
| `GET /anx/status` | 可选，返回 `{"items":[{"label","value","level"}]}`，显示在配置页顶部 |
| `data[]` | 更新时需要保留的相对路径（照顾把数据写在代码目录里的旧插件）。新插件应该用 `ANX_PLUGIN_DATA` |
| `permissions` | **仅作说明**，在安装确认页展示，不强制。预留开关 `security.enforce_plugin_permissions: false` |
| `mcp.expose` | `search`（默认）或 `direct`（加 `<name>__` 前缀后进入 tools/list）。device 是唯一的无前缀直出插件 |

缺少必填配置或必填 secret 时，插件状态为 `needs_config`，supervisor 不会自动启动它。

### 6.4 目录与锁文件（版本化目录，不用符号链接，嫁接自 B）

```
<root>/plugins/<name>/0.4.0/          代码（git checkout / 解包），含插件自己的 .venv
<root>/plugins/<name>/0.3.2/          上一版，用于回滚，只保留 1 份
<root>/plugins/<name>/current         文本文件，内容为 "0.4.0"
<root>/plugins/.staging/<name>-<rand>/
<root>/plugin-data/<name>/            持久数据
<root>/secrets/<name>/
<root>/plugins/plugins.lock.json
```

```json
{"wechat": {"version": "0.4.0", "previous": "0.3.2", "mode": "managed",
  "source": {"type": "git", "url": "https://github.com/muxigame/anx-plugin-wecom.git", "ref": "v0.4.0", "commit": "9f2c…"},
  "manifest_sha256": "…", "installed_at": "2026-11-20T08:00:00Z"},
 "unity": {"mode": "link", "path": "D:/dev/anx-plugin-unity", "version": "0.2.1"}}
```

`registry.discover()` 的扫描基目录加入 `<root>/plugins/*/current`，link 插件按锁文件里的绝对路径加入扫描。以点开头的目录照旧跳过（registry.py:247）。

### 6.5 安装 / 更新 / 卸载

**安装**：`anx plugin install <src> [--ref vX] [--link] [--sha256 H] [--yes]`，控制台对应“插件 → 添加”，有 Git、本地文件夹、压缩包三个页签。

1. **获取**到 `.staging/`：
   - git：`git clone --depth 1 --branch <ref>`，ref 默认取最高的 semver tag。
   - 本地路径：复制，过滤 `.venv`、`node_modules`、`logs`。`--link` 时只登记路径。
   - 压缩包（本地或 URL，`.zip`/`.tar.gz`）：解包时拒绝绝对路径和 `..`；带了 `--sha256` 就先校验。
2. **校验**：清单要符合 schema；检查 `requires`、平台；名字不能被别的来源占用；端口冲突沿用 `_flag_port_clashes`（registry.py:340）；`requires.binaries` 缺失只警告。
3. **确认页**（这是 UX，不是安全机制）：显示名称、版本、来源 commit、`permissions`、install steps 的完整命令行，以及需要填写的 secret。CLI 加 `--yes` 跳过。
4. **执行 install.steps**：日志流式写到 `.anx/logs/plugins/<name>-install.log`，控制台通过 SSE 实时显示（复用 web.py:289 的 `/logs/stream` 机制）。单步默认超时 600 秒。
5. **定版**：`os.replace(staging, plugins/<name>/<ver>)`，写 `current` 和锁文件，触发 `/api/rescan`。
6. 有必填项时进入 `needs_config`，控制台直接跳到配置页；否则按 `autostart` 启动，在 `health.startup_timeout_s` 内健康检查通过才算 `running`。超时只标记 `unhealthy`，不自动删除。之后 agent 刷新 catalog（agent.py:559 的 refresh_loop）。

**实现记录（M8，2026-11-10）**：`agent_nexus/plugins/installer.py`。与上文的两处差别：① install steps 在最终版本目录里执行，而不是 `.staging`——uv 的 `.venv` 和 editable `../mcpkit` 记录的是绝对路径，搬动后会失效；失败时整个版本目录删除，效果相同。② 私有插件依赖 `mcpkit = {path = "../mcpkit"}`，安装时把 runtime 自带的 mcpkit 复制到 `plugins/<name>/mcpkit`（其他相对依赖从源文件夹旁边复制），`uv sync` 原样可用。v1 清单的默认安装步骤：有 `package.json` 且没有 `node_modules` 时 `npm ci --omit=dev`，有 `pyproject.toml`（优先 `cwd`）时 `uv sync`（带上 command 里的 `--extra`/`--no-dev`）。首次启动的健康检查失败（退出、`unhealthy` 超时）回滚到安装前（旧版本、`current`、锁文件、配置条目）；mcpkit 以退出码 2 拒绝配置、或缺少必填项时不算失败，状态为 `needs_config`；端口被占用为 `conflict`，提示改端口。安装包模板里没有代码的插件条目显示为 `not_installed`（未安装），不再是“配置错误”。卸载保留 `settings`、`plugin-data/<name>`、`secrets/<name>`，`--purge` 才删除。

**更新**：`anx plugin update <name> [--ref]`。后台每 12 小时 `git ls-remote --tags` 一次，有新版本就在控制台提示。

1. 把新版本获取到新的版本目录并执行 install，旧进程照常运行。
2. 停掉旧进程（复用 supervisor stop），把 `data[]` 列出的旧式数据搬过去（同卷 rename），然后改写 `current`。
3. 如果有 `update.migrate` 就执行它，然后启动并做健康检查。
4. **失败自动回滚**：`current` 改回旧版本，数据搬回，启动旧版本，标记 `update_failed`，保留日志。
5. 新版本如果新增了必填配置，就停在 `needs_config`，等用户填写后再切换。
6. link 插件不支持更新，提示“由用户自行管理”。

**卸载**：`anx plugin uninstall <name> [--purge]`。先停止，再尽量执行 `uninstall.steps`，然后删除代码目录，移出锁文件和 `plugins.<name>` 运行参数。`plugin-data/<name>` 和 `secrets/<name>` **默认保留**，只有 `--purge` 才删除，删除前要确认。device 插件拒绝卸载。

**manager API**（加在 web.py:276-291 的路由表旁边）：

```
GET    /api/plugins                         列表、状态、可更新版本
POST   /api/plugins/install                 {source:{type,url|path,ref,sha256}, link} → job_id
GET    /api/plugins/jobs/{job_id}/stream    SSE 安装日志
POST   /api/plugins/{name}/update           {ref?}
DELETE /api/plugins/{name}?purge=0|1
GET    /api/plugins/{name}/config           {schema, ui, values, secrets:{k:{set,updated_at}}}
PUT    /api/plugins/{name}/config           {values}（422 时附字段路径）
PUT    /api/plugins/{name}/secrets/{secret} {value} 或 {generate:true}
POST   /api/plugins/{name}/actions/{id}
```

旧的 `/api/services/*` 保留，作为运行态视图。

### 6.6 配置页渲染

前端用一个小型的 schema 表单渲染器（`static/schema-form.js`，不依赖第三方库），类型对应关系：string 用 input，integer/number 用 number，boolean 用 switch，enum 用 select，`format:secret` 用 password（只写不读），`format:path` 用 folder 选择器，`multiline` 用 textarea。`ui.groups` 用来分组和折叠。前后端都做校验，后端用 `jsonschema.Draft202012Validator`（这个依赖已在 gateway.py 使用）。旧的 `EDITABLE_FIELDS`（registry.py:36-39：port、autostart 等）放到配置页的“运行”标签下。v1 清单没有 schema，退回到原始 JSON 编辑框。

### 6.7 mcpkit 0.2（`sdk/mcpkit`）

- 配置文件名按顺序查找 `("agent-nexus.json", "mcp-manager.json")`（mcpkit/config.py:38、195-205）；根目录先读 `ANX_ROOT`，再回退 `MCPM_ROOT`；`Service.load` 支持 `aliases`；新增 `plugin_data_dir()`、`service.secret("name")`（包装 `read_secret`，config.py:297），以及 `{"$secret":...}` 引用的解析。
- `mcpkit.plugin`：`@service.action("id")` 注册 `/anx/actions/<id>`，`@service.status` 注册 `/anx/status`；settings 按清单 schema 校验并填充默认值，不合法时打印字段路径并以退出码 2 退出，manager 显示为“配置错误”。
- `mcpkit.manifest`：pydantic 模型，并导出 `schemas/plugin-manifest.v2.json`。
- `mcpkit plugin new <name>`：从 `templates/plugin-python` 生成插件仓库，包括清单、server、tests、`.github/workflows/ci.yml`，以及忽略 `logs/ runtime/ secrets/ config.json *.sqlite3 *keys*.json .venv/` 的 `.gitignore`。
- `mcpkit plugin validate [dir]`：校验 schema，检查占位符是否合法，检查图标不超过 10 KB（registry.py:44）。
- `mcpkit plugin smoke [dir]`：在临时根目录里按清单安装，启动，做健康检查，调用 `tools/list`，**断言每个工具都有 `title` 以及 `readOnlyHint` 和 `destructiveHint`**（否则 ChatGPT 每次都会要求确认，教训见 gateway.py:22-25），最后停止。
- `mcpkit.testing`：pytest fixture `plugin_server`。
- 分发方式：插件依赖写成 `mcpkit @ git+https://github.com/muxigame/agent-nexus@mcpkit-v0.2.0#subdirectory=sdk/mcpkit`。核心仓库是公开的，所以私有插件的 CI 不需要额外凭据。离线安装时，runtime 自带 `wheels/mcpkit-*.whl`，通过 `--find-links {wheels}` 使用。

### 6.8 六个插件的拆仓

| 插件 id | 新私有仓库 | 历史 | 凭据和数据（从保险库配回） |
|---|---|---|---|
| wechat | `anx-plugin-wecom` | 从 `WorkSpace/mcp/nested-git-backup` 恢复 `.git`。上游是 wecom-reader 的 `feat/initial-release` 分支，本地改动（+2249/−283）先做一次提交再推送；保留上游 LICENSE | **无**。`runtime/decrypted`、`wxwork_keys.json` 是运行时派生数据，放 `{data}/runtime`，可以重新生成，不算凭据 |
| payment | `anx-plugin-payment` | 新历史 | `repo/builtins/payment-mcp/{config.json,qrcodes/*,secrets/backups/**,logs/*oauth*.json}` 恢复到 `plugin-data/payment/`；`root/secrets/payment/*` 恢复到 `secrets/payment/` |
| jubian-go | `anx-plugin-jubian-go` | 新历史；`config.example.json` 入库 | 迁移时把明文密码转存到 `secrets/jubian-go/password` |
| ones | `anx-plugin-ones` | 新历史；`logs/` 被 gitignore | `root/secrets/ones/token` |
| unity | `anx-plugin-unity` | 在 muxigame 下 fork 上游 unity-mcp 的 beta 分支（2fcc1795），本地 2 个修改文件和 3 个新增文件合为一个提交；`cwd: "Server"` | 无 |
| chrome-devtools | `anx-plugin-chrome-devtools` | 新历史；install steps 包含 `npm ci` | `root/secrets/chrome-devtools/*` |

每个仓库都要做到：`.gitignore` 由模板生成；清单升级到 v2，写上 `legacy.dirs`；`git status` 干净、gitleaks 无告警后才 push；CI 调用可复用的 `plugin-ci.yml`（§11.3）。

### 6.9 凭据配回：`anx secrets restore`（满足“后面我还得配置回去”）

```
anx secrets restore --vault <WorkSpace/mcp/credentials-vault> [--root <root>] [--include optional] [--apply]
```

默认只打印计划，不做写入。逐个文件比较 sha256：目标不存在就写入；内容相同就跳过；内容不同就**列为冲突，不覆盖**。写入后调用 `protect()`。全程**不打印任何凭据内容**。

| 保险库路径 | 恢复到 | 时机 |
|---|---|---|
| `root/secrets/<svc>/**`（chrome-devtools、ones、payment、workspace、cloud…） | `<root>/secrets/<svc>/**`，路径不变；`workspace/*` 另外复制到 `device/*` | 随时 |
| `root/secrets/cloud-agent-*.env` | `<root>/secrets/`，路径不变（agent token，`cloud.token_env` 或 `token_secret` 会引用） | 随时 |
| `root/mcp-manager.json`、`root/mcp-manager.json.bak-*`、`root/.mcp-manager/*.json` | **不直接覆盖**，只作为 `anx migrate --from-file` 的输入 | 新设备首次配置时 |
| `repo/builtins/payment-mcp/**` | 按清单 `legacy.dirs=["payment-mcp"]` 找到 payment 插件，写到它 `data[]` 声明的位置 | payment 插件安装**之后**才执行；没装就跳过并提示 |
| `repo/builtins/codex-mcp/logs/oauth-store.json.bak-domain` | 默认跳过；加 `--include optional` 时放到 `plugin-data/device/logs/` | 按需 |
| `repo/secrets/build-enrollment.json` | **永远不自动恢复**，只在本地构建私有版时用 `-Enrollment <vault 路径>` 引用 | 本地构建私有版时 |
| `root/云效apikey` | 跳过。接入云效连接器时在控制台“连接器 → 添加”里填写，值写入网关的连接器密钥存储（§7.3）；固定到设备的连接器才用 `anx secrets set connectors/yunxiao/key --from-file <path>` | 按需 |

恢复计划由一张映射表 `agent_nexus/secrets_restore.py:VAULT_MAP` 驱动。表里列不到的文件，会在计划里以“未映射”列出，不会被静默忽略。

### 6.10 企业微信：不需要凭据（R3 的硬约束）

- 现有行为：解密密钥在运行时从 WXWork 进程内存里提取，发送消息走已登录的客户端。两者都不需要用户提供任何凭据。
- 清单 `config.schema.required = []`，所有 secrets 都是 `required:false`，并且只影响周报提交。
- 验收（M9）：在干净的根目录执行 `anx plugin install <wecom 仓库>`，不填任何内容，状态直接变成 `running`/`healthy`，不会出现 `needs_config`。catalog 里有 `send_message`、`get_messages`、`list_conversations`。真机手工验收一次：读最近会话，并给“文件传输助手”发一条消息。CI 用 mock 的 sender 跑 `send_message`，不设置任何 secret。另外加一条 schema 断言：`required` 为空，所有 secrets 的 `required` 都是 false。

### 6.11 远程设备怎么安装私有插件（决策 D4，取代原来的 PAT 方案）

> **已被 D4r 修订**：内置私有插件改由网关上的插件库（§6.12）分发。下面的设备间中转方案没有实现，保留作以后“插件不想放在网关上”时的备选。

**控制台设备列表 → 选择目标设备 → “安装到此设备”**（网页控制台和本机控制台都有）：

1. 列表里为每个插件显示“已安装在哪些设备上（版本）”，数据来自各设备 catalog 里的插件版本。用户选择插件和来源设备（默认取版本最高、在线的那台），以及目标设备。
2. 网关检查：来源和目标都在线，且都声明了 `plugin_relay/1`；目标设备平台满足插件清单的 `platforms`。
3. 网关对来源设备发 `plugin_pack {name, version}`。来源设备执行与 `anx plugin pack` 相同的打包：只打包代码目录（排除 `.venv`、`node_modules`、`logs`、`plugin-data`、`secrets`、清单 `data[]` 声明的路径），生成 zip 和 sha256，并附上锁文件里的来源信息（`source.url/ref/commit`）。
4. 网关把分块**流式转发**给目标设备的 `plugin_install {transfer_id, name, version, sha256, size, source_meta}`，**只在内存里经过、不写盘**，单个包上限 `relay.max_package_mb`（默认 200）。目标设备把分块写入 `plugins/.staging/`，校验 sha256 后走 §6.5 的“校验 → 确认 → install.steps → 定版”流程，锁文件里记为 `source: {type: "relay", from: "<agent_id>", origin: <来源设备的 source>}`。
5. 目标设备用 `hub_call relay_report {transfer_id, state, log_chunk}` 回报进度，网关转给发起的控制台（SSE）。确认页（permissions、install steps、需要填写的 secret）显示在**发起操作的控制台**上，由用户点确认，确认结果随 `plugin_install` 的第二阶段下发。
6. **secrets 不随包转发**。目标设备缺必填 secret 时进入 `needs_config`，用户在控制台的目标设备配置页填写（经 `hub_call` 写到目标设备的 `secrets/`，网关不保存）。
7. 更新：目标设备上 `source.type=relay` 的插件，“检查更新”比对所有在线设备上该插件的最高版本，有更高版本时提示“从 <display_name> 更新”。
8. 回退方案：`anx plugin pack` 生成 zip，再在目标设备上 `anx plugin install x.zip --sha256 …`（离线场景、或对端是旧版 agent）。

远程设备**不需要任何 GitHub 凭据**。网关只做中转，不保存私有插件代码。

### 6.12 插件库：网关上的私有插件包（决策 D4r）

**存储。** 包放在 `plugin_repo.dir`（默认 `<state_dir>/plugin-repo`）下的 `<name>/<version>/<name>-<version>.zip`，索引在 `gateway.sqlite3` 的 `plugin_packages` 表（store 迁移 6：name、version、title、description、sha256、size、files、uploaded_at、uploaded_by、info_json）。配置 `plugin_repo: {dir, max_package_mb}`（默认 300 MB）；`plugin_repo.dir` 与 `downloads.dir` 重叠时网关拒绝启动。网关启动、`deploy/gateway/install.sh` 和 `anx-gateway migrate --apply` 都把目录建成只有 owner 可读（POSIX 0700，Windows 只给当前用户的 ACL）。包是**私有**的：`/downloads` 永不列出，所有接口都要 owner 或未吊销的设备凭据。

**打包：`anx plugin pack <folder> [-o out.zip]`**（`agent_nexus/plugins/pack.py`，纯函数）。读 `mcp-service.json`（v1/v2；版本号可来自 `pyproject.toml`）得到 name 和 version。排除：`.venv`、`.git`、`node_modules`、`__pycache__`、`.pytest_cache`、`.runtime-test`、`logs`、`secrets`、`tests`、`*.egg-info`、`config.json`（保留 `*.example.json`）、`*.sqlite3*`、`*.log`、`.env*`、`*keys*.json`、`oauth*.json`、插件自己 `.gitignore` 的条目、清单 `data[]` 声明的路径和 `env` 里指向 `{dir}/…` 的目录、v1 插件的数据目录（payment 的 `qrcodes/`、wechat 的 `runtime/` 等，`LEGACY_DATA`）、显然不是运行所需的目录（unity 的 `TestProjects/`、`website/`、`docs/` 等，`LEGACY_PRUNE`；清单可以用 `pack.exclude` 自己声明）。**文件名和目录名不分大小写**：Windows 和 macOS 上 `Config.json`、`.ENV`、`Secrets/`、`Logs/run.LOG` 就是 `config.json`、`.env`、`secrets/`、`logs/run.log`，插件会把它们当配置读，所以排除规则、数据路径和网关的检查都先转小写再比较（只有“不需要的 `tests/`”按原样比较：unity 的 `Editor/Resources/Tests` 是代码）。zip 里附 `pack.json`：`{format, name, version, content_sha256, files, created_at, excluded:{total, rules, examples}}`；文件时间固定，同样的内容得到同样的 `content_sha256`。

**凭据扫描（没有 `--force`）。** 留下的文件逐个检查：凭据类文件名（`*.pem`、`*.key`、`id_rsa`、`credentials*.json`、`*secret*.json`、`device-token` 等）、内容规则（私钥、AWS/GitHub/GitLab/Slack/Google/npm 令牌、`sk-…` 密钥、JWT）、看起来真实的 `password/token/secret/api_key/cookie` 赋值：带引号的值（`API_KEY = "…"`、`"token": "…"`）在**所有文本文件**里查，源代码（`.py`、`.js`、`.cs` 等）也查；yaml/ini/cfg/conf/properties/env/shell 文件里不带引号的 `password: …`、`password = …`、`export TOKEN=…` 也算（CRLF 也认）。占位符（`${…}`、`<…>`、`{{…}}`、`your-…`、`changeme` 等）、环境变量名、路径和带点的常量名（`MyApp.Http.LastToken`）除外。命中就拒绝打包，错误列出文件和规则，**从不回显匹配到的值**。网关收到上传时用同一套规则（`inspect_package`）再查一遍，另外拒绝包里出现 `logs/`、`secrets/`、`.git/`、`config.json`、`*.sqlite3*`、`*.log`、`.env*`、`*keys*.json`、`oauth*.json` 和清单声明的数据路径（同样不分大小写）。

**Windows 文件名与包外文件（网关检查）。** Windows 写文件时会去掉结尾的点和空格、把 `名字::$DATA` 当成 `名字`，所以 `config.json.`、`config.json `、`config.json::$DATA`、`.env ` 在设备上都会变成真正的 `config.json`/`.env`。安装器（`installer._safe_member`，网关的 `inspect_package` 也先调用它）直接拒绝这类成员名：路径的任何一段结尾是点或空格、含 `<>:"|?*` 或控制字符、或是 `CON`/`NUL`/`COM1` 等保留名，都是 `unsafe_archive`；名字规则另外按 Windows 实际写出的名字（`pack.windows_name`）比较。包用单一顶层文件夹时，顶层文件夹以外的任何成员（根目录的 `.env`、`.git/config`、`__MACOSX/…`）都算 `secrets_found`：安装器只取那个文件夹，这些文件不会被用到，却会存在网关上、发给每台下载的设备。

**隐私替换（打包时）。** 私有插件的文档和示例里带着 owner 自己账号的标识。`anx plugin pack` 在写进 zip 时替换它们（源文件夹不动），`pack.json` 的 `redacted` 列出改了哪些文件、哪条规则：任何文本文件里 `WXWork/<数字>` 的企业微信账号目录 → `WXWork/<account-id>`；`.md` 里带引号的 15 位以上数字 ID → `"<member-id>"`、UUID → 全零 UUID（代码里的 UUID 不动，可能是真常量）。规则只用通用模式，具体标识永远不写进本仓库；`content_sha256` 按替换后的内容计算。

**接口（`agent_nexus/plugin_repo.py`）。**

| 方法 | 路径 | 谁 | 说明 |
|---|---|---|---|
| GET | `/api/plugin-repo` | owner 或设备 | `{packages:[{name,version,title,description,sha256,size,files,uploaded_at,uploaded_by,platforms,latest}], max_package_mb}`，同名按版本从新到旧 |
| POST | `/api/plugin-repo[?replace=1]` | owner 或设备（见下面“谁能写”） | 请求体是 zip，或 multipart 的 `file`（multipart 必须带 `Content-Length`，否则 411 `length_required`：表单解析器会先把整个请求体落盘再交给我们计数；原始 zip 请求体可以分块，边收边计数）。网关重新校验清单、跑凭据扫描、查大小、算 sha256；同名同版本已存在时 409 `exists`，`?replace=1` 覆盖。201/200 `{package}`；422 `secrets_found`（带 `findings:[{path,rule}]`）/`invalid_manifest`/`invalid_archive`；413 `too_large`；403 `not_your_package` |
| DELETE | `/api/plugin-repo/{name}/{version}` | owner | 删除一个版本 |
| GET | `/api/plugin-repo/{name}/{version}/download` | owner 或设备 | 流式返回 zip，带 `X-ANX-SHA256`；匿名、错误或已吊销的令牌 401；name/version 只接受插件名和版本号的模式，不可能穿越目录 |
| POST | `/api/devices/{id}/plugins/install` | owner | `{name, version?, enable?}`（缺省 version = 最新版），取代原来的 501。网关对设备发反向 RPC `plugin_repo_install {name, version, sha256, size, path, enable}`，返回 202 `{job_id, device_id, display_name, name, version}` |
| GET | `/api/devices/{id}/plugins/jobs/{job_id}?since=N` | owner | 反向 RPC `plugin_repo_job`：`{state, log, log_total, result, error, code}`，控制台轮询显示进度 |

设备凭据：邀请码换来的每设备令牌（`device_tokens` 表，吊销即失效）以及 `agents`/`agent_groups` 环境变量里的旧令牌都算设备；`uploaded_by` 记 `owner`、`cli` 或 `device:<agent_id>`。

**谁能写。** owner（控制台 cookie、bearer、网关主机上的 `anx-gateway plugin-repo`）可以上传、覆盖、删除任何包。设备只能发布**自己的**插件：插件库里这个名字下已有的每个版本都必须是同一台设备上传的，否则 403 `not_your_package`“插件库里的 X 是所有者（或另一台设备）上传的：设备不能覆盖它或给它加新版本……”。这条同时挡住 `?replace=1` 覆盖和“发一个更高版本号”：包会在 owner 安装到的每台设备上跑安装步骤（`uv sync`、`npm ci`）和代码，而“安装到…”缺省装最新版本，一台被攻破的设备不能借此把代码推给其他设备。owner 覆盖了某台设备的包之后，这台设备也就不能再给它发新版本。共用一个 `agent_groups` 令牌的设备算同一个上传者。

**设备侧（新特性 `plugin_repo/1`）。** 只有运行在 manager 里的设备连接（`anx serve`、桌面端）才声明 `plugin_repo/1`，并应答 `plugin_repo_install` / `plugin_repo_job`（`HubLink.handlers`）；单独的 `anx-agent` 不声明。设备收到请求后由 `agent_nexus/plugins/hub_source.py` 用**自己的设备凭据**经 HTTPS 从网关下载到 `plugins/.uploads/`（上限就是网关索引里这个包的 `size`，没有时按 `max_package_mb` 的上界 4096 MB；所以 owner 调高 `plugin_repo.max_package_mb` 后设备照样能装），边下边算 sha256 并与网关索引里的值比对，不一致即拒绝（“插件包可能被篡改”）；然后交给 M8 安装器的 archive 流程（解包 → 安装步骤 → 健康检查 → 定版，失败回滚）。锁文件记 `source: {type: "hub", name, version, sha256}`；包里的名字或版本与请求不符也拒绝。设备离线 → 409 `device_offline`“X 不在线：等它连上网关后再安装”；没有 `plugin_repo/1` 的旧设备 → 409 `unsupported_device`“X 的 Agent Nexus 版本太旧……先把它更新到最新版本”；清单 `platforms` 与设备平台不符 → 409 `unsupported_platform`。

**本机控制台。** 加入网关后，“安装插件”弹窗的第一个来源是“插件库”（`GET /api/plugin-repo` 由本机 manager 代理，附上本机已安装的版本；没加入网关时返回 `not_joined`，不显示这个来源），选中后 `POST /api/plugin-repo/install {name, version?}` 在本机起同样的安装任务。未安装但插件库里有包的行显示“从插件库安装”；从插件库装的插件在库里有更高版本时显示 `有新版本 x.y.z` 和“更新”。

**更新与重装保留 owner 数据。** 一键“安装到…”/“有新版本”会对已装的插件做升级、降级或同版本重装。v1 插件把数据写在代码目录里（payment 的 `config.json`、`qrcodes/`、`secrets/`），所以安装器在放好新版本目录后、跑安装步骤前，把 `data[]`、`LEGACY_DATA` 和 `env` 里 `{dir}/…` 指向的路径从**当前版本**（同版本重装时是它的 `.old-` 备份）同卷搬到新目录（`Installer._carry_data`）；新包自带同名文件时 owner 的数据优先；安装失败时搬回去。之后清理 `.old-` 备份和更旧的版本目录不再会删掉数据。

**发布。** `anx plugin publish <folder|zip> [--replace]`：给文件夹时先打包，然后用本机的设备凭据 **HTTPS `POST /api/plugin-repo`** 上传（不走 `hub_call`：包可达 300 MB，远超链路消息上限）；吊销的设备得到 401。网关主机上用 `anx-gateway plugin-repo add|list|remove --config gateway.json`（add 复制而不是移动原文件，检查与上传相同）。

**边界。** 插件包永不进入公开仓库、CI 或 Release；包里没有凭据和数据，需要账号的插件装好后是 `needs_config`，在设备上填写（§6.9 的 `secrets restore` 照旧可用）。

---

## 7. R4：第三方 MCP 聚合（连接器）

### 7.1 运行位置（决策 D10：云端单一注册表，远程连接器默认跑在网关）

**注册表只有一个，存放在网关**（`gateway.sqlite3` 的 `connectors` 表，§8.4）。网页控制台和桌面端（本机控制台，经 `hub_call connector_registry`）都有“连接器 → 添加”按钮，写的都是这一份。

| `run_on` | 适用 | 行为 |
|---|---|---|
| `"gateway"`（**http/sse 的默认值**） | 远程 HTTP/SSE MCP，例如阿里云、Cloudflare、云效 | 网关进程里的 `ConnectorHost` 直接作为 MCP client 连上游。7×24 可用，**不依赖任何设备在线**。OAuth 登录在网关域名上完成（§7.3）。`mcp_id` 为 `hub/<name>`（`hub` 是保留的 agent_id，设备不能使用） |
| `"device:<agent_id>"`（**stdio 的默认值**，也可以手动选） | stdio MCP（只能在设备上起子进程）；只允许特定出口 IP 访问的服务；需要访问内网的服务 | 网关通过反向 RPC `connector_sync` 把这条定义下发给该设备，设备 manager 用今天的 `configured_targets`（agent.py:170-226）运行它，以 `<agent_id>/<name>` 出现在 catalog 里。定义里引用的 `{secret:…}` 从**该设备的** `secrets/` 读取，网关不保存 |

- 原来的“7×24 需要一个 `cloud-main` 无头节点”方案**作废**，网关本身就承担这个角色。
- 兼容：设备 `agent-nexus.json` 里本地写的 `connectors`（以及旧的 `cloud.mcps`）继续生效，在注册表里以 `source: "device-local"`、只读的形式展示，控制台提供“迁移到网关”按钮（http/sse）或“收编为固定到本设备”（stdio）。旧 agent 不支持 `connector_sync`，固定到它的连接器显示为 `pending_device_upgrade`。
- 网关托管连接器的安全边界：它们的 token 在网关上（§7.3），这是用户为 7×24 可用做的取舍，见风险 R20。

### 7.2 配置（注册表条目；旧的设备本地 `connectors`、`cloud.mcps` 按 §7.1 收编；schema 在 `schemas/connector.v1.json`）

注册表条目与原来设备侧 `connectors` 的写法一致，只多一个 `run_on`。`anx connector export/import` 与 `GET/PUT /api/connectors`（网关）读写的就是下面这个结构：

```json
"connectors": {
  "aliyun": {
    "title": "阿里云 MCP", "run_on": "gateway", "transport": "auto", "url": "https://<aliyun-mcp-endpoint>/mcp",
    "auth": {"type": "oauth", "scopes": [], "client": {"mode": "dynamic"}},
    "expose": "search", "session": "shared", "tools": {"allow": [], "deny": []},
    "timeout_s": 120, "enabled": true
  },
  "cloudflare": {
    "transport": "sse", "url": "https://<cf-mcp-endpoint>/sse",
    "auth": {"type": "oauth", "client": {"mode": "static", "client_id": "<id>", "client_secret": {"$secret": "connectors/cloudflare/client_secret"}}}
  },
  "yunxiao": {
    "transport": "http", "url": "https://<endpoint>/mcp",
    "auth": {"type": "headers", "headers": {"Authorization": "Bearer {secret:connectors/yunxiao/token}",
                                             "X-Api-Key": "{secret:connectors/yunxiao/key}", "X-Region": "cn-hangzhou"}}
  },
  "fs": {
    "run_on": "device:pc-main", "transport": "stdio", "command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "C:/data"],
    "env": {"SOME_KEY": "{secret:connectors/fs/key}"}, "cwd": "."
  }
}
```

- `transport`：`http`（Streamable HTTP）、`sse`、`stdio`、`auto`。`auto` 先发 Streamable HTTP 的 `initialize`；如果返回 400、404 或 405，就按 MCP 规范的向后兼容建议，对同一个 URL 发 GET 打开 SSE，从 `endpoint` 事件里取 POST 地址。探测结果缓存在 `.anx/connectors.json`。
- `auth.type`：`none`、`bearer`（兼容旧的 `token_env`）、`headers`、`oauth`。`{secret:…}` 和 `{"$secret":…}` 在 `run_on: gateway` 时解析到网关的连接器密钥存储（`/var/lib/agent-nexus/connectors/<name>/`，§7.3），在 `run_on: device:*` 时由该设备上的 mcpkit 解析；`{env:NAME}` 读取运行位置的环境变量。控制台填写的密钥值只写不读。
- `session: "shared"`：网关侧 `ConnectorHost` 每个连接器只维持一个上游会话；设备侧 `LocalGateway.client(name, scope)`（agent.py:229）对连接器强制把 scope 设为 `"shared"`，避免每个上下文句柄各起一个 stdio 子进程或 OAuth 会话。设为 `"per_context"` 则保持今天的行为。
- `expose`：`search` 是默认值，只出现在 mcplist、toolsearch、tooluse。`direct` 时由 `ConnectorProvider` 以 `<name>__<tool>` 的名字放进 tools/list（超过 64 字符时截断并加 hash），开关 `gateway.direct_connector_tools_max` 默认为 `null`。
- catalog 里每个连接器带 `{"kind":"connector","connector_id":"<name>","fingerprint":"sha256(规范化 URL)[:12]","auth_state":"ok|needs_login|error","error":…}`。`Hub.inventory` 已经透传 `error` 字段（federation.py:251）。
- 控制台“连接器 → 添加”（网页控制台和桌面端都有，写同一个注册表）：粘贴 URL 后，由**运行位置**执行 probe（默认网关；选了设备则由该设备执行，`anx connector probe` 是同一段代码），自动探测 transport，以及是否需要 OAuth（判断依据是 401 响应和 `WWW-Authenticate: Bearer resource_metadata=…`），并预先选好鉴权方式。粘贴的是 stdio 命令时，运行位置只能选设备。

### 7.3 OAuth 2.1：fastmcp `OAuth` 的子类，只覆盖两个钩子（嫁接自 A）

> **实现说明（M10/M11，2026-11-10）**：网关托管的连接器没有继承 SDK 的 `OAuthClientProvider`，而是 `agent_nexus/connectors/oauth.py` 的小型客户端（同样是 PRM → AS metadata → DCR → PKCE S256 + resource → 刷新）：登录与传输分开，控制台的 `POST …/login` 直接返回授权地址，回调路由交付授权码，工具调用路径只拿令牌、永不交互。流程与存储位置不变，细节见 docs/connectors.md。

fastmcp 自带的 `fastmcp.client.auth.OAuth` 继承自 mcp SDK 的 `OAuthClientProvider`，已经实现了 RFC 9728 资源元数据发现、RFC 8414 授权服务器元数据、RFC 7591 动态注册、PKCE S256 和刷新。我们只覆盖两个钩子：

**两个运行位置共用同一个子类，只是回调地址和存储位置不同（决策 D10）：**

| | `run_on: gateway`（默认） | `run_on: device:*` |
|---|---|---|
| redirect_uri | `https://<hub-domain>/oauth/connectors/callback/<name>`（`public_url` 下的固定路径，DCR 注册长期有效） | `http://127.0.0.1:<manager_port>/oauth/callback/<name>` |
| 谁发起登录 | 网页控制台或桌面端点“登录”→ 网关返回授权 URL → 在用户当前的浏览器里打开 | 本机控制台 |
| 回调保护 | 回调路由要求 state 匹配，且发起登录的控制台会话已经通过网关现有的 OAuth 登录（owner 身份）；state 一次性、5 分钟过期 | 同今天 |
| token 存放 | `/var/lib/agent-nexus/connectors/<name>/oauth.json`，属主 `agent-nexus`、权限 0600，systemd `ReadWritePaths` 已覆盖 | 设备的 `secrets/connectors/<name>/oauth.json` |
| `needs_login` 提醒 | 给 `me` 发系统邮件（出现在收件箱，在线设备弹 toast，§8.12） | 同左，并调用本机 `notify` |

```python
class ConsoleOAuth(OAuth):        # agent_nexus/connectors/oauth.py（网关和设备共用）
    # redirect_uri 固定（见上表），不用随机端口，DCR 注册才能长期有效
    async def redirect_handler(self, authorization_url):
        self.flow.publish(authorization_url)            # 交给控制台，由控制台打开系统浏览器
    async def callback_handler(self):
        if not self.flow.interactive:
            raise LoginRequired(self.name)              # 非交互路径上绝不弹出登录
        return await self.flow.wait_code(timeout=300)   # 由 /oauth/callback/{name} 路由填入
```

流程：
1. 添加连接器时，先用 `check_if_auth_required` 探测，需要认证的标记为 `needs_login`。
2. 用户点“登录”（网关托管：网关的 `POST /api/connectors/{name}/login`；固定到设备：manager 的同名路由）后，运行位置以 interactive 模式打开 client。SDK 依次完成：资源元数据（PRM）→ 授权服务器元数据（AS metadata，失败时回退到 OIDC discovery）→ DCR（`client_name="Agent Nexus (<agent_id 或 hub>)"`、`redirect_uris=[固定回调地址]`、`grant_types=[authorization_code, refresh_token]`、`token_endpoint_auth_method=none`）。授权服务器不支持 DCR 时，改用 `client.mode=static`（预注册的 client_id/secret）或 CIMD URL。然后生成 PKCE 的 verifier、challenge 和 state，**带上 `resource` 参数（RFC 8707）**。M11 要核实所用 SDK 版本是否会自动带上 resource，不会的话在子类里补上。
3. 浏览器回调（网关 `GET /oauth/connectors/callback/{name}?code&state`，设备 `GET /oauth/callback/{name}?code&state`）：校验 state，由 SDK 换取 token，回调页显示“登录成功，可以关闭”。网关回调路由与网关自身作为 OAuth 授权服务器的 `/authorize`、`/token` 路径互不重叠。
4. 存储：按上表的位置写 `oauth.json`，内容包括 client_info、tokens、expires_at、as_metadata、resource 和 redirect_uri。原子写入，并调用 `protect()`。**不使用 DPAPI**，这样 export/import 才能跨设备迁移（B 草稿在这一点上自相矛盾，这里统一处理）。
5. 刷新：遇到 401 或过期时由 SDK 刷新；另有后台任务在剩余寿命不足 20% 时主动刷新。每个连接器一把 `asyncio.Lock`，并处理 refresh token 轮换。遇到 `invalid_grant` 时清除 token、保留 client_info，状态改为 `needs_login`，然后给 `me` 发一封系统邮件（“aliyun 需要重新登录”，带登录链接；收件箱和 toast 见 §8.12），固定到设备的连接器另外调用本机 `notify`。
6. **交互式登录永远不会发生在 tool_call 路径上**。agent.py:185 那条约束（无人值守的 agent 不做交互 OAuth）继续有效。调用一个状态为 `needs_login` 的连接器，会立即得到可读的错误，例如“请在控制台的连接器页登录 aliyun”（固定到设备时注明设备的 display_name）。
7. 登出：如果授权服务器有 revocation_endpoint 就先撤销，然后删除 token（`DELETE /api/connectors/{name}/token`）。
8. 测试用的授权服务器：直接用 mcpkit 的 `PasswordOAuth`（它自带 DCR 和 PKCE），见 M11。

### 7.4 真实服务的核实（评审 gap）

文中阿里云和 Cloudflare 的 URL 都是占位符。M11 的验收要求：用 `anx connector probe <url>` 对阿里云 MCP 和 Cloudflare MCP 实测，记录以下几项：使用 Streamable HTTP 还是 SSE，401 和 `WWW-Authenticate` 的情况，PRM 和 AS metadata，是否支持 DCR，是否接受网关域名上的 https redirect（默认路径）以及 loopback redirect（固定到设备时），是否限制来源 IP（限制时只能固定到设备），需要哪些 scope，是否支持 offline_access 或 refresh。结果写入 `docs/connectors-tested.md`。如果某个服务不接受 loopback 或不支持 DCR，就走 static client 或 headers 模式，并在文档里写明配置方法。在实测之前，不对这两个服务的鉴权行为下任何结论。

### 7.5 在 tools/list 与 toolsearch 中的呈现

- 默认不进入 tools/list。`mcplist` 返回 `{mcp_id:"hub/aliyun", kind:"connector", run_on:"gateway", auth_state, hosts:[…]}`；固定到设备的为 `{mcp_id:"pc-main/fs", run_on:"device:pc-main", …}`。`hub/*` 在网关进程内直接调用，不经过任何 ingress 连接，`mcplist`、`toolsearch`、`tooluse` 对它们与设备上的 MCP 一视同仁。
- **稳定别名 `@<name>`**（嫁接自 B）：`Hub.mcp("@aliyun")` 解析到一个可用、`auth_state=ok` 的宿主。同一个 fingerprint 同时出现在网关和设备上（例如收编前的设备本地连接器）时，`mcplist` 只列一次并附上 `hosts`。宿主的优先顺序由 `gateway.connector_host_preference` 决定，默认 `["hub", 当前选中设备, 其余在线设备]`。
- `toolsearch` 把连接器工具和插件工具放在一起打分，结果附带 `kind` 和 `auth_state`；`needs_login` 的连接器以 0 分条目附在末尾，提示到哪里去登录。
- 上游发来 `notifications/tools/list_changed` 时立即刷新 catalog。
- 注解原样透传；上游没有提供注解的工具，一律按 `readOnlyHint:false` 处理，不替第三方声称只读。
- 所有客户端（ChatGPT、Claude、Codex、Claude Code）都只配置同一个网关 URL `https://<hub-domain>/mcp`，不需要为每个客户端单独配置。

---

## 8. R5：云端 Agent 邮箱

### 8.1 概念

- **设备**：即 `agent_id`。在线与否由 ingress 连接决定，附带 `device` 描述块。
- **地址（address）**：`<name>@<agent_id>`，例如 `claude-unity@pc-main`。`kind` 取值为 `claude | codex | gpt | human | other`。如果 `name` 在所有设备上唯一，可以只写裸名。
- **上下文句柄（handle，即 workspace_id）**：每次 `use_device` 或 `set_workspace` 都会生成一个，指向（地址，设备，workdir）。句柄持久化存储，24 小时滑动 TTL（gateway.py:94 的语义不变），**网关重启后仍然有效**。
- **群组**：`@all`、`@device:<agent_id>`、`@kind:<k>`、`@team:<name>`（团队成员表）。
- **human**：特殊地址 `me`（kind 为 human，代表 owner）。发给它的邮件进入 agent-nexus 自己的**收件箱**（本机控制台、桌面端、网关网页收件箱/PWA），并对所有在线、且具备 `notify` 能力的设备弹 toast，点击跳到对应线程（决策 D11，§8.12）。owner 在收件箱里以 `me` 的身份回复，回复按普通邮件投递并唤醒收件人。不做企业微信或电子邮件桥接。
- **显示**：地址展示为 `<name>@<display_name>`（决策 D6，§5.5），存储和输入仍以 `<name>@<agent_id>` 为准，两种写法都接受。

### 8.2 身份绑定（在 `use_device` / `set_workspace` 时完成）

- 新增的可选参数：`session_name`、`kind`、`resume_id`（Claude session uuid / Codex thread id；也可以传 `"auto"`）、`companion_route`（chatx 书签 id；也可以传 `"auto"`，此时按 workdir 匹配 chatx 的 `GET /routes`）、`wake`（`auto` 或 `never`）。
- 同一个地址重新绑定时（kind 相同），更新 resume_id 等字段，旧句柄标记为 `superseded_by`，未读邮件全部保留。这样会话重启、压缩上下文或被唤醒之后，地址都不会变（嫁接自 C）。如果 kind 不同，返回 `name_taken` 并给出建议名。
- `kind` 没有传时，按 `get_access_token().client_id` 对应的 DCR `client_name` 推断，推断不出就记为 `other`。
- **会话名分三层自动得到**（`addresses.name_source` 记录来历：`explicit` 显式传入、`auto` 自动生成；迁移 7 之前的行保持 NULL，其中 `anon-…` 行维持旧行为直到按保留策略老化删除，其余 NULL 行按显式对待）：
  1. **自动稳定名（网关）**：没有传 `session_name` 时不再生成 `anon-<handle>`，而是 `<kind>-<workdir 目录名>`，例如 `claude-agent-nexus@pc-main`。kind 部分取 `claude|codex|gpt`；其他客户端取 DCR `client_name` 的 slug（≤20 字符），没有就用 `agent`。目录名取 workdir 最后一段（`/` 和 `\` 都算分隔符，因为设备路径可能是 Windows 路径），转小写，只留 `[a-z0-9._-]`，截断到整个名字留得下 `-NN` 后缀（≤64 字符）；没有 workdir 时就是 `<kind>`。**稳定性**：同一个（设备，OAuth client，规范化 workdir，kind）重连时拿回同一个地址，邮件不丢。候选依次是 `base`、`base-2` … `base-99`：不存在就新建；是同一个键的 `auto` 行、且持有它的句柄已空闲（该句柄最近一次使用早于 `idle_after_s`，或已过期/被取代，或地址已 `ended`）就复用；持有者还活跃（或有唤醒进程在跑）就看下一个。活跃度看的是**句柄**的使用时间而不是地址的 `last_seen_at`：hook 上报会刷新地址，但不能把正在重连的会话挤到 `-2`。调用方的上一个句柄已知（见第 3 层）且它仍属于这个自动地址的**当前持有对话**（没有被标记 `displaced`）时，优先复用那个。同一个对话自己的重新绑定（先 `use_device`、再 `set_workspace`，每次都会发一个新句柄）只把旧句柄记为 `superseded_by`，旧句柄**照样有效**：拿它收发邮件、再绑定或改名都还是这个地址，不会分叉成 `-2`（工具说明要求 agent 保留并复用 `workspace_id`，提示里也嵌着当时的句柄）。只有被别的对话接管时，旧句柄才标记 `handles.displaced=1`（迁移 8）；这样的旧句柄不算“上一个句柄”，既不能抢回也不能改名。**接管**：地址交给一个不是上一个持有者的新句柄时（另一个对话复用了空闲地址），清掉 `resume_id`、`resume_source`、`title`（除非这次绑定自己带了 resume id），免得唤醒续上前一个对话；这个对话的 hook 在下一次提问时会重新上报；该地址上原有的句柄（包括前一个对话自己早先被取代的句柄）全部标记 `displaced`。显式 `session_name` 认领一个空闲的自动地址（见下文“显式名不能抢自动地址”）同样算接管。被接管（`displaced`）的句柄**不再有邮箱身份**：`address_for_handle` 返回空，邮件工具报错“这个 workspace_id 已不再持有 X，请重新调用 set_workspace/use_device”，未读提醒也不再走 client 兜底（否则会读到、标记已读或冒用另一个对话的邮件）；显式地址上的被取代句柄照旧可用（同名就是同一个会话）。被接管的对话**永远拿不回**那个地址：它带着旧句柄重新绑定时跳过该地址（哪怕接管者此时已空闲），用 `session_name` 打那个名字认领也返回 `name_taken`——那里的邮件已经是接管者的。带着自己仍有效的早先句柄重新绑定的对话是**运行中的对话**，不是重启：它只复用没有任何有效句柄（都已过期、被取代或地址已 `ended`）的空闲自动地址；接管一个空闲持有者的地址（连同未读邮件）只留给不带上一个句柄的新绑定（重启的会话，第 1 层正是为它而设）。`mail_wait` 或阻塞的 `ask_user` 进行中的句柄算作**在用**：等待期间不会被判为空闲、不会被接管，presence 显示 `active`（邮件直接到达等待中的调用，不去唤醒）；`mail_wait` 每次返回前再按句柄核对身份，等待中途地址被接管就报错，不把接管者的邮件交出去。同一个对话带着显式（或迁移 7 之前的旧显式）地址上的句柄、不传 `session_name` 重新绑定时，只要同一设备、同一目录（或未知）、同一 kind，就**保留那个名字**，不会分叉成新的自动地址；带着旧 `anon-…` 句柄重新绑定时，那个地址的邮件并入新的自动地址（传了 `session_name` 时随改名一起过去）。**分叉收尾**：每次自动绑定时，同一个（设备，client，目录，kind）下其他没有任何有效句柄（未过期且未被取代）的自动行记为 `ended`：快速重启留下的 `-2` 不再进 `@all`、不再让 hook 匹配有歧义；邮件保留（收件箱照常列出），之后同键的绑定仍可重新启用它。显式会话、旧的 NULL 行、别的 client 或别的目录的地址永远不会被拿来用；保留名（`me`、`anon-*`、`device-ask`）跳过。自动地址是真正的会话：进 `@all`、`@device`、`@kind`，出现在 `mail_who`，hook 能匹配；`wake_policy` 默认 `auto`，但 claude/codex 唤醒**必须有 resume id**（只有 workdir 时 `--continue` 会续上这个目录里“最后一个”会话，可能是别的对话），没有就只在下次调用时提醒。这个检查在派发时（含探测之后）再做一次：接管清掉 resume id 后，接管前已排队（或等设备、冷却中）的唤醒任务记为 `skipped`（reason `no route`），不会以 `--continue` 加接管者的句柄运行。已知局限：同一台机器上所有 Claude Code 会话共用一个 DCR client，同一目录并发的两个会话分到 `base` 和 `base-2`，谁拿到哪个取决于先后，重连后邮件可能落到另一个对话；需要确定身份时请显式传 `session_name`。**显式名不能抢自动地址**：`session_name` 恰好等于一个自动地址、而调用方不是它的当前持有者时，只有“第 1 层本来就会交出去”的情况才允许（同一 OAuth client、同一目录、持有者已空闲），否则返回 `name_taken` 和建议名——自动名是可预测的，不能让别的 client 打一个名字就把别人的邮件接走。认领同样清掉 `resume_id`、`resume_source`、`title`（改名合并进去时目标拿到的是认领者的 resume id），否则唤醒会续上前一个对话。所有检查（是否可认领、kind 是否一致、改名目标的 kind）都在第一次写入之前做完，写入在一个事务里：被拒绝的绑定什么都不改，不会先把空闲持有者的句柄标记成 `displaced`。
  2. **hook 上报身份和标题（设备 → 网关）**：见 §8.3。`presence_report` 也匹配自动地址（永远不匹配旧 `anon-%`），同一目录多个候选时先去掉没有任何有效句柄的自动行（那不可能是正在上报的会话），剩下多个时照旧只认已持有该 id 的那个。已知局限：快速重启后的 `-2` 在其句柄过期（24 小时）或被收尾之前仍算候选，这段时间里这个目录的 hook 匹配可能落空（标题、resume id 暂不更新；不会匹配错）。可选 `title`（会话的可读标题）清洗后（去掉控制/格式字符，合并空白，最多 80 字符）存进 `addresses.title`，出现在 `address_view`、`mail_who` 和收件箱。`title_source=prompt`（由首个提问推出的标题）只填补空标题；客户端自己的标题总是覆盖；同一地址换了一个新的 session id 时先清掉旧标题。
  3. **agent 改名与提示**：`use_device`/`set_workspace` 新增可选参数 `workspace_id`（调用方已持有的句柄；没传时取这个 MCP 会话之前选中的句柄，且必须是同一 OAuth client 的有效句柄——不会仅凭 client 和目录去猜）。如果这个句柄绑定的是同一设备上的 `auto` 地址，而这次带了 `session_name`，就在一个事务里把它**改名**为显式地址：`addresses`（主键、name、`name_source=explicit`，kind 取新传的 kind）、`deliveries.to_addr`、`messages.from_addr` 与 `to_expr` 里的原地址、`asks.from_addr`、`handles.address`、`wake_jobs.address`、`events.address` 全部跟着改；`@team` 成员表和 `messages.to_expr` 里的每一项先按收件人规则解析（`name@设备显示名`、`name@agent_id`、唯一的裸名都算），解析到原地址的才改写：带设备部分的保留原来的设备写法（`claude-x@pc-main` → `reviewer@pc-main`），裸名改成完整的新地址（以免将来指向别的设备上的同名会话），解析到别处的不动。`handles.address` 搬走所有没被标记 `displaced` 的句柄（持有对话自己的旧句柄一起跟过去，拿最早的 `workspace_id` 也能读到改名后的邮件）；被接管的旧句柄留在原地址字符串上，没有身份。内存里的提醒缓存一并清掉，记一条 `address_renamed` 事件。**目标地址已存在时**：kind 相同则**合并**进去——所有投递（已读未读都搬，同一封信两边都有时保留目标那一行）、发出的信、提问、句柄、唤醒任务和历史都搬过去；两边都有活跃唤醒任务时，搬过去的那个结束为 `skipped`（reason `renamed`），保证每个地址只有一个活跃任务；目标保留自己的设置，只补上它缺的 resume id、标题、workdir；然后删掉自动行。kind 不同则返回 `name_taken`（附建议名），**什么都不改**，邮件留在原地址。没有可用的上一个句柄时不改名：新显式地址照常建立，旧自动地址带着邮件留着直到老化。自动命名的会话用 `set_workspace` 换了 workdir 且没带名字时，按新 workdir 重新推导（邮件不搬）。**提示**：自动命名的句柄在第一次拿到结果时（每个句柄一次，进程重启后最多再一次）多一行文本，说明当前地址，并说可以给 `set_workspace`/`use_device` 传 `session_name`（带上 `workspace_id`）换一个好记的名字；这一行放在未读提醒之前，未读提醒仍是最后一个文本块。
- 句柄在迁移前就存在、第一次被邮箱用到时（`address_for_handle` 的补绑），仍按旧规则得到 `anon-<handle>` 地址。
- 返回值新增 `address`、`mail:{unread}`、`hint`（“每次调用都请传 workspace_id；你的邮箱地址是 …”）。

### 8.3 resume id 的三种来源（优先级从高到低）

1. **Hook 上报**：`anx integrate claude` 在 `settings.json`（`$CLAUDE_CONFIG_DIR` 或 `~/.claude`）的 `hooks.SessionStart` 和 `hooks.UserPromptSubmit` 各加一个命令 hook：`<anx 的绝对路径> --root <root> hook claude --event <e>`，`timeout: 5`，`async: true`（Claude 不等它）。命令用正斜杠、不需要时不加引号，Git Bash 和 PowerShell 都能直接运行。hook 从 stdin 读 JSON（`session_id`、`transcript_path`、`cwd`、`hook_event_name`；SessionStart 另有 `source`，UserPromptSubmit 另有 `prompt`；有自定义标题时两者都带 `session_title`），POST 到本机 manager 的 `/api/agents/presence`，manager 再通过 `hub_call presence_report` 上报。`anx integrate codex` 设置 `config.toml`（`$CODEX_HOME` 或 `~/.codex`）的顶层 `notify = ["<anx>", "--root", "<root>", "hook", "codex"]`：Codex 在每个 turn 结束时把 JSON 作为最后一个参数传入（`type=agent-turn-complete`、`thread-id`、`turn-id`、`cwd`、`input-messages`、`last-assistant-message`）。Codex 只能有一个 notify 程序，**已有别的 notify 时拒绝覆盖**并报告（退出码 1）；这时可以用 `anx integrate codex --hooks`，写 Codex 新的 `hooks.json`（与 Claude 同构的 SessionStart/UserPromptSubmit，stdin 为 snake_case JSON），但 Codex 要在界面里信任一次之后才会运行它；这些条目同样带 `async: true`（Codex hooks 支持这个可选字段），Codex 不必每次提问都等它。网关按（设备，kind，cwd）匹配地址，更新 resume_id、presence 和标题（§8.2 第 2 层），并记录 `resume_source=hook`。
   - **标题**：Claude 优先用 stdin 的 `session_title`，其次是 transcript（jsonl）里最后一条 `custom-title.customTitle`、`ai-title.aiTitle`、`agent-name.agentName`；Codex 用 `session_index.jsonl`（`{id, thread_name, updated_at}`，只追加，同一 id 取最后一行）里该 thread 的 `thread_name`。都没有时退回到首个提问的第一行（`/…` 开头的斜杠命令、`<…>` 开头的命令/注入内容不算），标成 `title_source=prompt`。文件小于 4 MB 全读，否则只读头尾各 1 MB。标题会发到网关（最多 80 字符），内容来自用户的会话标题或提问。
   - **hook 绝不影响客户端**：stdout 不输出任何内容（Claude 会把 SessionStart/UserPromptSubmit 的 stdout 注入对话）；任何错误都吞掉、退出码永远是 0（UserPromptSubmit 上的退出码 2 会拦下用户的提问，所以参数解析错误也静默返回 0）；stdin 在线程里读、最多等 1.5 秒；整个 hook 最多 4 秒，超时直接 `os._exit(0)`。
   - **`anx integrate claude|codex [--dry-run] [--remove] [--hooks]`**：幂等（第二次运行不改任何东西）；保留用户文件里所有其他内容；写之前把原文件复制成 `<file>.anx-backup-<YYYYmmdd-HHMMSS>`；`--dry-run` 只打印将要做的改动；`--remove` 只删我们自己的条目（按命令里的 `hook claude|codex` 和 anx/agent_nexus 识别），删空的组和事件；旧版本留下的我们的条目会就地更新。改 `config.toml` 时把 `notify`（连同一行注释和一个空行）插在**文件最开头**：那里一定是顶层，不会被多行字符串里以 `[` 开头的行骗到；更新或删除时逐个试每一行 `notify = …`，由 TOML 解析结果决定哪一行才是真正的顶层键。写入前用 `tomllib` 校验：除 `notify` 外解析结果必须和原来完全一样，否则放弃（提示“无法在不改动其他设置的情况下放置 notify，请手动添加”）。读写都保留原有的换行符（CRLF 保持 CRLF）和开头的 UTF-8 BOM（有 BOM 的文件写回时 BOM 仍在最前面，`notify` 块插在它后面），所以 `config.toml` 的 `--remove` 能逐字节还原。`settings.json` / `hooks.json` 是**就地编辑**而不是重新序列化：只替换变动的那几段，新条目沿用文件自己的缩进、分隔符和换行（CRLF、4 空格、单行的紧凑写法都原样保留），写前确认结果解析后恰好等于计划的内容（否则才退回整体序列化），所以 add 之后 `--remove` 逐字节还原。`--remove` 后只剩空对象或空文本时**保留文件**（写成 `{}` 或空文本）：integrate 分不清文件是自己建的还是用户原有的，删掉用户的文件代价更大。因此“逐字节还原”只对原本就有内容的文件成立；原本不存在的文件 remove 后会留下一个空文件，原有的空 `"hooks": {}` 也可能被去掉。所有路径都跟随 `HOME`/`USERPROFILE`/`CLAUDE_CONFIG_DIR`/`CODEX_HOME`，测试一律用临时目录。
2. **`resume_id="auto"`**：网关调用设备上的 `agent_sessions(kind, workdir)` 反向 RPC（由 manager 直接实现）。claude 会话扫描 `~/.claude/projects/<编码后的 cwd>/*.jsonl`，codex 会话扫描 `~/.codex/sessions/**/rollout-*.jsonl` 中 cwd 匹配的文件，都取 mtime 最新的一个。返回 `{id, confidence, candidates}`，`resume_source=auto`。
3. **显式传入**：`resume_source=explicit`。

上面两种 hook 的格式已核实（Claude Code 官方 hooks 文档与本机插件的 hook 脚本；Codex 0.164 的 `notify` 与 hooks schema）。

### 8.4 数据模型（`/var/lib/agent-nexus/gateway.sqlite3`，WAL 模式，`store.py` 负责 schema 迁移）

```sql
CREATE TABLE schema_version(version INTEGER NOT NULL);
CREATE TABLE devices(
  agent_id TEXT PRIMARY KEY, features TEXT, device_json TEXT,
  hostname TEXT, alias TEXT,                -- 决策 D6：display_name = alias or hostname or agent_id
  enrolled_via TEXT,                        -- legacy_env|invite|private_profile
  online INTEGER NOT NULL DEFAULT 0, last_connected_at REAL, last_seen_at REAL);
CREATE TABLE device_tokens(                 -- 决策 D3：邀请码入网换得的每设备凭据（§11.5）
  agent_id TEXT NOT NULL REFERENCES devices(agent_id), token_sha256 TEXT NOT NULL,
  created_at REAL NOT NULL, last_used_at REAL, revoked_at REAL, revoked_reason TEXT,
  PRIMARY KEY(agent_id, token_sha256));
CREATE TABLE invites(
  id TEXT PRIMARY KEY, secret_sha256 TEXT NOT NULL, label TEXT, suggested_agent_id TEXT,
  created_at REAL NOT NULL, expires_at REAL NOT NULL,
  used_at REAL, used_by_agent_id TEXT, revoked_at REAL);
CREATE TABLE connectors(                    -- 决策 D10：云端单一注册表（§7.1）
  name TEXT PRIMARY KEY, run_on TEXT NOT NULL, spec_json TEXT NOT NULL,   -- spec 里只有 {secret:…} 引用，没有值
  source TEXT NOT NULL DEFAULT 'registry',  -- registry|device-local
  auth_state TEXT, last_error TEXT, updated_at REAL NOT NULL, updated_by TEXT);
CREATE TABLE addresses(
  address TEXT PRIMARY KEY,                 -- "<name>@<agent_id>"
  name TEXT NOT NULL, agent_id TEXT NOT NULL, kind TEXT NOT NULL,
  workdir TEXT, resume_id TEXT, resume_source TEXT, resume_confidence REAL,
  companion_route TEXT, wake_policy TEXT NOT NULL DEFAULT 'auto',
  wake_permission TEXT,                     -- 决策 D2：bypass|full-access|inherit；NULL = 用 mailbox.wake.permission_default（bypass）
  oauth_client_id TEXT, last_seen_at REAL, last_handle TEXT,
  created_at REAL NOT NULL, ended_at REAL, meta TEXT,
  name_source TEXT,                         -- 迁移 7（§8.2）：explicit|auto；更早的行为 NULL
  title TEXT);                              -- 迁移 7：hook 上报的会话标题（≤80 字符）
CREATE INDEX addresses_name ON addresses(name);
CREATE INDEX addresses_auto ON addresses(agent_id, name_source, oauth_client_id);
CREATE TABLE handles(                       -- 取代 gateway.py:86 的内存 dict；内存层只做缓存
  handle TEXT PRIMARY KEY, address TEXT REFERENCES addresses(address),
  agent_id TEXT NOT NULL, workspace TEXT NOT NULL, client_id TEXT,
  created_at REAL NOT NULL, expires_at REAL NOT NULL, superseded_by TEXT,
  displaced INTEGER NOT NULL DEFAULT 0);    -- 迁移 8（§8.2）：1 = 别的对话接管了这个自动地址；升级时把 schema 7 留下的接管受害者（自动地址上、被取代且不是当前持有者的句柄）补标为 1
CREATE TABLE groups(name TEXT PRIMARY KEY, members_json TEXT NOT NULL);
CREATE TABLE messages(
  id TEXT PRIMARY KEY,                      -- "m_" + ULID（可按时间排序）
  thread_id TEXT NOT NULL, reply_to TEXT, from_addr TEXT NOT NULL, to_expr TEXT NOT NULL,
  subject TEXT, body TEXT NOT NULL,         -- body ≤ limits.max_body_bytes（默认 64 KiB）
  kind TEXT NOT NULL DEFAULT 'message',     -- message|task|result|system|question|answer
  priority TEXT NOT NULL DEFAULT 'normal',  -- normal|urgent
  hop INTEGER NOT NULL DEFAULT 0, attachments_json TEXT, created_at REAL NOT NULL);
CREATE INDEX messages_thread ON messages(thread_id, created_at);
CREATE TABLE deliveries(                    -- 每个收件人一行，群组在发送时展开
  message_id TEXT NOT NULL REFERENCES messages(id), to_addr TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'unread',     -- unread|read|archived|deleted|expired|recalled（archived/deleted 只用于 me，§8.12）
  noticed_count INTEGER NOT NULL DEFAULT 0, first_noticed_at REAL, read_at REAL,
  woken_at REAL,                            -- 第一次因这封邮件派发唤醒的时间（发件人状态 woken）
  escalation_level INTEGER NOT NULL DEFAULT 0,   -- 0 无，1 已再唤醒，2 已转告 owner，3 已过期（§8.11）
  expired_at REAL, recalled_at REAL,
  PRIMARY KEY(message_id, to_addr));
CREATE INDEX deliveries_unread ON deliveries(to_addr, state);
CREATE TABLE asks(                          -- 决策 D11：ask_user 与并入的 request_user_input（§8.12）
  id TEXT PRIMARY KEY,                      -- "q_" + ULID
  from_addr TEXT NOT NULL, message_id TEXT REFERENCES messages(id),   -- 发给 me 的 question 邮件
  question TEXT NOT NULL, options_json TEXT NOT NULL, recommended TEXT, context TEXT,
  allow_other INTEGER NOT NULL DEFAULT 1, blocking INTEGER NOT NULL DEFAULT 0,
  origin TEXT NOT NULL DEFAULT 'ask_user',  -- ask_user|request_user_input
  state TEXT NOT NULL DEFAULT 'open',       -- open|answered|cancelled|expired
  answer_json TEXT, answered_via TEXT,      -- inbox|toast|pwa|cli
  answered_at REAL, created_at REAL NOT NULL, expires_at REAL);
CREATE TABLE wake_jobs(
  id TEXT PRIMARY KEY, address TEXT NOT NULL, agent_id TEXT NOT NULL, adapter TEXT NOT NULL,
  state TEXT NOT NULL,   -- queued|waiting_device|probing|dispatched|running|acked|done|skipped_active|unsupported|failed|expired
  message_ids TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL,
  dispatched_at REAL, started_at REAL, finished_at REAL, exit_code INTEGER, pid INTEGER,
  last_error TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL);
CREATE UNIQUE INDEX wake_one_active ON wake_jobs(address)
  WHERE state IN ('queued','waiting_device','probing','dispatched','running');
CREATE TABLE events(id INTEGER PRIMARY KEY, at REAL, type TEXT, address TEXT, agent_id TEXT, data_json TEXT);
CREATE TABLE counters(name TEXT PRIMARY KEY, value INTEGER NOT NULL);   -- 例如 notice_missed、notice_fallback_used
```

- **项目的表**（docs/projects.md §2.2）也在 gateway.sqlite3 里：`projects`、`project_dirs`、`project_members`、`project_messages`、
  `project_deliveries`、`project_device_todo`、`project_docs`、`project_doc_revs` 和 FTS5 表 `project_fts`（trigram；不支持时退化为
  LIKE）。它们由 `agent_nexus/projects/store.py` 用不编号的 `CREATE TABLE IF NOT EXISTS` 在第一次用到时建立，`schema_version` 不变，
  旧网关回滚时只是忽略它们；不用外键，删除项目在一个事务里显式删子行。保留（过期投递、消息和修订的上限）跑在网关现有的保留循环里。
- 附件：只存小段文本（≤64 KiB，与 body 合计计算），或者存引用（`media_url`、`{mcp_id, tool, arguments}`），**数据库里不存二进制**。
- **保留策略**（`retention.py`，每天跑一次；决策 D9）：已读邮件保留 `read_days`（默认 90 天）；未读邮件不再永久保留，由 §8.11 的升级流程在 30 天时归档为 `expired`，`expired` 和 `recalled` 的投递记录再按 `read_days` 清理；已结束的 asks 跟随其邮件清理；`events` 保留 30 天；`done/failed/expired` 状态的 wake_jobs 保留 14 天；过期句柄每天清理。每周执行一次 `VACUUM`（WAL checkpoint 之后）。估算：每天 1000 封 2 KB 的邮件，一年约 0.7 GB，所以设一个告警阈值 `retention.warn_db_mb: 1024`，在 `/healthz` 的 detail 里体现。
- systemd 加 `ReadWritePaths=/var/lib/agent-nexus`（对应 deploy_cloud_host.sh:89-95 的写法）。`upgrade.py` 在备份 `oauth.sqlite3` 的同一处（upgrade_cloud_release.py:20-23）用 `.backup` 备份这个库。
- 网关仍然是单进程，store 用一把 asyncio 写锁，读写放在 `asyncio.to_thread` 里执行。

### 8.5 工具签名（网关原生工具，加入 RESERVED_TOOLS；schema 见 `schemas/mail-tools.v1.json`）

```python
mail_send(workspace_id: str | None, to: str | list[str], body: str, subject: str = "",
          thread_id: str | None = None, reply_to: str | None = None,
          kind: Literal["message","task","result"] = "message",
          priority: Literal["normal","urgent"] = "normal",
          wake: Literal["auto","always","never"] = "auto",
          attachments: list[dict] | None = None) -> dict
# -> {"message_id","thread_id",
#     "deliveries":[{"to","presence","action":"noticed_on_next_call|wake_queued|wake_waiting_device|wake_unsupported|none"}],
#     "unknown_recipients":[...]}
# workspace_id 省略时，发件人记为 anon/system

mail_inbox(workspace_id: str, unread_only: bool = True, thread_id: str | None = None,
           limit: int = 20, before: str | None = None) -> dict
# -> {"me","unread","messages":[{"id","thread_id","from","from_kind","subject","snippet","priority","kind","created_at","state"}],"next_before"}

mail_read(workspace_id: str, message_id: str | None = None, thread_id: str | None = None,
          mark_read: bool = True) -> dict
# message_id 省略时读最早一封未读 -> {"messages":[...全文+附件...],"thread_id","participants","unread_remaining"}

mail_wait(workspace_id: str, timeout_s: int = 50, thread_id: str | None = None) -> dict
# 长轮询，最长不超过 min(timeout_s, rpc_timeout-10)；返回格式同 mail_inbox

mail_who(workspace_id: str | None = None, agent_id: str | None = None, kind: str | None = None,
         include_ended: bool = False) -> dict
# -> {"me", "devices":[{agent_id, online, form, capabilities, agent_runtimes, features}],
#     "addresses":[{address, kind, agent_id, presence, last_seen_s_ago, wakeable, wake_adapter,
#                   resume_source, unread, last_wake:{state, at}}]}

mail_bye(workspace_id: str) -> dict    # 结束会话：之后不再唤醒，邮件保留

# 决策 D9：发件人查询状态与撤回
mail_status(workspace_id: str | None, message_id: str) -> dict
# -> {"message_id","thread_id","recipients":[{"to","to_display","status":"delivered|woken|read|expired|recalled",
#     "read_at","woken_at","escalation_level","wake":{state, at}}]}
# status 的推导：recalled > expired > read > woken（woken_at 非空）> delivered
mail_recall(workspace_id: str, message_id: str, to: str | list[str] | None = None) -> dict
# 只有发件人本人能撤回；只撤回仍为 unread 的投递，已读的原样返回 not_recalled
# 撤回后取消该收件人尚未派发的 wake job 中对应的 message_id（job 变空则 skipped）
# -> {"recalled":[...],"not_recalled":[{"to","reason":"already_read|expired|not_sender"}]}

# 决策 D11：向 owner 提问（§8.12）
ask_user(workspace_id: str | None, question: str, options: list[str] | None = None,
         recommended: str | None = None, context: str = "", blocking: bool = True,
         timeout_s: int = 50) -> dict
# -> blocking=True（默认）：在 min(timeout_s, 客户端等待上限) 内等到答案就直接返回
#                    {"ask_id","state":"answered","answer":{"choice"|"text","via"}}；
#                    等不到则返回 {"state":"open","owner_present":true|false|null,"message":…}，答案仍会以邮件送达
# -> blocking=False：{"ask_id","message_id","state":"open"}，答案稍后以 kind=answer 的邮件送达并唤醒提问者

# 把设备上的一个文件发给 owner 看（截图、报告、生成的文件）
send_file(path: str, workspace_id: str, caption: str = "", to: str | list[str] = "me") -> dict
# 文件在 workspace_id 所在的设备上；网关经同一条设备调用路径（gateway.call → 设备的 file_stat）核对它：
# 不存在、是目录（"is a directory"，请先打包或逐个发送）、不是普通文件都拒绝；设备离线时报错（"offline"），什么都不发。
# 大小不限：邮件里只是一个引用，字节不经过邮箱。然后给 to 发一封 kind=file 的邮件：
#   subject "文件：<文件名>"，body = caption，
#   attachments [{"type":"file","device_id":<设备 agent id>,"path":<file_stat 给出的绝对路径>,
#                 "name":<文件名>,"size":<字节，file_stat 没给出时为 null>,"mime":<按扩展名，未知为 application/octet-stream>}]
# -> mail_send 的结果加上 "file"（上面的附件）和 "message"（说明文件留在设备上、主人从设备预览或下载，不要再贴内容或发邮件）
```

注解：`mail_inbox`、`mail_read`、`mail_wait`、`mail_who`、`mail_status` 用 `ROUTING_READ_ONLY`（gateway.py:25）；`mail_send`、`mail_bye`、`ask_user`、`send_file` 设 `read_only_hint=False, destructive_hint=False, open_world_hint=True`；`mail_recall` 设 `read_only_hint=False, destructive_hint=True`（撤回不可恢复）。中文 title 加到 `tests/test_gateway_annotations.py`。

presence：设备不在 `hub.peers` 里为 `offline`；有正在运行的唤醒任务为 `busy`；`now - last_seen_at < idle_after_s`（默认 120 秒，决策 D8），或者 hook 在这段时间内上报过 prompt，为 `active`；调用过 `mail_bye` 的为 `ended`；其余为 `idle`。`last_seen_at` 由中间件在每次带身份的调用中更新，不需要额外心跳。

### 8.6 未读提醒：`MailNoticeMiddleware`（每个结果末尾都附加，包括错误）

在 `Gateway.build()` 末尾、`return server`（gateway.py:213）之前调用 `server.add_middleware(MailNoticeMiddleware(store, cfg))`。

```python
class MailNoticeMiddleware(Middleware):
    async def on_call_tool(self, context, call_next):
        args = context.message.arguments or {}
        addr = await self.store.address_for_handle(args.get("workspace_id"))
        raised = None
        try:
            result = await call_next(context)
        except asyncio.CancelledError:
            raise
        except (ToolError, FastMCPError, RoutingError) as exc:   # 原生工具的错误以异常形式到达
            raised = exc
            result = ToolResult(content=[TextContent(type="text", text=str(exc))])
        if context.message.name in ("set_workspace", "use_device") and raised is None:
            addr = addr or await self.store.address_for_handle((result.structured_content or {}).get("workspace_id"))
        if addr is None:
            addr = await self.store.fallback_address(get_access_token())   # 见下文“身份回退”
        if addr is not None:
            await self.store.touch(addr)          # 更新 presence，并确认已发出的唤醒（§8.7）
            notice = await self.store.notice_for(addr)
            if notice:
                result.content = [*result.content, TextContent(type="text", text=notice.text)]
                result.meta = {**(result.meta or {}), "agent-nexus/mail": notice.meta}
                if self.cfg.structured_allows(context, result):
                    result.structured_content = {**result.structured_content, "_mail": notice.meta}
        else:
            await self.store.bump("notice_missed")
        if raised is not None:
            return ToolResult(content=result.content, meta=result.meta, is_error=True)
        return result   # 代理工具的 ToolFailure 已经是 is_error 的返回值（mcpkit/tools.py:68-69），原样保留 is_error
```

- **两种失败形态都要覆盖**：原生工具抛出的 `RoutingError`/`ToolError`，以及直出设备工具通过 `ToolFailure` 返回的 `is_error` 结果（gateway.py:266-267 → mcpkit/tools.py:68）。
- **structuredContent**：工具没有 outputSchema，或者 outputSchema 不是 `additionalProperties:false` 时，才写入 `_mail`；否则只追加文本和 `_meta`，避免 schema 校验失败。网关原生工具都返回宽松的 dict，所以总能写入。配置 `notice.structured` 可选 `auto`、`always`、`never`。
- **身份回退**（评审 gap：无状态、没有带 workspace_id 的调用）：依次尝试 (1) 有状态会话的 ctx state `mcpm_workspace`（gateway.py:97）；(2) `notice.fallback="client_id"`（默认开启）：同一个 OAuth client_id 在最近 30 分钟内**恰好只有一个**活跃地址时用它，多于一个时不猜。都失败时计数器 `notice_missed` 加 1，命中回退时 `notice_fallback_used` 加 1。两个计数器都显示在 `mail_who` 和网关 `/healthz?detail=1` 里，用来评估漏提醒的比例。
- **提醒文本**（固定前缀，单段，≤600 字符，最多列 3 封，urgent 排在最前，不用 emoji）：

```
[agent-nexus 邮箱] claude-unity@pc-main 有 3 封未读：
- m_01JC8… 来自 codex-build@remote-1「构建失败日志」(urgent) 3 分钟前
- m_01JC9… 来自 gpt-main@pc-main「请 review PR」 1 分钟前
- 另有 1 封
用 mail_read(workspace_id="…", message_id="…") 阅读，mail_inbox 查看全部。
```

- **提问提醒**：提醒也覆盖调用方自己的提问。已有回答但还没读的 `kind=answer` 邮件本来就是未读之一，这一行改写成“- m_… 你的提问「…」已有回答：用 mail_read 查看 3 分钟前”（不重复计数）；还在等回答的提问（`asks.state=open`，按 `from_addr` 查一次）在“用 mail_read… 阅读”之后另加一行“另有 1 个提问「…」还在等主人回答；回答会作为邮件（kind=answer）送到，不用重复问。”；没有未读时提醒只有这一句（“[agent-nexus 邮箱] X 有 1 个提问「…」还在等主人回答；…”）。超过 `max_chars` 时截掉的是邮件条目，结尾的阅读说明和提问行总是保留。`on_change` 分开记未读邮件 id 和未答提问 id：有新的或变了的未读邮件（还有未读时）、或者未答提问的集合变了才提醒；读掉一封不相干的邮件、只剩同样的未答提问时不再重复那一行。
- `meta` 结构：`{"unread":3,"me":"…","latest":[{"id","from","subject","priority","at","kind"?}],"asks"?:{"open","open_ids","answered_unread"}}`；`kind` 只在回答邮件上出现（`"answer"`），`asks` 只在有未答提问或未读回答时出现。
- 重复策略：`notice.repeat="on_change"`（默认，只在上面说的集合变化时附加，见 §20）或 `"every"`（每个结果都附加）。`deliveries.noticed_count` 记录提示次数。
- **客户端实测**（评审 gap）：M6 验收时，在真实的 ChatGPT 和 Claude.ai 上各做一次：给自己发一封信，然后调用 `toolsearch`，让模型原样复述结果末尾的提醒。分别记录 content、structuredContent、`_meta` 三种通道哪个能被模型看到，写进 `docs/compat-clients.md`，并据此调整 `notice.structured` 的默认值。

### 8.7 唤醒路由与离线队列

**入队判定**（`mail_send` 展开收件人之后，对每个收件人 R）：

```
if R.kind == human                                                  → action = inbox（进收件箱 + 在线设备 toast，§8.12）
elif msg.wake == never                                              → action = noticed_on_next_call
elif msg.from == me 且 R 是 Agent 对话的 run（见下“Agent 对话”）  → chat job（R 正阻塞在 ask_user / mail_wait 里时 noticed_on_next_call）
elif R.wake_policy == never                                         → action = noticed_on_next_call
elif R.presence == active and msg.wake != always:
    msg 是 me 的回答（kind=answer）且 R 没有阻塞在调用里、
    且未超 max_wakes_per_hour                                       → 新建 job，next_at = R 变为 idle 的时刻（last_seen_at + idle_after_s）
    否则                                                             → noticed_on_next_call
elif R 没有路由（claude/codex 缺 resume_id 也缺 workdir；gpt 缺 companion_route）→ noticed_on_next_call
elif R 已有活跃 job → 把 message_id 追加进该 job 的 message_ids（合并）
else → 新建 job：设备在线时为 queued，否则为 waiting_device；next_at = now + debounce_s（默认 5 秒，用来合并连发的邮件）
```

**派发**（WakeDispatcher：在 app lifespan 中启动，每 2 秒扫描一次；`mail_send` 时、以及 `Hub.register`（federation.py:184）新增的 `on_device_online` 回调时立即触发）：

```
for job in due(state=queued, next_at<=now):
    if now > job.expires_at: expired; continue                       # 默认 24 小时
    peer = hub.peers.get(job.agent_id)
    if not peer: waiting_device; continue
    if "session_wake/1" not in peer.features:                        # 旧 agent
        if cfg.wake.fallback_exec: 通过 tool_call device|workspace/exec_command 执行命令模板（受设备 policy 约束）
        else: unsupported；返回给发件人的 deliveries 中说明; continue
    if adapter in (claude, codex) and "session_probe/1" in features and cfg.wake.probe_live:
        probe = await peer.call("session_probe", {kind, resume_id, workdir})   # 超时 10 秒
        if probe.live: skipped_active; continue                      # 不 fork 正在交互使用的会话；对方下次调用会看到提醒
    r = await peer.call("session_wake", {...})                       # 设备立即返回，不阻塞 Peer 的 180 秒槽位
    if r.accepted: dispatched（记录 dispatched_at、pid 或 event_id）
    else: attempts+1；next_at = now + backoff[attempts]（10s、30s、2m、10m、30m，上限 1h）；达到 max_attempts（默认 20）后 failed，并给发件人回一封 system 邮件
```

- **确认（ack）**：收件人在 `dispatched_at` 之后的下一次工具调用（中间件里的 `touch`）把 job 置为 `acked`。设备的 `hub_call wake_report{job_id, state, exit_code}` 把 job 置为 `done` 或 `failed`，并记录 exit_code。超过 `ack_timeout_s`（默认 600 秒）既没有 ack 也没有 report 时，回到 `queued` 重试，仍受 max_attempts 限制。
- **每个地址同一时刻只有一个活跃唤醒**（唯一索引保证），这是防止多个进程同时 `--resume` 同一会话最关键的一条。
- **运行期间到达的新邮件**：收到 `wake_report` 之后，如果该地址还有在 `started_at` 之后到达的未读邮件，再新建一个 job（debounce 10 秒）。
- **网关重启**：`dispatched` 和 `running` 状态的 job，如果超过 `run_timeout_s`，先调用 `session_probe` 核对状态，再决定置为 `done` 还是回到 `queued`；`probing` 回到 `queued`。重复唤醒的最坏后果只是多一次 resume。
- **离线排队**：`waiting_device` 状态的 job 在设备重连（`on_device_online`）后立即转为 `queued`。
- **回答（`ask_user` 的 kind=answer 邮件）一定送达**：`ask_user` 超时返回后，中间件的 `touch` 让提问者在 `idle_after_s`
  内仍算 active，而它多半随即结束了这一轮，“下一次调用”不会来。所以回答不因“最近调用过”被压下：只有提问者此刻**阻塞在
  调用里**（阻塞的 `ask_user` / `mail_wait`，`Mailbox.blocked`）才不唤醒——那个调用直接拿到回答；否则建 job，到它 idle 时
  派发。派发时（`_dispatch`）带回答的 job 若提问者又 active 了（还在干活，会在提醒里看到回答），推迟到它再 idle；它读了回答
  就跳过（`the answer was read`）——只看 job 自己的邮件：提问者 active 时别人发来、按规则只提醒不唤醒的邮件不借这个 job 唤醒它；
  回答之后合并进这个 job、仍未读的邮件，只在它此刻 idle 且未超 `max_wakes_per_hour` 时照常唤醒。`session_probe` 说会话正在用（终端里开着的交互会话）时，带回答的 job 不终结为
  `skipped_active`，而是隔 30 秒～10 分钟（job 年龄的一半）再探测，直到 `expire_s`；其他邮件仍按原规则 `skipped_active`。
  回答邮件只在提问者真正拿到时才标为已读：阻塞调用返回它、被唤醒的会话 mail_read、Agent 对话把它作为提示词取走
  （`agent_mail_take`），或设备轮询 `hub_call ask_get` 拿到 `answered`（API 模型的 run，§8.12 6a；`Mailbox.answer_taken`，
  于是对话的 chat job 取不到东西，不会再开重复的一轮）。
  作答的结果带 `reaches`，界面据此措辞、不乱许诺：`waiting`（提问者正阻塞着等，或是轮询的设备）、`chat`（对话里开新一轮）、
  `wake`（建了唤醒 job）、`offline`（设备上线后）、`next_call`（不会被唤醒，下次调用工具时才看到）。
- **Agent 对话的 run（docs/agent-chat.md §10）**：控制台的 run 由 `agent_handle` 绑定为 `wake_policy=never`（永远不另起一个
  无头进程去 `--resume` 同一会话），但 **me 发给它的邮件**（回答、回复）要接着那个对话进行：路由建一个 `adapter=chat` 的
  job，`agent_id` 是运行该对话的设备（句柄 meta 的 `requested_by`，即向网关要 `agent_handle` 的那台），派发时对它调用反向 RPC
  `agent_mail_notice {job_id, address, address_display, handles}`（设备声明 `agent_mail/1`；没有的旧客户端为 `unsupported`）。
  设备立即应答（`turn` / `queued` / `reopen`，或 `code: no_run` → job `skipped`，邮件留在邮箱），随后在**同一个 run** 里开新的
  一轮：run 空闲时马上；正忙时等这一轮结束（主人点了停止则等下一轮结束；结束后先给控制台自己的发送队列 2 秒）；run 已关闭时
  按会话记录重新打开该会话（上次的权限模式，`full` 以外；未知为 `ask`）。开轮之前设备 `hub_call agent_mail_take {job_ids}`：
  网关返回这些 job 里**仍未读**的 me 的邮件拼成的提示词（回答带上原问题），同时把它们标为已读、job 置为 `done`；都已读过
  （忙的那一轮里从提醒看到了）则返回 `prompt: null`，不开轮。只有发出 job 的那台设备取得到。chat job 只由 `agent_mail_take`、
  `wake_report` 或超时结束：对话 run 自己的工具调用**不**确认它（`ack` 跳过 `chat`），因为设备只在内存里排着它；`ack_timeout_s`
  内没被取走就重新 `agent_mail_notice`（不计入 `attempts`，直到 `expire_s`）——这一轮还在跑则设备仍排着（同一 job 只排一次），
  run 空闲（主人点过停止）则马上开轮，对话已关闭或管理进程重启过则重新打开会话。其他 agent 发给对话 run 的邮件
  不开新轮，仍由对话页的时间线和下一次调用的提醒呈现；所以给 agent 看的 `mail_who` 里对话 run 的 `wakeable` 为 false
  （`WakeRouter.wakeable(row)`；只有 `owner=True` 时——`ask_user` 超时措辞用的 `answer_wakes`——才算上对话这条路）。重开会话失败时设备 `wake_report {state: failed}`。

**唤醒提示词**（网关生成，所有适配器共用；句柄在此时续期，必要时生成新句柄）：

```
[agent-nexus] 你（{address}）有 {n} 封新邮件，最新一封来自 {from}：「{subject}」。
你的 workspace_id 是 {handle}（已续期）。请调用 mail_inbox(workspace_id="{handle}") 阅读并处理，
需要回复时用 mail_send(reply_to=…)。处理完可以结束本次运行。
```

**设备侧适配器**（`agent_nexus/link/wake/`，在 manager 进程内执行，**不经过 device 插件的 exec policy**，device 插件挂了 claude/codex 的唤醒照样可用）：

| 适配器 | 默认命令模板（`agent-nexus.json` 的 `wake.<kind>`，可以覆盖） | 说明 |
|---|---|---|
| `claude` | `["{claude}", "-p", "--resume", "{resume_id}", "--output-format", "json", "{permission_flags...}", "{prompt}"]`，cwd 为 `{workdir}` | `{claude}` 的查找顺序：配置的路径 → PATH → `%APPDATA%\npm\claude.cmd` → `~/.local/bin/claude`（本机 PATH 上没有 claude）。`permission_flags` 由地址的 `wake_permission` 决定，见下表 |
| `codex` | `["{codex}", "exec", "resume", "{resume_id}", "--json", "--skip-git-repo-check", "{permission_flags...}", "{prompt}"]`；没有 id 时用 `["{codex}", "exec", "resume", "--last", ...]` | 已在本机 codex-cli 0.164.0 上核实：`exec resume` 支持 `[SESSION_ID] [PROMPT]`、`--last`、`--json`、`--skip-git-repo-check`、`-c key=value` 和 `--dangerously-bypass-approvals-and-sandbox`。`permission_flags` 见下表 |
| `companion` | 调用 device 插件的内部端点 `POST /anx/companion-event {project_id, event_type:"mail_received", summary=prompt}` | 内部执行泛化后的 `WatchManager._emit`（watchers.py:477）：插入一行 `watch_events`（`watch_id='mail'`），再调用 `_deliver_event_id`（watchers.py:495），也就是 chatx `POST /event`。投递失败由现有的 `_retry_pending`（watchers.py:524）重试。chatx 会输入固定文本“处理本地事件 evt-…”，GPT 调用 `watch_event(evt)`，拿到的 summary 就是唤醒提示词，于是它会去调用 mail_inbox。**chatx 不需要改动**（决策 D12：chatx 保持独立应用；以后可以选择把它打包成可安装插件） |
| `notify` | 调用 device 插件的 `notify`（设备声明 `toast_actions/1` 时带按钮和点击跳转，§8.12） | 用于 human 收件人（`me`）和 `ask_user` |
| `push` | 占位 | 用于 lite 节点 |

**唤醒权限模式（决策 D2，按地址配置）**：网关在 `session_wake` 参数里下发 `permission: "bypass"|"full-access"|"inherit"`，取值顺序为 地址的 `wake_permission` → `mailbox.wake.permission_default`（默认 `bypass`）。设备侧把它翻译成命令行参数，翻译表可在 `agent-nexus.json` 的 `wake.permission_flags.<kind>.<mode>` 中覆盖：

| 模式 | claude | codex | 说明 |
|---|---|---|---|
| `bypass`（默认） | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` | 不弹任何确认，不加沙箱 |
| `full-access` | `--permission-mode bypassPermissions` | `-c sandbox_mode="danger-full-access" -c approval_policy="never"` | codex 用 danger-full-access 沙箱、不审批；claude 没有独立的沙箱概念，效果与 bypass 相同 |
| `inherit` | 不加参数 | 不加参数 | 沿用会话自己的权限配置（settings / config.toml / resume 时记录的模式）。如果该模式会弹确认，被唤醒的会话可能停在提示上，`anx wake doctor` 会对 inherit 地址给出警告 |

- 设置入口：收件箱和设备页里每个地址都有“唤醒权限”下拉框（网关 `PUT /api/addresses/{address}`，本机控制台经 `hub_call device_admin`）；CLI `anx mail address set <address> --wake-permission <mode>`。工具 schema 不新增这个参数，避免 agent 在调用中改写。
- codex `full-access` 的参数在 M7 用 `anx wake doctor` 在 codex-cli 0.164.0 上再核实一次，不对就改翻译表默认值。
- companion（gpt）地址没有权限模式，该字段忽略。

- 启动方式：Windows 上用 `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB`（与 supervisor.py:236 的做法一致），stdout 和 stderr 写到 `.anx/wake/<job>.log`，进程退出后由 manager 发送 `wake_report`。如果 manager 在进程运行期间重启，就通过 pid 文件接管：重启后轮询该 pid，退出后补发 report。
- 环境：继承 manager 的环境，并在前面补上 `%APPDATA%\npm` 和 `~/.local/bin`（autostart 启动的进程 PATH 可能不完整）。
- **会话活性探测 `session_probe`**（嫁接自 C）：(a) 有没有 claude/codex 进程的命令行里带着这个 resume_id；(b) 会话文件在 30 秒内是否被写过；(c) hook 在 `idle_after_s` 内是否上报过 prompt。三项任意一项为真就判为 live。这只是启发式判断，见风险 R1。

**锁屏、注销和 chatx 未运行**（评审 gap）：

| 情形 | 行为 |
|---|---|
| 用户已登录但锁屏 | manager 照常运行，claude/codex 唤醒不受影响。companion 依赖 WebView2 里的 JS 注入，属于尽力而为；UIA 类能力报告 `available:false` |
| 用户注销或机器未登录 | 自启动是 HKCU Run，只在登录后运行，所以 manager 不在，设备离线，job 进入 `waiting_device`，用户登录后自动投递。是否支持“不登录也运行”的计划任务模式，属于后续选项，0.2 不做 |
| chatx 未运行 | `companion_routes` 失败，`device` 描述块中 companion 为 `available:false`。gpt 地址的 job 保持 `queued` 并按退避重试，同时对该设备做一次 `notify`（“有发给 GPT 的邮件，请打开 GPT Companion”）。达到 max_attempts 后 failed |
| 远程桌面断开 | 和锁屏相同 |

**无人值守参数的验收**（评审 gap）：`anx wake doctor [--kind claude|codex|gpt]` 在设备上执行以下检查：解析可执行文件路径并打印版本；用一个临时会话（先新建一个 scratch 会话拿到 id）实际执行一次带完整无人值守参数的 resume，prompt 为“回复 OK 后结束”，断言 120 秒内退出码为 0，且过程中没有出现交互提示（stdin 设为 null，出现等待即判超时失败）；gpt 则投递一个测试事件到 chatx。每台设备在切换前都要跑一次，结果上报到 `mail_who` 的 `agent_runtimes`。

**M7 实现备注**（与正文的差异以此为准，后续里程碑可再调整）：
- 模块：网关侧 `agent_nexus/wake.py`（`WakeRouter`：入队判定、`wake_jobs`、派发、ack、`wake_report`、超时与重试）和 `agent_nexus/escalation.py`（§8.11）；设备侧 `agent_nexus/link/wake/`（`adapters.py` 命令模板与权限翻译表、`runner.py` 启动/监视/上报、`probe.py` 活性探测、`doctor.py`）。`wake_jobs` 是 `store.py` 的迁移 3，比 §8.4 多 `hop`、`permission`、`acked_at`、`reason`、`notified` 五列。
- 特性：设备声明 `session_wake/1`、`session_probe/1`；网关声明 `wake/1`，表示接受 `hub_call wake_report` 与 `presence_report`（设备只在看到 `wake/1` 时上报）。
- 入队判定：地址已有活跃 job 时**先合并**（即使收件人此刻 active）；claude/codex 的 job 在 `acked` 之后、收到 `wake_report` 之前仍占用该地址（新邮件合并进去，report 后按 `started_at` 之后的未读再建 job），这样长时间运行期间也不会出现第二个 `--resume` 进程。设备离线时为 `waiting_device`；设备在线但没有 `session_wake/1` 时当场记为 `unsupported`（`deliveries[].action = wake_unsupported`）。
- 没有进程可报告的适配器（companion、notify、`fallback_exec`）在 ack 时直接结束（`state=acked` 且 `finished_at` 非空）。ack 超时（`ack_timeout_s`）按退避回到 `queued`，同一个 job id 重派时设备若发现原进程仍在运行，只返回 `already_running`，不再启动第二个。`acked` 超过 `run_timeout_s` 仍无 report：能探测就先 `session_probe`，仍 live 则顺延，否则记 `done`（`reason` 说明）。
- 新增配置键：`mailbox.wake.rerun_debounce_s`（10，即 §8.7 “report 之后再唤醒”的 debounce）、`probe_timeout_s`（10）、`scan_interval_s`（2）；`max_wakes_per_hour`、`cooldown_s` 按“最近 1 小时 `wake_dispatched` 事件数”和“距上次唤醒的时间”实现。`retention.unread_days` 为数字时写入 `escalation.expire_after_days` 并给 warning。
- 设备侧配置：`agent-nexus.json` 的 `wake`（或 `cloud.wake`）：`executables.<kind>`（字符串或参数列表）、模板 `claude` / `claude_last` / `codex` / `codex_last`（没有 resume_id 时用 `_last`：claude `--continue`，codex `exec resume --last`）、`permission_flags.<kind>.<mode>`、`companion_endpoint`、`claude_home` / `codex_home`、`idle_after_s`、`probe_processes`。可执行文件是 `.cmd`/`.bat`（npm 的 `claude.cmd`）时，提示词压成一行并去掉 `%` 和 `"`，因为参数要经过 cmd.exe。workdir 在设备上不存在时拒绝唤醒（会话按目录存放，换目录 resume 找不到会话）。
- 进程：stdin 为 null，输出写 `.anx/wake/<job>.log`，状态写 `.anx/wake/<job>.json`；report 送达后删除 json（保留 log）。环境变量带 `ANX_WAKE_JOB`、`ANX_WAKE_ADDRESS`。
- companion：device 插件新增 `POST /anx/companion-event`（要求 `X-ANX: 1`），`project_id` 为 `auto` 或空时按 workdir 匹配 chatx 书签。chatx 没有收下事件时插件**不**用 `_retry_pending` 重试（attempts 记为 100），改由网关按退避重试，并对该设备只发一次“有发给 GPT 的邮件”提醒，避免同一封邮件被投递两次。
- hook：`anx hook claude|codex`（Claude 从 stdin 读 hook JSON，Codex `notify` 从最后一个参数读）→ 本机 `POST /api/agents/presence` → 记入 `session_probe` 的 hook 信号，并经 `hub_call presence_report` 按（设备，kind，cwd）更新地址的 resume_id（`resume_source=hook`）和 presence；同一目录有多个会话时只认已持有该 id 的那个，不猜；也匹配自动命名的地址，并带上会话标题（§8.2、§8.3）。`anx integrate claude|codex` 负责写入这些 hook（§8.3）。`--root` 指向一个不存在的目录时 hook 什么都不报（不会退回默认端口 8399，那里可能是另一套安装的 manager）。
- `anx wake doctor` 结果写到 `.anx/wake-doctor.json`，manager 把它并入 device 描述块的 `agent_runtimes.<kind>.wake_doctor`（`mail_who` 可见）；gpt 检查需要 `--endpoint` 或 `wake.companion_endpoint`（device 插件地址）。`anx mail address set <address> --wake-permission <mode>` 经本机控制台的 `/api/inbox/addresses/{address}`。
- 未读升级：同一次扫描里已逾期的多级会依次执行（先判过期，过期后不再做 1、2 级）；扫描在事件循环里同步执行（它会入队唤醒、发 toast）。
- 验收里“真机 `anx wake doctor` 对 claude、codex、gpt 各通过一次”以及 codex `full-access` 参数在 codex-cli 0.164.0 上的复核，需要 owner 在设备上实际运行，自动化测试只用假的 CLI 和假的 chatx。

### 8.8 防失控循环（可选开关，默认关闭）

`messages.hop` 等于父消息的 hop 加 1；被唤醒的会话在运行期间发出的邮件，继承所在 job 的最大 hop 加 1。开关 `limits.max_thread_hops`、`limits.max_wakes_per_hour`、`wake.cooldown_s` 默认都是 `null`。文档里说明：两个“收到就回复”的会话会互相唤醒、无限循环。`events` 表记录每次唤醒，控制台邮箱页显示“最近 1 小时唤醒次数”。

### 8.9 跨设备协作示例（验收场景）

1. **GPT 规划，Codex 在另一台机器上执行**：`gpt-main@pc-main` 调用 `mail_who`，看到 `codex-build@remote-1` 处于 idle 且可唤醒，于是发一封 `kind=task` 的邮件。网关在 remote-1 上执行 `codex exec resume …`。codex 读信、构建，然后用 `mail_send(reply_to=…, kind=result)` 回复。gpt-main 也处于 idle，于是走 companion 唤醒，本机 chatx 把 GPT 引导到 `mail_read`。
2. **同一台 PC 上的两个 Claude**：收件方正处于 active，不唤醒，提醒会出现在它下一次工具调用的结果末尾。
3. **发给 human**：`mail_send(to="me")` 进入收件箱，并在所有在线设备上弹出 toast；owner 在收件箱里回复，回复唤醒发件的会话。
4. **agent 提问**：`claude-unity@pc-main` 调用 `ask_user(question="用哪个分支发版？", options=["main","release/0.2"], recommended="release/0.2")`，然后结束本次运行。owner 在手机 PWA 或 toast 上点“release/0.2”，答案以 `kind=answer` 的邮件回到 `claude-unity@pc-main` 并唤醒它。

### 8.10 配置开关（`gateway.json` 的 `mailbox`；默认一律不加限制）

```json
"mailbox": {
  "enabled": true, "db": "/var/lib/agent-nexus/gateway.sqlite3",
  "notice": {"repeat": "on_change", "max_items": 3, "max_chars": 600, "structured": "auto", "meta": true,
             "fallback": "client_id", "fallback_window_s": 1800},
  "presence": {"idle_after_s": 120, "end_after_days": 30},
  "wake": {"enabled": true, "debounce_s": 5, "expire_s": 86400, "max_attempts": 20, "ack_timeout_s": 600,
           "run_timeout_s": 3600, "probe_live": true, "fallback_exec": false,
           "permission_default": "bypass",
           "adapters": {"claude": true, "codex": true, "companion": true, "notify": true, "push": false},
           "cooldown_s": null},
  "escalation": {"enabled": true, "rewake_after_s": 3600, "notify_owner_after_s": 86400,
                 "expire_after_days": 30, "notify_sender_on_expire": true, "scan_interval_s": 60},
  "retention": {"read_days": 90, "events_days": 30, "jobs_days": 14, "warn_db_mb": 1024},
  "inbox": {"toast": true, "toast_max_buttons": 3, "pwa": true, "ask_expire_days": 30, "auto_archive": true},
  "relay": {"max_package_mb": 200, "chunk_kib": 1024},
  "invites": {"default_ttl_s": 86400, "max_ttl_s": 604800},
  "limits": {"max_body_bytes": 65536, "max_sends_per_minute": null, "max_wakes_per_hour": null,
             "max_thread_hops": null},
  "acl": {"mode": "open", "bind_to_oauth_client": false}
}
```

`--check-config` 只校验类型，遇到未知键给 warning。旧配置里的 `retention.unread_days` 视为已废弃：值为 `null` 时忽略，为数字时用作 `escalation.expire_after_days`，并给 warning。

### 8.11 未读升级、发件人状态与撤回（决策 D9）

`escalation.py` 在 WakeDispatcher 同一个 lifespan 里每 `scan_interval_s` 扫描一次 `deliveries(state='unread')`，按邮件的 `created_at` 计算未读时长（所有阈值都可配置，设为 `null` 关闭对应一级）：

| 级别 | 条件（默认） | 动作 | 记录 |
|---|---|---|---|
| 1 再唤醒 | 未读 ≥ `rewake_after_s`（1 小时），且 `escalation_level < 1` | 对收件人**再唤醒一次**：按 §8.7 入队（受唯一活跃 job 约束，已有活跃 job 时只合并），即使收件人当前是 active 也入队（相当于 `wake=always`）；收件人为 `wake_policy=never` 或 human 时跳过这一级 | `escalation_level=1`，`events` 记 `escalation_rewake` |
| 2 转告 owner | 未读 ≥ `notify_owner_after_s`（24 小时），且 `escalation_level < 2`，且收件人不是 `me` | 给 `me` 发一封 `kind=system` 的提醒：“发给 X 的邮件『subject』已 24 小时未读”，附原邮件链接，进收件箱并弹 toast。同一收件人在同一扫描周期内的多封合并成一封 | `escalation_level=2` |
| 3 过期归档 | 未读 ≥ `expire_after_days`（30 天） | 投递记为 `expired`（`expired_at`），取消相关 wake job；`notify_sender_on_expire` 时给发件人发一封 `kind=system` 的邮件“你发给 X 的『subject』已过期未读”（发件人是 anon/system 时不发） | `escalation_level=3` |

- 收件人读了（`mail_read`）或邮件被撤回，就不再升级。每一级只执行一次，网关重启后按 `escalation_level` 续上，不会重复。
- 发给 `me` 的邮件只走第 3 级（过期），不会再转告自己。
- `mail_status`（§8.5）给发件人看每个收件人的状态：`delivered`（已入库、未读）→ `woken`（因这封邮件派发过唤醒）→ `read`；终态 `expired` 或 `recalled`。收件箱的线程视图在每封自己发出的邮件下显示同样的状态。
- `mail_recall` 只撤回未读投递；被撤回的邮件从收件人的 `mail_inbox` 和未读提醒中消失，收件人那边不留正文（`mail_read` 返回 `recalled`）。

### 8.12 收件箱、`ask_user`、toast 与移动端 PWA（决策 D11）

**收件箱页**（本机控制台和桌面端是同一页；网关网页控制台也有同样的页面）：
- 左侧是线程列表（参与者、主题、未读数、最后一条的时间），右侧是线程视图。数据来自网关：本机控制台经 `hub_call mail_local`，网关网页版直接调网关 API（`/api/inbox/*`，要求 owner 已通过 OAuth 登录）。
- 默认视角是 `me`；可以切换为查看任一地址的邮箱（只读，用户已接受不设防，见 R5）。
- **以 `me` 身份回复**：等同于 `mail_send(from="me", reply_to=…)`，按 §8.7 唤醒收件人。也可以新建邮件发给任意地址或群组。
- 问题卡片（见下文）显示在线程里，并在收件箱顶部单独列出“待回答”。
- 地址设置：唤醒权限（§8.7）、`wake_policy`、手动纠正 resume_id。

**归档与删除**（只作用于 owner 自己的邮箱 `me`；查看其他地址时只读，没有这些操作）：
- **数据**：每个线程一行 `thread_marks(thread_id, archived_upto, archived_at, deleted_upto, deleted_at)`（`store.py` 里与 `settings` 一样用 `CREATE TABLE IF NOT EXISTS` 建，不占迁移号：旧网关打开新库时忽略它，线程全部照常显示）。`*_upto` 是打标记时该线程里 `me` 能看到的最新一封邮件的 id（ULID 单调递增，所以比较 id 而不是时间，同一时刻到达的新邮件也不会被误判）。存在网关上，所有设备、网页控制台、PWA 看到的是同一份。
- **归档**：线程移入“已归档”，其中发给 `me` 的投递记为 `archived`（未读的同时算已读，徽标数下降）。**线程是否已归档是算出来的**：有 `archived_upto`，并且此后没有发给 `me` 的新邮件（`me` 自己再发不算）。所以 agent 在已归档的线程里再来信，线程自动回到收件箱；“移回收件箱”清掉标记、投递改回 `read`，归档时还未读的那些改回 `unread`（标记里记着 `archived_unread`；在已归档视图里打开过线程就算已读，不再恢复），所以 toast 的“撤销”是真正的撤销。
- **自动归档已回答的邮件**：`me` 往一个已有线程里发信（收件箱里回复、任一处回答 ask——答案邮件也是 `me` 发的；即 `send` 带 `reply_to` 或 `thread_id`），而这个线程里有别人发给 `me` 的邮件、没有仍待回答的 ask、也没有这次回复的收件人以外的人发给 `me` 的未读邮件（例如只回了 alpha，beta 的未读意见不算已回答）时，归档该线程，标记只到这封回复为止；`send` / `ask_answer` 的返回带 `auto_archived`，页面据此提示“线程已自动归档”并给“撤销归档”。`me` 新开的线程（写邮件）不算“已回答”，留在收件箱。开关是“已回答自动归档”，存在网关的 `settings` 表（`mail.auto_archive`，各设备同步）；没设置过时用 `mailbox.inbox.auto_archive`（默认 `true`）。
- **删除**：确认后从 `me` 的邮箱删除整个线程：写 `deleted_upto`，发给 `me` 的投递记为 `deleted`（`mail_status` 里对发件人显示为 `read`，撤回报 `already_read`）。线程列表、线程视图、`mail_read`（以 `me` 读）、对话页的 `conversation` 都不再出现这些邮件；之后的新邮件让线程重新出现，但只显示删除之后的部分。**发件的会话和其他收件人的副本不动**，agent 的 `mail_inbox` / `mail_read` 照旧（它们的默认列表只列未读，与 `me` 的归档无关）；以 `me` 调 `inbox` / `unread_count` 也不再算被删的邮件。线程里仍待回答的 ask 记为 `cancelled`，提问者收到一封系统邮件“你的提问……已被主人删除，未得到回答”（与过期相同的通道；device 插件把它当作已取消）。不可撤销；被删的投递和已无邮件的标记按 `retention.read_days` 清理。
- **标记只覆盖主人看到的**：页面归档、删除时带上它显示的最新一封的 id（`upto`），标记取 `min(upto, 线程最新)`；确认对话框开着时 agent 新发来的邮件或提问不会被一起删掉、取消或悄悄归档（归档时如果因此线程仍留在收件箱，返回 `filed: false`，页面提示“有新邮件，线程留在收件箱”）。删除只取消 `message_id <= 标记` 的提问。
- **id 顺序**：标记按消息 id（ULID）比较。ULID 只在单个进程内单调，所以网关启动时用 `messages` 里最大的 id 给生成器定下限（`seed_ulid`）：重启后时钟回拨也不会产生比已有标记更小的 id。
- **清空已归档**：已归档视图右上角的按钮，确认后删除已归档线程（逐个按上面的删除处理）。页面带上列表时网关给的 `archive.as_of`，只删在这之前归档的线程：确认期间别的设备新归档的不会被一起删掉。
- **API**（`inbox.py` 的操作，`hub_call mail_local` 与 `/api/inbox/*` 共用，owner 身份）：`threads` 加 `folder=inbox|archive`，`viewer=me` 时响应带 `archive: {count, auto_archive, as_of}`，线程项带 `last_id`（没有这个字段的旧网关，页面就不显示归档控件）；`thread` 对 `me` 带 `archived`；`POST /api/inbox/threads/{id}/archive {archived: true|false, upto?}` → `{archived, filed, upto?}`；`POST /api/inbox/threads/{id}/delete {upto?}`；`POST /api/inbox/archive/clear {as_of?}`；`GET|PUT /api/inbox/settings {auto_archive}`。带 `viewer` 且不是 `me` 的归档、删除请求被拒绝。

**`ask_user`**：
1. 网关新建一行 `asks`，同时给 `me` 发一封 `kind=question` 的邮件（正文为 question 和 context），与提问者的地址同线程。
2. 问题卡片：**推荐项排第一**并标“推荐”，其后按原顺序列出其他选项，最后是自由填写的“其他”。没有 options 时只有自由填写框。
3. 作答（收件箱、PWA、toast、`anx ask answer <id>` 任一处）后：`asks.state=answered`；网关以 `me` 的身份给提问者回一封 `kind=answer` 的邮件（`reply_to` 为 question 邮件，正文为“已选择：…”或自由文本，`_meta` 带结构化答案），按 §8.7 唤醒提问者（“回答一定送达”：刚超时、还算 active 的提问者到 idle 时唤醒；Agent 对话的 run 在对话里接着开一轮）；`blocking=true` 且调用仍在等待时直接在返回值里交回答案（此时仍然发邮件并标为已读，不唤醒，因为提问者正阻塞在调用里）。
   在收件箱里**回复提问所在的线程**就是作答：线程里恰有该 agent 的一个 open 提问（或回复的就是提问邮件本身）、回复没有另加收件人时，
   正文等于某个选项即选它，否则在允许自由回答时作为文字回答（`inbox.py reply_ask`）；结果带 `answered_ask`。只接受选项的提问收到
   别的文字时照常作为邮件发出、提问保持 open。线程视图带 `reply_ask`（对线程最后一封的回复会回答哪个提问，同一规则
   `reply_target`；有两个 open 提问时为 null），回复框据此提示“回复即回答”（只接受选项时列出选项），不再按“线程里有 open 提问”提示；
   作答后的提示按结果的 `reaches` 措辞（§8.7）。
4. 同一问题只接受第一个答案，之后的作答返回“已由 <via> 回答”。`inbox.ask_expire_days` 后未答的 ask 记为 `expired`，并通知提问者。
5. **默认阻塞与超时结果**：`blocking` 默认 `true`（上限仍是 50 秒或客户端的 `wait_max`）。等不到回答时返回 `state=open`、`owner_present` 和一句 `message`：主人 N 秒没有回答（`owner_present=false` 时说“probably away”，`true` 时说对话窗口开着、可能在忙，不要发邮件；主人开着控制台但在看别的会话时 `owner_present=true` 加 `owner_view:"other_session"`，说他在控制台、看得到你在等，不要发邮件）；问题留在收件箱，回答会作为 `kind=answer` 邮件送到、也会出现在未读提醒里；先做不依赖它的事、不要重复提问；没有别的事可做时结束这一轮并在回复里说明在等什么（回答邮件会唤醒它；Agent 对话的 run 说回答会作为对话的下一轮送到），或者用 `mail_wait` 等——提问者**唤醒不了**（没有唤醒路由、`wake_policy=never`、唤醒关闭）时改说：不要结束这一轮，用 `mail_wait` 等（`mail_tools.answer_wakes`）；主人不在而又有必须让他回来后看到的事，只给 `me` 发**一封**邮件。
6. **主人在不在（`owner_present`）**：只用现成的信号——agent 对话窗口打开时每 4–12 秒轮询一次这个地址的 `conversation`（docs/agent-chat.md §10），网关在内存里记下每个地址最后一次被轮询的时间（`Mailbox.owner_watching`）。45 秒内轮询过为 `true`；以前轮询过、之后停了（窗口关掉或隐藏超过 10 分钟）为 `false`；本进程从没见过（终端里的会话、网关刚重启）为 `null`，表示不知道。另外记一个“控制台最后一次轮询”的时间（`Mailbox.owner_at_console`）：任何地址的 `conversation`，以及会话列表「待回答」标签每 15 秒一次的 `asks?group=from`。提问者自己的地址不是 `true`、但控制台 45 秒内轮询过时，主人在看别的会话：结果按上一条的 `other_session` 处理，而不是“probably away”。这是推测而不是事实：隐藏的窗口在前 10 分钟仍会轮询，所以措辞一律是“probably”。
6a. **Agent 还在不在等**：`blocking` 只说明提问时的方式，不说明现在还在等。网关在内存里记每个 ask 的等待截止时间（`Mailbox.ask_wait`）：阻塞的 `ask_user` 在 `wait_for_answer` 期间（结束或超时即清掉）；设备轮询 `hub_call ask_get`（API 模型的循环每 3 秒、`request_user_input`）时每次顺延 15 秒（`ASK_POLL_WAIT_S`）。`ask_view` 据此给出 `waiting`（只在 open 时可能为 true），对话页的提问卡片用它决定显示「Agent 正在等你回答」还是「回答后会以邮件发给 Agent」（docs/agent-chat.md §10）。
6b. **待回答计数**：`GET /api/inbox/asks?state=open&group=from`（inbox 操作 `asks` 带 `group:"from"`）→ `{"counts":[{"from_address","from","open"}]}`，按 `from_addr` 分组数全部 open 的 ask（`Mailbox.ask_counts`；普通的 `asks` 列表最多 50 条，会漏掉老会话）。不认识 `group` 的旧网关照旧返回 `{asks}`。
7. **什么时候发邮件给 `me`**：提示词（agent-chat.md 的“与用户沟通”片段）、MCP instructions 和 `ask_user` / `mail_send` 的工具说明口径一致：主人一般在对话窗口里看着，进展和结果写在回复里；要决定或信息用 `ask_user`；只有 `ask_user` 超时或主人可能不在而有事必须让他看到、主人要求发邮件、或者会话无人值守（定时、后台任务）时才给 `me` 发邮件。会话之间的邮件不受影响。

7a. **发文件（`send_file`，kind=`file`）**：agent 要给主人看设备上的文件时用 `send_file`，不算“邮件”，不受上一条的限制（提示词“与用户沟通”片段有一句：给用户看文件用 send_file，不要贴内容或发邮件）。它是一封 `kind=file` 的邮件（`MESSAGE_KINDS` 新增，`mail_send` 不能发这个 kind），附件只有一个 `type:"file"` 的引用（字段见 §8.5）。toast 标题为“<发件人> 发来文件 <文件名>”，正文为说明（没有说明时为路径）；收件箱线程标题取 subject“文件：<文件名>”；线程视图、`conversation`（对话页时间线，docs/agent-chat.md §10）原样带 `kind` 和 `attachments`；未读提醒的 `latest` 条目带 `kind:"file"`。控制台显示时：`image/*` 且不超过 20 MB 内联预览，其余为文件卡片（文件名、大小、“下载”按钮），两者都经控制台现有的远程下载路由 `GET /api/remote/devices/{device_id}/files/download?path=<path>` 从设备取（设备离线时卡片显示错误）。API 模型的运行经 `hub_call agent_send_file`（`{workspace_id, path, caption?, to?}`，同 `agent_mail_send` 的身份检查）调用同一实现。

**并入 device 插件的 `request_user_input`**：工具名、参数和返回格式都不变（快照锁住）。网关声明 `ask/1` 且设备 manager 已连接时，device 插件通过 manager 的 `hub_call ask_create {origin:"request_user_input", …}` 创建 ask，`request_user_input` 同步等待答案，`_async` 返回 ask id，`_result` 查询网关。答案同样出现在收件箱，同样可以从 toast 或手机作答。网关不可用时退回今天的本机弹窗，作答结果只在本地。

**Windows toast**（device 插件 `notify` 的扩展，设备声明 `toast_actions/1`）：
- 发给 `me` 的邮件和新的 ask，会对所有在线、具备 `notify` 能力的设备下发 `toast {title, body, link, actions?}`（反向 RPC）。
- 点击 toast 主体：打开本机控制台的收件箱并定位到该线程（URL `http://127.0.0.1:<port>/#/inbox/<thread_id>`，经单实例转发由桌面端打开；没有桌面端时用默认浏览器）。
- **简单问题直接在 toast 上回答**：options 不超过 `inbox.toast_max_buttons`（默认 3，含推荐项且推荐项在最前）时，每个选项是一个 toast 按钮，点击即作答（设备经 `hub_call ask_answer {ask_id, choice, via:"toast"}` 上报）。选项更多或需要自由填写时，toast 只显示“打开回答”。
- 任一处作答后，网关对其他设备下发 `toast_dismiss {tag}`，撤掉同一问题的 toast。
- 旧版设备（没有 `toast_actions/1`）退回为不带按钮的普通 `notify`。

**移动端网页收件箱（PWA）**：
- 网关在 `https://<hub-domain>/inbox/` 提供适合手机的收件箱（线程列表、线程视图、回复、问题卡片作答），页面是 `agent_nexus/static/pwa.html` 加 `ui/inbox.js`，由 `inbox_web.py` 提供（见下面的“模块”）。
- 登录**复用网关现有的 OAuth 登录**（与 ChatGPT/Claude 连接器授权同一个授权服务器和 owner 口令）：网页走 authorization code + PKCE，拿到的会话保存在 HttpOnly、Secure、SameSite=Strict 的 cookie 里，后端按 owner 身份校验。不新增账户体系。
- 提供 `manifest.webmanifest` 和 service worker（只缓存静态外壳，不缓存邮件内容），可以“添加到主屏幕”。0.2 不做 Web Push，手机端靠打开 PWA 查看；以后可以加。
- **不做**企业微信或电子邮件桥接。

**M6 实现备注**（与正文的差异以此为准，后续里程碑可再调整）：
- 模块：`agent_nexus/mailbox.py`（库表逻辑，迁移 2 在 `store.py`）、`mail_tools.py`（工具）、`mail_notice.py`（`MailNoticeMiddleware`）、`inbox.py`（收件箱操作，`hub_call mail_local` 与 `/api/inbox/*` 共用）、`inbox_web.py`（网关 API 与 PWA）、`toast.py`（设备侧 toast 接口与测试替身）。网页静态资源与本机控制台共用 `agent_nexus/static/`（`ui/inbox.js`、`pwa.html`、`manifest.webmanifest`、`sw.js`），而不是 `agent_nexus/gateway/web/`（`gateway.py` 是模块，不能同名建包）。
- 唤醒属于 M7：M6 中 `mail_send` 的 `deliveries[].action` 对 agent 收件人一律是 `noticed_on_next_call`，对 `me` 是 `inbox`；`wake` 参数已接受但不起作用；`mail_who` 的 `wakeable` 为 false。`wake_jobs` 表与未读升级（§8.11 的 1、2、3 级）随 M7 加入；撤回时取消 wake job 的步骤留有 TODO。
- 未读提醒对直出设备工具：代理结果带有原始 wire 形态（`_raw_mcp_result`），中间件追加提醒时清除它，否则修改不生效。未知工具（`NotFoundError`）同样返回 `Unknown tool: '<name>'` 的错误结果并附提醒。
- `ask_user` 必须带可识别的身份（workspace_id 或有状态会话），否则报错——答案要以邮件寄回。同一提问者的问题共用一个线程。device 插件的 `request_user_input` 经 manager 的 `/api/asks`（`hub_call ask_create/ask_get`）以地址 `device-ask@<agent_id>` 提问；`ANX_MANAGER_URL` 由 supervisor 注入；网关不可用时退回 chatx。
- toast：网关对声明 `toast_actions/1` 的设备发 `toast`/`toast_dismiss`，其余带 `notify` 工具的设备经 `tool_call notify` 发普通通知。设备侧 `DeviceNotifyToaster` 通过 device 插件的 `notify` 显示，按钮是本机控制台链接：打开线程 `/#/inbox/<thread>`，或带 HMAC 签名（密钥在 `<root>/.anx/toast-link.key`）的 `/toast/answer`，点击即经 `hub_call ask_answer {via:"toast"}` 作答。`notify` 尚不支持按 tag 撤销，`toast_dismiss` 在设备侧目前是空操作。
- PWA 登录：网关内置公共客户端 `anx-inbox`，唯一回调 `<public_url>/inbox/callback`（构建时加入 `auth.redirect_uris`），authorization code + PKCE 由网关自己完成；cookie `__Host-anx_inbox`（HttpOnly、Secure、SameSite=Strict）保存 access token，过期后重新登录（不做刷新）。只配置了静态 bearer 的网关显示令牌登录表单。cookie 认证的写请求还要求 `X-ANX: 1`。
- `mailbox.retention.interval_s`（默认 86400）是新增的配置键；`mailbox.enabled=false` 时不注册邮箱工具也不加中间件。`anx mail` / `anx ask answer` CLI 与托盘“收件箱（N）”未在 M6 实现。
- 收件人展开：组（`@all`、`@device:`、`@kind:`、`@team:`）不含发件人；显式写出的地址（裸名、`name@device`、`me`）即使是发件人自己也照常投递，§8.6 的“给自己发一封信”依赖这一点。
- `device-ask@<agent_id>` 没有读者（设备轮询 `ask_get`）：寄给它的回答邮件和过期通知在投递时即记为已读，随 `read_days` 清理；保留任务也会把该地址上遗留的未读投递改为已读。
- 每周 `VACUUM`：保留任务在 `PRAGMA wal_checkpoint(TRUNCATE)` 之后执行，距上次不足 7 天则跳过；上次时间记在 `events` 表（`type='vacuum'`），重启后仍有效。保留结果里的 `vacuumed` 为 1 表示本次执行了。

---

## 9. R6：桌面端（安装、更新、自启）

### 9.1 构建

- `scripts/build_desktop.py:66-69` 从 `cargo build` 改为 `cargo tauri build --bundles nsis`（CI 安装 `tauri-cli ^2`）。保留 `ANX_RUNTIME_ARCHIVE`（同时兼容 `MCPM_RUNTIME_ARCHIVE`）和 `CARGO_TARGET_DIR`。产物收集 `bundle/nsis/*-setup.exe`、`*.sig` 和原始 exe。原始 exe 上的内嵌检查（build_desktop.py:73-75）保持不变。`tests/test_build_pipeline.py:148-233` 和 `verify_client_artifacts.py` 的产品列表同步修改。
- `tauri.conf.json`：

```json
{
  "productName": "Agent Nexus", "mainBinaryName": "agent-nexus",
  "identifier": "io.github.muxigame.agentnexus",
  "bundle": {"active": true, "targets": ["nsis"], "createUpdaterArtifacts": true,
    "icon": ["icons/32x32.png", "icons/128x128.png", "icons/icon.ico"],
    "windows": {"nsis": {"installMode": "perMachine", "languages": ["SimpChinese", "English"],
                         "displayLanguageSelector": false, "installerHooks": "nsis/hooks.nsh",
                         "startMenuFolder": "Agent Nexus"}}},
  "plugins": {"updater": {"pubkey": "<minisign 公钥>",
    "endpoints": ["https://muxigame-prod-static-cn.oss-cn-hangzhou.aliyuncs.com/agent-nexus/latest.json"],
    "windows": {"installMode": "passive"}}}
}
```

  不写 `version`，让 v2 回退到 Cargo.toml 的版本。
- **应用图标「精修枢纽」**（蓝底 `#2563EB`，中心空心环 = 网关，三个实心节点 = 设备）。矢量源在 `desktop/src-tauri/icons/source/`：`icon.svg` 用于 ≥48 px，`icon-small.svg` 用于 16–32 px（满版底板、中心实心、线和节点加粗，小尺寸不糊）。`node desktop/src-tauri/icons/source/render.cjs` 用 Playwright chromium 按目标像素直接栅格化（不缩放），一次生成并覆盖：`icons/32x32.png`（小版）、`128x128.png`、`256x256.png`、`icon.png`（512）、`icon.iconset/`（macOS 十个固定档，16/32 档用小版、512@2x 是真 1024；macOS 构建时 `build_desktop.py` 直接 `iconutil` 打成 icns，不再 `sips` 缩放）、`icon.ico`（32/16/24/48/64/128/256 七个 PNG 条目，16–32 用小版；**32 必须排第一**，见下）、`agent_nexus/static/icon.png`（128：pystray 托盘底图、`/favicon.png`、收件箱 PWA、Ubuntu 包的 hicolor 图标）和 `agent_nexus/static/console/favicon.svg`（标签页图标，小版矢量）。Android 启动图标由 `build_android.py` 从 `128x128.png` 拷贝。Tauri 托盘底图是 `default_window_icon()`（Windows 取 `icon.ico` 的**第一条**——tauri-codegen 只解码 `entries()[0]`，tao 把这一张同时当标题栏/任务栏/Alt-Tab 图标，所以排 32 而不是 16；其他平台取 bundle 列表第一张 png），状态点和更新角标在运行时叠加（`bootstrap.rs` 的 `status_icon`、`tray.py` 的 `compose`），不需要单独的状态图。控制台页内的品牌标（`ui.js` 的 `logoSVG()`、`console.py` 的 `LOGO_SVG`）用同一图形，但底色跟随主题 `--accent`；它们的 viewBox 是 256，样式表里改几何（如 mica 的 `.brand-mark rect { rx }`）要按 256 用户单位写。
- Cargo.toml 新增：`tauri-plugin-updater = "2"`、`tauri-plugin-autostart = "2"`、`tauri-plugin-deep-link = "2"`（`agentnexus://`，§11.5）。插件注册顺序：`single_instance` 必须第一个（bootstrap.rs:415），然后是 `deep_link`、`autostart::init(MacosLauncher::LaunchAgent, Some(vec!["--autostart"]))`、`updater`。重启走核心 Tauri 的 `app.restart()`（updates.rs），不需要 `tauri-plugin-process`。所有调用都在 Rust 侧完成，不给 `http://127.0.0.1` 这个远程源开放 capability，保持 desktop.py:5-6 的边界。

### 9.2 进程控制统一用“argv 动词 + 单实例转发”

控制台页面拿不到 Tauri API，pystray 托盘也调用不了 Tauri。所以第二个进程把参数转发给正在运行的实例的 `launch()`（bootstrap.rs:341、415）：

| 动词 | 行为 |
|---|---|
| `--autostart` | 登录自启时使用：只执行 `bootstrap()`，**跳过** `console_window::open(Target::Startup)`（bootstrap.rs:350）；如果单实例回调里再次收到该参数，什么都不做 |
| `--set-autostart=on\|off` | `app.autolaunch().enable()` 或 `disable()` |
| `--check-update` / `--apply-update` | 见 §9.4 |
| `--shutdown-manager [--timeout 20]` | 复用 `quit()` 的前半段（bootstrap.rs:363-377）。没有正在运行的实例时，就在当前进程里直接执行，供 NSIS hooks 和切换脚本使用。具体步骤见 §9.3 |
| `--root <path>` | 显式指定根目录，autostart 的 Run 值总会带上它 |

0.2 **保留 pystray 托盘**（A 的取舍）。B 提出“去掉 pystray、只用 Tauri 托盘”会改变 manager 的启动参数，而旧 bootstrap 拉起新 runtime 时会传 `--tray`（bootstrap.rs:209），所以推迟到 0.3 再评估。pystray 托盘新增两项：“开机自启”勾选项（状态只读取 Run 值；点击时执行 `agent-nexus.exe --set-autostart=on|off`），以及更新菜单项（见下）。控制台的设置页也提供同样的开关，由 manager 代为执行同一条命令。

**托盘图标与更新提示（决策 D7）**：
- 图标由 `tray.py` 合成：底图 + **绿点**（保持现有含义：已连接网关；断开时为灰点）位于右下角；有可用更新时，在**左上角**叠加一个**橙色向上箭头**角标。两个角标互不覆盖，可以同时出现。合成结果按 `(connected, update_available)` 四种组合缓存。
- 右键菜单：有已知更新时显示“更新到 vX.Y.Z”；没有时显示“检查更新”（点击执行 `agent-nexus.exe --check-update`，结果用托盘气泡提示“已是最新”或让角标出现）。
- 状态来源：manager 读取 `.anx/desktop-update.json`（§9.4），文件变化时刷新图标和菜单。
- 收件箱：托盘菜单另有“收件箱（N）”，N 为 `me` 的未读数加待回答的 ask 数，点击打开收件箱页（§8.12）。

### 9.3 干净停止（更新、卸载、切换都用同一个流程）

`--shutdown-manager` 以及切换时的手工停止（§12，原计划的 `stop-legacy.ps1` 没有做成脚本）共用以下步骤（评审 gap：停止顺序）：
1. `POST /api/manager/shutdown`（web.py:155-160），lifecycle 会写入 `requested:true`（lifecycle.py:111），bootstrap 的 watchdog 看到后不会再拉起 manager（bootstrap.rs:44-48、319）。
2. 等待 state 文件变为 `exited`，并等 manager pid 消失，最多 20 秒。supervisor 的 `shutdown()` 会停掉所有自己拥有的服务（supervisor.py:403-430）。
3. **核实残留**：服务是用 `CREATE_BREAKAWAY_FROM_JOB` 启动的（supervisor.py:236），manager 退出不会带走它们。所以要枚举 `ExecutablePath` 或 `CommandLine` 位于 `<root>` 下（`.venv`、`runtime/`、`plugins/`、`builtins/`、`tools/`）的进程，并检查 manager 端口和插件端口（默认 8399-8408，有偏移时按偏移后的端口）是否还被占用。
4. 有残留就 `taskkill /T /PID`，然后再检查一次。如果还有，以退出码 3 结束，并列出这些进程，交给调用方决定是否继续。
5. Linux 上用 `systemctl --user stop` 加 `pgrep -f <root>` 做同样的检查。

### 9.4 自动更新

- 启动 60 秒后检查一次，之后每 6 小时检查一次，只在 Rust 侧调用 `app.updater()?.check()`。
- 发现新版本时，把 `{version, notes}` 写入 `.anx/desktop-update.json`。manager 的 `/api/app/update` 读取它，控制台显示横幅，托盘出现橙色向上箭头角标，菜单显示“更新到 vX.Y.Z”（§9.2）。
- **只有用户点击才安装**（决策 D7）：点击托盘菜单或控制台横幅后执行 `agent-nexus.exe --apply-update`，转发给正在运行的实例。实例依次执行：§9.3 的干净停止 → `download_and_install`（会校验 minisign 签名）→ `app.restart()`。后台检查只下载 `latest.json`，不预先下载、不静默安装。
- 策略 `desktop.update.mode`：`notify`（默认）或 `off`。原来的 `auto` 取消；配置里写 `auto` 时按 `notify` 处理并给 warning。私有版构建固定为 `off`。
- 不做 Authenticode 代码签名（决策 D5）。minisign 签名只用于 updater 校验更新包的完整性，与代码签名无关，照常保留。
- 测试时可以用 `ANX_UPDATER_ENDPOINT` 覆盖更新地址，只有 debug 构建或带特定标记时才生效。
- 后来恢复了 `auto`（现在是默认）：由 manager 的 `agent_nexus/auto_update.py` 驱动，启动 2 分钟后、之后每 5 分钟检查一次，发现新版本就安装——macOS 经桌面外壳（`--check-update` / `--apply-update`，上面的 Tauri updater），Windows 系统服务和 Ubuntu `.deb` 经 `linux_update.py`（计划任务 / apt），Android 交给系统安装器（总要用户确认，不推迟）。Rust 外壳本身仍只按 `notify` 行事。`latest.json` 里的 Windows 条目只给旧的“仅为我安装”（0.8.77 及更早，以及还没转成系统服务的）用：它们从这里拿到安装程序，静默原地更新，新版本再把自己转成系统服务（§9.7）。0.8.78、0.8.79 没有这个条目，那两版里旧安装停在 0.8.77。

#### 忙时推迟（auto 模式）

安装会重启 manager，正在进行的 Agent 对话、远程桌面、远程终端、文件传输都会断开。所以自动安装先看设备忙不忙（`auto_update.busy_reasons`，manager 在 `web.py` 里接上各个来源），忙就等：

| 来源 | 算忙的条件 | 控制台显示 |
|---|---|---|
| Agent 对话（`agents.hub.AgentHub` 的 runs） | 有 run 正在一轮里（`busy`：CLI 在跑或在等上一轮的进程退出 `settling`）、有待批准的操作，或最后一次对话活动在 5 分钟内（主人在读回答、打下一句） | Agent 对话进行中 |
| 远程桌面（`RemoteHub.active["desktop"]`） | 有连接着的远程桌面会话（直连或经中继，包括 Windows 服务模式下经会话助手的） | 远程桌面已连接 |
| 远程终端（`RemoteHub.active["terminal"]`、`Terminals.sessions`） | 有 P2P 终端连接，或 90 秒内有人读过的终端会话（网关中转的终端、本机控制台的终端页，长轮询 20～25 秒一次） | 远程终端已连接 |
| 文件传输（`RemoteHub.active["files"]`、`FileShare`、控制台的下载/上传） | 有连接着的 P2P 文件会话；别的设备经网关中转（或直连）读本机文件 60 秒内读过一块（`FileShare.read_at`），或有上传 60 秒内写过（`_Upload.touched`）；本机控制台正在向别的设备下载或上传（`/api/remote/devices/{id}/files/download|upload`，直连和中转都算） | 文件传输进行中 |
| 复制任务（`CopyJobs.running()`，§18） | 有运行中的 `file_copy` 任务 | 文件复制进行中 |

不算忙：这台设备只是替别人中继的流（`relay` 服务，中继角色常年有流量，会一直推迟；断开的一方会换路由重连）；`anx exec` / `exec_command` 的命令（在设备插件进程里跑，manager 重启不影响它们；由本机 Agent 发起的已经算在 Agent 对话里）。某个来源读取出错时按不忙处理。

节奏：每 60 秒采样一次。照常每 5 分钟检查，待装期间也继续检查：等待中发布了更新的版本（热修复）就改装那个版本，等待的起点不变；检查结果是已是最新、或状态文件里的更新消失（比如主人手动装过），就清掉待装并立即重新检查。连续 2 分钟采样都不忙才安装。从没忙过的设备在第一次检查时就满足（启动后已空闲 2 分钟），和以前一样立即安装。等满 24 小时后不再要求连续 2 分钟空闲：第一次采样不忙就安装。全程静默：不弹任何通知，忙的时候永远不强制安装（自动更新的意义就是不打扰；主人想早点装就点设置页的“立即更新”）。以前只有复制任务会推迟，最多 6 小时。

24 小时按墙上时间算，起点存在 `.anx/update-deferral.json`（`{from: 当前版本, version, since}`）：manager 重启、Windows 每用户版注销再登录、笔记本睡一夜都不会让 24 小时重新计时（Linux 的 `CLOCK_MONOTONIC` 睡眠时不走）。`from` 不是当前版本的记录是安装之前留下的，作废；查到已是最新、或把 `desktop.update.mode` 改成不是 `auto` 时删除这个文件。2 分钟空闲窗口仍用单调时钟。

手动和自动不会同时装：手动“立即更新”期间（`auto_update.by_hand`）自动轮次不检查也不安装，结束后至少等一个检查间隔；自动轮次正在跑安装程序时手动安装答 409“自动更新正在安装，请稍候”，控制台显示“…，正在自动安装”（`deferral.installing`）。手动安装只清掉内存里的待装，不删等待起点：安装失败或被取消（`--apply-update` 失败、pkexec 被关掉）后自动轮次再查到同一更新，从原来的起点继续算 24 小时。自动安装没成功（没有 root、出错）同理，下一次检查时接着等。

显示：`GET /api/app/update` 和 `/api/services` 的 `app_update` 多一个 `deferral`：`{deferred, version, busy: [标签], since, deadline, install_at?, installing}`（时间是 epoch 秒）。设置页的版本行和概览“应用”卡的横幅显示“有新版本 vX，等对话/远程会话结束后自动安装（…）”/“设备空闲，约 N 分钟后自动安装”（`static/ui/update-state.js`），按钮变成“立即更新”。**手动安装从不推迟**：设置页、概览横幅、托盘的“立即更新 / 更新到 vX”直接执行（`POST /api/app/update/apply` 同时清掉内存里的待装状态，见上一段），“检查更新”只检查。

### 9.5 runtime 版本化解压（修复锁文件和旧文件残留）

`extract_runtime`（bootstrap.rs:152-169）原来是原地覆盖。改为：先解压到 `<root>/runtime/<version>-<hash8>.tmp/`，完成后 rename 为正式目录，再写入 `runtime/current`。manager 用 `runtime/<v>/core/anx.exe --root <root> serve --tray` 启动（冻结版，§9.5.1；P3 之前是 `runtime/<v>/.venv` 的 python，每个版本重建 `.venv`）。新版本第一次 ping 成功后，删除更早的版本，只保留上一个。根目录里只放 `agent-nexus.json`、`secrets/`、`plugins/`、`plugin-data/`、`.anx/`。回滚 runtime 只需要改 `current`。这一节说的版本化布局只用于 Windows；macOS 从 .app 里直接运行（§9.5.1）。

#### 9.5.1 冻结版客户端（PyInstaller onedir）

目标是真正的安装：用户机器上不再有源码、解释器和 `uv sync`，只有冻结好的程序。P1、P2（下面前几条）做的是冻结本身；P3 把 Windows 和 macOS 的安装包换成冻结版（见“P3”几条）；P4 把 Ubuntu 的 `.deb` 换成冻结版（§9.5.2：`/usr/lib/agent-nexus` + `/usr/bin/anx`）；Android 还是源码包。开发 checkout 照旧：debug 构建或运行包里没有冻结的核心时，桌面壳仍可以从源码项目用 `uv run` 启动。

- **Python 认得冻结形态**（`agent_nexus/paths.py`）：`is_frozen()` 看 `sys.frozen`。`app_dir()` 是放 `anx(.exe)` 和 `_internal` 的目录（`<runtime>/core`），`program_dir()` 是它的上一级。`builtins_dir()` 冻结时是 `core` 旁边的 `builtins`（包在 `core/_internal` 里，按源码规则会找到 `_internal` 里面去），registry.discover、manage、installer.bundled_mcpkit、supervisor.CORE_PROJECT 都用它。没有 `--root` 时冻结版的根目录：`ANX_ROOT` → 所在的版本化 runtime 的根 → 有 `.system` 标记的 Ubuntu 系统根 → 安装根；从不用程序旁边的目录。macOS 的安装根和桌面壳一致：`~/Library/Application Support/AgentNexus`（源码运行也一样，macOS 上不再看 `XDG_DATA_HOME`；桌面壳和 owner 脚本总是传 `--root`，只影响不带 `--root` 的源码 `anx`）。
- **重新启动自己一律经 `paths.self_argv()`**：冻结时是 `[core/anx]`，源码时是 `[python, (-I), -m, agent_nexus.cli]`。冻结版没有源码可复制，原来复制脚本或 `-m` 模块的地方改用隐藏动词：`anx session-helper`、`anx approve-mcp --url …`（Claude 的审批 MCP）、`anx __fileops`（以执行账户运行的文件工具），另有 `anx self-check`（导入关键模块、输出一行 JSON，含版本）和 `anx --version`。每次运行的 `.bin/anx` 冻结时直接指向 `core/anx`（Windows 写 `anx.cmd` 和 Git Bash 脚本，不复制 exe：单独一个冻结的 `anx.exe` 离开 `_internal` 起不来）。
- **子进程的环境**：PyInstaller 的 bootloader 把 `_internal` 放到 `LD_LIBRARY_PATH`（macOS `DYLD_*`）最前面，原值存在 `*_ORIG`；传下去的话 git、xdg-open、用户的 shell 会加载我们自带的 libssl。冻结的程序启动时（运行时钩子 `rthook_library_path.py`，核心的 `cli.main` 再检查一次）恢复原值并去掉 bootloader 自己的 `_PYI_*`，核心各个起子进程的地方再用 `paths.clean_env()`。只有存在 `*_ORIG` 时才整体换回原值；没有 `*_ORIG` 时只去掉指向我们自己包（`_internal`、exe 所在目录）的条目，其余是用户自己的（CUDA、conda、nix），原样传下去——钩子已经恢复过一次，第二次不能把它删掉。Windows 冻结版启动时 `SetDllDirectoryW(NULL)`：核心在 `cli.main`，冻结的内置插件在 freeze.py 生成的入口里、`runpy` 之前（device 插件运行用户的 shell、git、python，不能让它们先加载我们的 DLL）。uvicorn 显式指定 `h11` / `websockets-sansio` / `asyncio`（就是现在 auto 选中的），不靠 auto 按能导入什么来选。
- **用户自己装的 Python 插件仍用 uv**：冻结版不带 Python 和缓存，uv 的 Python 和缓存放在根目录下固定的 `.anx/uv-python`、`.anx/uv-cache`，不放在会被清理的版本目录里。设备插件的视觉识别（torch）不进冻结版，`vision` 直接说明“此版本不包含视觉识别组件”。
- **构建**：`scripts/freeze.py` 在每个目标系统上原生冻结（不交叉编译），PyInstaller 版本钉在 `freeze` 依赖组里。核心是 `packaging/pyinstaller/anx.spec`，每个 `uv run … python -m <模块>` 的内置插件用 `device.spec.template` 在它自己的环境里冻结成 `builtins/<名字>/bin/anx-<名字>`（核心和 device 锁定的依赖版本不同，不能共用 `_internal`），发出去的 `mcp-service.json` 改写成 `["{dir}/bin/anx-<名字>(.exe)", …]`（带 `.exe`：Python 3.12 之前 `shutil.which` 对带目录的路径不试 PATHEXT），源码里的清单不变。选项：onedir（不用 onefile：它每次解压到 %TEMP%，还让程序成了 bootloader 的子进程）、只有控制台版、`optimize=1`（fastmcp 和 mcpkit 用 docstring 生成工具说明，不能用 2）、不用 UPX、运行选项 `X utf8` 和 `u`；macOS 由 freeze.py 从里到外签名每个 Mach-O（`packaging/macos/core.entitlements`）。冻结树里不许有 `agent-nexus.json`。
- **CI**：`ci.yml` 的 `frozen-smoke` 在 Windows、macOS 15 和 Ubuntu 22.04 上冻结，再只带系统目录的 PATH 运行 `scripts/frozen_smoke.py`（只用标准库，不导入仓库里的任何东西；Linux 在断网的 `python:3.12-bookworm` 容器里，不用 slim 镜像是因为它没有 git）：`--version`（冷、热各一次）、`self-check`、两个隐藏动词的往返、`serve` 冷启动和热启动各一次直到 `/api/ping` 报告冻结版且每个冻结插件的健康检查通过、经冻结的 device 插件运行 `env`（Windows 用 cmd 的 `set`）和 `git --version`：输出里必须真有 `PATH=`，不能有 `_PYI_*` 或指向 `_internal` 的库路径；Linux 上给 `serve` 设一个哨兵 `LD_LIBRARY_PATH`，它必须原样到达 device 的 shell；Linux 和 macOS 带 `--require-git`，没有 git 就算失败而不是跳过。最后报告大小和启动时间。这个 job 不依赖其他 job，限时 45 分钟（PyInstaller 本身没有超时）。Linux 在 22.04 上构建：onedir 只能在构建时的 glibc 或更新的系统上运行。
- **本地构建的结果**（Linux x86_64，0.8.47）：core 约 379 MB（最大的是 `av.libs` 101 MB，其次是 libpython、av、zstandard），device 约 95 MB；`--version` 约 0.2 秒，`self-check` 约 1.2 秒，`serve` 到 `/api/ping` 冷启动和热启动都在 1.1–1.4 秒，device 的健康检查约 2 秒。输出默认在 `build/frozen/<平台-架构>/`（`/build/` 已在 .gitignore 里）。
- **P3：运行包就是冻结树**（`scripts/build_release.py` 的 `frozen_files`）。`runtime`（Windows 内嵌在 exe 里；macOS 放在 .app 的资源里）和便携 `client` zip 由 `freeze.py` 的输出组成：`core/anx(.exe)` + `core/_internal`、每个 Python 内置插件的 `builtins/<名字>/bin/anx-<名字>`、不是 Python 的内置插件照旧（chrome-devtools-mcp 是 Node，不带 `.py`/`pyproject`/`uv.lock`）、mcpkit 的源码（只作为用户自装插件的路径依赖被复制，`installer.bundled_mcpkit`；不带 `uv.lock`，没人运行它）、`tools/uv(.exe)`（只给用户自装的 Python 插件用）、`tools/rg`、P2P 工具、Windows 的 `bin/anx.exe`（转发器，见下）、`default-config.json`（新根目录的第一份配置；不叫 `agent-nexus.json`，否则运行目录看起来像一个根）和 `SHA256.json`。没有 Python、没有 uv 缓存、没有 `pyproject`/`uv.lock`、没有 `anx.ps1`/`anx.sh`；冻结树里出现 `agent-nexus.json`、`mcp-manager.json`、`pyvenv.cfg`、`.venv` 就拒绝打包，某个以 `uv run` 启动的内置插件没有冻结也拒绝（不会悄悄带上源码）。`--stub-frozen DIR` 生成只有布局的假冻结树，给桌面壳的单元测试和 `cargo check` 用（`ci.yml` 的 `desktop-check`、`make check`）。`scripts/verify_client_artifacts.py` 按冻结布局检查 Windows 运行包、便携 zip 和 Ubuntu 包的程序目录（PE / ELF 格式的核心和 uv，没有源码、环境和启动脚本，云端默认关闭）；服务器 zip 和 wheel 仍按源码检查。mcpkit 的 `uv.lock` 不进运行包。`scripts/offline_runtime.py`（随包 CPython 和 uv 缓存）已删除，`freeze.py` 用到的 `uv run` 解析（`sync_flags`、`uv_projects`）搬进了 `freeze.py`。
- **P3：Windows**（`bootstrap.rs`）。保留版本化的 `runtime/<tag>/` 并排布局（更新时不怕文件被占用、可以回滚、私有版、ProgramData 加固都照旧），内容换成冻结树。核心就是 `runtime/<tag>/core/anx.exe --root <根> serve [--tray]`，一条路径，没有 `.venv`、`uv sync`、`.anx-env-ready`、启动前探测和重启重试（`CoreEnv`、`ensure_uv`、`shipped_sync`、`respawn_checked` 等整条 uv 链已删除）；运行目录“完整”除了 `.anx-runtime-complete` 还要求 `core/anx.exe` 在。`--prepare-runtime`（NSIS）只做解压和 `core\anx.exe self-check`（导入关键模块的自检，失败时把 stderr 尾部写进错误），不再建环境。启动核心**之前**（`spawn_manager`，这时没有核心和插件占着这些文件）按**白名单**清掉旧布局留在根目录里的程序文件：`tools/python`、`tools/uv-cache`、`tools/uv(.exe)`、`.anx-env-ready`（根目录 `tools` 里有不可信项时 `tools/*` 不动；`tools/p2p`、`tools/rg` 等别的东西不动；配置、`secrets`、`plugins`、`plugin-data`、`.anx` 永不碰；便携目录本身就是根，自带的 `tools/uv` 不动）。回滚不需要它们：旧版本的运行目录自带工具，旧版本的 `ensure_uv` 会把根目录的 uv 放回去。冻结的核心也从不用根目录的这些东西（`logs.use_bundled_runtime` 冻结时只用 `.anx/uv-python`、`.anx/uv-cache`；`supervisor.resolve_executable` 冻结时只用程序目录的 `tools/uv`），所以 Windows 上被锁住、只删掉一半的 `tools\python` 不会再被用上。核心应答后 `prune_runtimes`：保留 `current` 和 `previous`，但 `previous` 不是冻结运行目录（没有 `core/anx.exe`，旧版的 `.venv` 运行目录，这个程序回滚不过去）时连同指针一起删掉。桌面壳发现正在应答的核心版本和自己不同（`/api/ping` 的 `anx`，旧核心是 `mcpm`），或版本相同但不是冻结版（`frozen` 不是 true：更新后旧的源码运行目录还在跑）时，先让它退出，再启动本版本的核心；应答的就是本版本的核心时，清理和迁移在控制台打开后照样做。
- **P3：Windows 的 `anx` 转发器**（`desktop/anx-forwarder`，Rust，没有依赖）。安装目录 `bin\anx.exe` 原来复制的是 `.venv\Scripts\anx.exe`（uv 的启动器，按绝对路径指向某个运行环境的 python），现在是这个小程序：读旁边的 `anx.root`（第一行根目录；可选第二行是要运行的核心，存在时用它），否则 `ANX_ROOT`，否则 `%LOCALAPPDATA%\AgentNexus`；再读 `runtime\current`（拒绝带 `/ \ :`、`..` 的值），运行 `runtime\<current>\core\anx.exe --root <根> 参数…`，继承标准输入输出，返回子进程的退出码（没有运行环境 127，起不来 126）。忽略 Ctrl-C（交给子进程处理），启动核心后只把核心放进一个 kill-on-close 的作业对象（允许 silent breakaway）：终端关掉时核心一起结束，而核心启动的程序都不在这个作业里——`anx open` 打开的窗口或浏览器、终端里 `anx serve` 打开的窗口不会随转发器退出被杀掉；核心的插件在核心自己的 kill-on-close 作业里（`winjob`），随核心结束。`cli_path.rs` 把运行包里的 `bin/anx.exe` 复制过去（内容相同就不动，运行中的先改名再替换），写 `anx.root` 和给 Git Bash 的 `anx`，删掉旧的 `anx.cmd`；运行包里没有转发器时撤掉旧文件并报错（不会留下指向已清理运行环境的启动器）。卸载时 `anx.root` 一起删。每次运行的 `.bin/anx`（`anx_shim.write`）冻结版在 Windows 上也复制这个转发器，`anx.root` 第二行写这个核心本身。转发器由 `build_desktop.py --forwarder build`（Windows 默认）用 cargo 构建进运行包。
- **P3：会话助手和停止**。`--setup-system` 结束会话助手时，命令行既认旧的 `agent_nexus.session_helper`，也认新的 `\core\anx.exe session-helper`；`shutdown.rs` 的残留进程检查认冻结的 `anx.exe`、`anx-<名字>.exe`（按运行目录前缀匹配），macOS 上也找 .app 里的运行目录。
- **P3：macOS 从 .app 里直接运行**。冻结树作为 bundle 资源放在 `Agent Nexus.app/Contents/Resources/runtime/{core,builtins,tools,…}`，核心从那里启动（`bootstrap.rs` 的 `Layout::Bundled`），**不解压到数据目录**，也没有 `runtime/<tag>`；更新器整个替换 .app。exe 只内嵌运行包的 `SHA256.json` 和 `default-config.json`（`build_desktop.manifest_payload`：算运行包 tag、给新根目录第一份配置）。数据目录只有配置和数据；`<root>/bin/anx` `exec` .app 里的 `core/anx`（`owner_cli.bundled_program`，每次启动重写，跟得上移动过的 .app），.app 不在了只提示先打开 Agent Nexus、退出码 127，不会去运行解压在根目录里的旧运行目录或源码。按白名单清掉旧布局：根目录的 `tools/python`、`tools/uv-cache`、`tools/uv`、`.anx-env-ready`（核心启动前），以及核心应答后以前解压进 `runtime/` 的运行目录（有完成标记、`.tmp`、或名字以 `x.y.z` 开头的）和 `current`/`previous`/`.untrusted` 指针，`runtime` 空了才删目录；别的文件都不动。签名：`build_desktop.mac_runtime_resources` 先把运行包解到构建目录（保留权限），把其中的符号链接换成所指文件或目录的副本（`flatten_links`：Tauri 复制资源时不跟随链接、把每一项当文件复制，指向目录的链接会让打包失败；指到运行目录外或指向自身所在目录的链接直接报错），用和 .app 相同的身份由内到外签每个 Mach-O（`freeze.sign_macos`），再交给 Tauri 复制进 bundle（`bundle.resources` 映射到 `runtime/`）并封 bundle。只有 Developer ID 才加 hardened runtime 和 entitlements（库验证要 Team ID，ad hoc 和自签名证书都没有），`--timestamp` 也只在非 ad hoc 时加。构建后检查 .app 里有可执行的 `core/anx`。
- **P3：用户自装的 Python 插件**：uv 用运行目录里的 `tools/uv`（`supervisor.resolve_executable`：冻结时只用程序目录的 `tools`——便携版的程序目录就是根目录；源码运行用根目录的 `tools`），Python 和缓存在 `<root>/.anx/uv-python`、`.anx/uv-cache`（`logs.use_bundled_runtime`，冻结时不看根目录的 `tools/python`、`tools/uv-cache`）。插件的 `.venv` 指向的解释器已经不在了（`pyvenv.cfg` 的 `home` 不存在：以前装在被清理的运行目录里，或用户删了），启动前删掉这个 `.venv`，让 `uv run` 重建（`supervisor.repair_stale_venv`，插件日志里记一行）。
- **P3：没有代码签名证书的 Windows**：靠减少误报。PyInstaller 的 bootloader 在 CI 里从钉住的 sdist 编译（`freeze.py --bootloader-from-source`：`PYINSTALLER_COMPILE_BOOTLOADER=1`、`UV_NO_BINARY_PACKAGE=pyinstaller`；预编译的 bootloader 和大量恶意软件共用，最容易被报），不用 UPX，只用 onedir，每个 exe 都带完整的版本资源（转发器的由 `embed-resource` 生成）。`release.yml` 和 `ci.yml` 的 `installer-smoke` 用 `scripts/defender_scan.ps1` 让 Defender 扫冻结树和产物（`MpCmdRun -Scan -ScanType 3 -File <路径> -DisableRemediation`，先尽量更新特征库），有检出或扫描没完成就失败。GitHub 的 Windows 运行器把整个盘排除在 Defender 之外、关掉了云保护和压缩包扫描，这样的扫描什么也不查、永远通过，所以在 CI 里（`GITHUB_ACTIONS` 或 `ANX_DEFENDER_CI=1`）脚本先删掉路径和扩展名排除项、打开压缩包扫描和 MAPS（`SubmitSamplesConsent NeverSend`，不上传样本），再扫一个 EICAR 测试文件做金丝雀（由两半拼成，脚本本身不是测试文件）：没有检出（退出码不是 2）就失败；开发者自己的机器上什么设置都不改。签名留了空的钩子 `freeze.sign_windows`（`build_desktop.sign_windows` 也走它），以后接 SignPath。
- **P3：CI**。`release.yml`：Windows 先 `freeze.py --bootloader-from-source`、跑 `frozen_smoke.py`，再 `build_desktop.py --frozen build/frozen`（打运行包、构建转发器、NSIS），然后 Defender 扫描；macOS 两个架构（macos-26 arm64、macos-15-intel x64）各自原生冻结、冒烟、`build_desktop.py --frozen`。不再有单独的“运行包”步骤。`ci.yml` 新增 `installer-smoke`（windows-latest、macos-26，限时 90 分钟，冻结 45 分钟）：Windows 构建不签名的公开 NSIS 安装包，`/S /CurrentUser` 静默安装，检查 `runtime/<tag>/core/anx.exe` 和完成标记在、根目录的 `agent-nexus.json` 就是运行目录的 `default-config.json`、根目录下没有 `.venv`/`pyvenv.cfg`/`uv-cache`/`tools/python`，再启动装好的 `agent-nexus.exe`（它的 bootstrap，和用户双击一样）直到 `/api/ping` 报告冻结版、应答进程就是 `runtime\<tag>\core\anx.exe`，然后单独用这个核心 `serve`、经安装的转发器跑 `anx status`，再静默卸载；macOS 构建 ad hoc 签名的 .app，检查 `Contents` 里有冻结的核心，先以临时根目录（`ANX_ROOT`）启动 .app 本身直到 `/api/ping` 应答、应答进程在 bundle 里、根目录里没有出现 `runtime/`，再单独用核心 `serve` 到 `/api/ping`，最后 `codesign --verify --deep --strict`（`scripts/installer_smoke.py`，只用标准库）。`desktop-check` 用 `--stub-frozen` 的运行包，并跑转发器的单元测试。
- **P3 在这里验证不了的**（Linux 开发机）：Windows/macOS 的真实冻结和构建、NSIS 安装和卸载、Defender 扫描、codesign 和公证、Tauri 复制资源时是否保留权限和符号链接、`embed-resource` 调 rc.exe、bootloader 编译，都只在 CI 上跑；`cargo check --target x86_64-apple-darwin` 在 Linux 上编不过（objc2 的 C 辅助库），macOS 代码只靠 CI。

#### 9.5.2 Ubuntu 包就是冻结程序（P4）

`.deb` 装的就是冻结好的程序，用户机器上不复制、不建环境、不 `uv sync`（`scripts/build_ubuntu.py`，`packaging/ubuntu/`）：

- **布局**：`/usr/lib/agent-nexus/{core/anx + core/_internal, builtins/<名字>/bin/anx-<名字>, builtins/mcpkit（源码，只给用户自装插件做路径依赖）, tools/{uv, rg, muxi-p2p-agent}, default-config.json, SHA256.json, VERSION}`，加上 GTK 启动器自己的 `ubuntu_launcher.py`、`agent-nexus`、`startup.html`，远程窗口的 `remote_windows.py` 和它的画面库 `libanx_picture.so`（`desktop/picture`，同在 22.04 上编译，§22.14）；`/usr/bin/anx` 是指向 `../lib/agent-nexus/core/anx` 的相对符号链接，`/usr/bin/agent-nexus` 是启动器。程序树来自 `build_release.frozen_files`（和 Windows/macOS 同一套检查：没有 `.venv`、`pyvenv.cfg`、`agent-nexus.json`、`uv.lock`、源码），冻结树里的符号链接（`av.libs` 的库）原样进包。私有版的 `.private/` 也在程序目录里，启动器第一次启动时复制到根目录（目录 0700、文件 0600）。`SHA256.json` 覆盖程序目录里除启动器三个文件外的一切（链接按 `symlink:<目标>` 计）。
- **构建**：`freeze.py` 只能在目标系统上原生冻结，onedir 只能在构建时的 glibc 或更新的系统上运行，所以 CI 在 ubuntu-22.04 上冻结（包支持的最旧版本），`build_ubuntu.py --uv <Linux uv> --frozen build/frozen` 打包（`--no-portable` 只出 `.deb`；默认还出同样内容的便携 `tar.xz`）。核心不是 x86_64 ELF、`--uv` 不是 Linux uv、冻结树没有 `core/anx` 都拒绝。`make ubuntu` 用 `LINUX_FROZEN_DIR`（默认 `FROZEN_DIR`；在 Windows 上做全量构建时要把 Linux 上冻结好的树拷过来）。
- **启动器只剩 GTK 外壳**（发行版的 `/usr/bin/python3` + `python3-gi`，只用标准库和 gi）：`--serve`、`anx …`、`anx exec|devices|wait|kill|cp`（以调用者身份 `execve`，不经 sudo）都直接运行 `core/anx --root <根>`；`session` 运行 `core/anx session-helper`；`--serve` 把 `/usr/lib/agent-nexus/tools` 放到 PATH 前面。删掉了把程序复制进根目录的 `prepare`、`presync`、`runtime_projects`、`runtime_env` 和所有 uv 路径；`prepare` 现在只建根目录、第一次时把 `default-config.json` 写成 `agent-nexus.json`、复制私有版的 `.private/`、清掉旧版本的程序副本。系统服务模式的根仍是 `/var/lib/agent-nexus`（`paths.frozen_root`：没有 `--root` 的 `/usr/bin/anx` 在有 `.system` 标记时就用它）。
- **从旧版本迁移**（`ubuntu_launcher.retire_flat_copy`，第一次由冻结版启动时）：旧版本把程序复制进了根目录。只在根目录有 `.installed-version` 或 `.bundled-version`（旧启动器每次都写）、而且不是 git 检出（没有 `.git`）时动手——`ANX_ROOT` 指向开发目录时绝不删源码，按明确的清单删除：`agent_nexus/`、`mcpm/`、`.venv`、`builtins/`、`tools/{uv,python,uv-cache}`、`pyproject.toml`、`uv.lock`、`SHA256.json`、`.installed-version`、`.bundled-version`、`anx.ps1`、`anx.sh`，再加旧副本自己的 `SHA256.json` 列出的文件（README、`config/`、`schemas/`、`third_party/`、`tools/rg`……）和它们留下的空目录。永远不删 `agent-nexus.json`/`mcp-manager.json`、`secrets`、`plugins`、`plugin-data`、`.anx`、`wheels`、`.private`、`.system`、`migrated-from`；清单里的路径不能是绝对路径、不能含 `..`，路径上任何一级是符号链接就跳过（不会顺着链接删到根目录外面）。删之前把旧副本里内置插件的状态 `builtins/<名字>/logs` 移到 `plugin-data/<名字>/logs`；那里已经有了（冻结插件先启动过）就移到旁边的 `logs.migrated-<时间>`，永不随副本删掉。还有核心在为这个根应答（旧核心还在从副本里运行）时这次不删，下次启动再删。
- **内置插件的状态不在程序目录里**：冻结的插件所在目录就是安装的程序（Ubuntu 上只读的 `/usr/lib/agent-nexus`，macOS 上签了名的 .app，Windows 上下次更新就被清理的版本目录），所以 device 的 `logs/watchers.sqlite3`、`logs/audit.jsonl`、`runtime/control/…` 冻结时放在 `<根>/plugin-data/<名字>/`（`builtins/device/src/settings.py` 的 `state_root`；源码运行照旧在插件目录）。以执行账户运行插件时，`supervisor.plugin_writable` 只把 `plugin-data/<名字>`、`secrets/<名字>` 交给那个账户，不再 chown 冻结插件自己的目录。`frozen_smoke.py` 检查冒烟运行后冻结树里没有出现 `logs`/`plugin-data`/`runtime`，`frozen_files` 也不会把旧构建留下的 `builtins/*/logs` 打进包。
- **维护脚本**：`prerm` 在 `upgrade` 时 `systemctl stop agent-nexus.service`（dpkg 接下来要替换正在运行的程序），也停掉每个已登录用户正在运行的用户单元（`systemctl --user -M <用户>@ stop`，名单记在 `/run/agent-nexus/restart-users`，`postinst` 再把它们启动起来），`upgrade` 和 `remove` 时再结束其余从 `/usr/lib/agent-nexus` 运行的冻结进程（桌面直接启动的核心、会话助手、它们的冻结插件：先 TERM，最多等 10 秒再 KILL）——PyInstaller 每次导入都按路径重新打开自己的归档，dpkg 换上新文件后旧进程会按旧偏移读新文件而出错；会话助手由新的服务重新启动，桌面核心由应用内更新事先安排的监视进程重启；`remove` 时照旧先请核心撤掉写进各 CLI 的 MCP 条目再 `disable --now`；`postinst` 在已经设置过系统服务（`/var/lib/agent-nexus/.system`）时先 `systemctl start` 新程序，再照旧排一个 5 秒后的 `--setup-system`；`--setup-system` 发现已设置过、并且应答的是这个包的冻结核心（`/api/ping` 的 `frozen` 和 `VERSION` 一致）时不再重启，否则（从源码版升级上来、旧核心还在跑）重启服务，新的 `--serve` 再清理旧副本。新增 `postrm`：`remove`/`purge` 时 `daemon-reload`，`purge` 删除 `/var/lib/agent-nexus`（系统服务的配置、密钥、插件和数据，`apt purge` 就是要这个；每个用户自己的 `~/.local/share/agent-nexus` 不动）。公开版和私有版互相替换、共用这个根：换版本后被替换的那个留在 `rc` 状态，之后清除它时，只要另一个版本是 `ii`（`dpkg-query`）或 `/usr/lib/agent-nexus/core/anx` 还在，就不删。
- **应用内更新**（`agent_nexus/linux_update.py`）：`supported()` 要求 `dpkg-query` 报告 `agent-nexus` 或 `agent-nexus-private` 是 `ii`（复制到别处的程序、卸载未清除的包都不走 apt 更新）。有 systemd 时 apt 总在自己的系统临时单元里运行（root 直接，普通用户经 sudo / pkexec）：`systemd-run --unit=agent-nexus-update --collect --wait`，因为 prerm 在升级时停掉 `agent-nexus.service` 和用户的核心，apt 若在它们的 cgroup 里会被一起杀掉。不用 `--pipe`：apt 的输出会走只有核心在读的管道，核心被停掉后 dpkg 写输出时死于 SIGPIPE，包停在半安装状态；输出改写到 `<根>/.anx/logs/apt-update.log`（`StandardOutput=append:`，没有 systemd 时直接重定向到这个文件），失败时从这里取错误。桌面模式（没有活动的用户单元）在运行 apt **之前**用 `setsid` 起一个独立的监视进程：等 `dpkg-query` 报告新版本 `ii`（最多 30 分钟）后再重启桌面，因为核心自己会在 apt 过程中被 prerm 结束；安装失败或取消时它什么也不做。桌面模式重启时 `pkill` 的是启动器（`/usr/lib/agent-nexus/ubuntu_launcher.py`）和这个根的冻结核心（`^/usr/lib/agent-nexus/core/anx --root <根> serve`），不再是旧的 python 命令行。桌面窗口发现正在应答的核心不是这个包的版本（不是冻结版，或版本不同）时，先停掉它（用户单元 `stop`，再 `/api/manager/shutdown`），再启动新的。
- **验证**：`scripts/verify_ubuntu.py` 和 `verify_client_artifacts.verify_deb` 检查程序目录是冻结版（ELF 核心和 uv、`/usr/bin/anx` 的链接目标、没有 `runtime/`、没有 `.exe`、符号链接不出程序目录、`VERSION`、维护脚本和 `conffiles` 与仓库一致——以前的 `verify_deb` 只认 `control`/`md5sums`，和真实的包对不上）。`scripts/installer_smoke.py ubuntu` 在装好包的干净容器里检查核心、`/usr/bin/anx --version`、`agent-nexus --prepare` 写入默认配置、`agent-nexus --serve` 到 `/api/ping` 报告冻结版且 device 在运行、状态写在根目录的 `plugin-data`，以及第一次运行前后 `/usr/lib/agent-nexus` 的每个文件、权限、链接都没变。
- **在这台 Linux 开发机上实际做过的**：用本地冻结树（device 按上面的改动重新冻结）构建 `.deb`（约 131 MB），`verify_ubuntu.py` 和 `verify_deb` 通过；在 Ubuntu 24.04 上 `ANX_NO_SYSTEM_SETUP=1 dpkg -i` 真实安装，`/usr/bin/anx --version` 打印 0.8.47，`installer_smoke.py ubuntu` 通过（以 root 运行，5 秒到 ping，device 运行，程序目录不变）；以普通用户在一个模拟的旧副本根目录上 `agent-nexus --serve`：旧副本按清单删掉，配置、密钥、插件、`plugin-data` 保留，device 的旧状态移到 `plugin-data/device/logs`；`dpkg --purge` 删掉程序和 `/var/lib/agent-nexus`。没有 systemd 的环境里验证不了 prerm/postinst 的服务部分、`systemd-run` 更新和 22.04 的 glibc 下限，这些在 CI 的 `installer-smoke`（ubuntu-22.04）和 release 的 linux job 上跑。

### 9.6 自启（默认开启，托盘可以切换，登录时隐藏启动）

- 首次运行时，如果 `.anx/desktop.json` 里没有 `autostart_initialized`，就执行 `enable()` 并写入这个标记。之后完全尊重用户的选择，升级也不会把用户关掉的自启重新打开。
- 写入的位置是 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\Agent Nexus = "<exe>" --autostart --root <root>`，按用户写入，不需要管理员权限。
- **Linux**：`.deb` 安装 user unit `agent-nexus.service`（带 `[Install] WantedBy=default.target`）。postinst 不能代替用户执行 enable，所以首次运行 `agent-nexus` 时执行 `systemctl --user enable agent-nexus`；桌面会话另外写入 `~/.config/autostart/agent-nexus.desktop`。服务器场景提示执行 `loginctl enable-linger`。
- **macOS**：每用户的 LaunchAgent `~/Library/LaunchAgents/io.github.muxigame.agentnexus.plist`（`<app>/Contents/MacOS/agent-nexus --autostart --root <root>`，`RunAtLoad`），由 `autostart.rs` 写入和删除，只在下次登录时生效（不 `launchctl load`）；首次运行同样默认开启。数据根是 `~/Library/Application Support/AgentNexus`。见 §11.6。
- **私有版**：updater 固定 `off`，自启行为与公开版相同。私有版保留为只在本机构建的目标（决策 D3，§11.4）；分发给新设备时优先用公开安装包加邀请码（§11.5）。
- **`agentnexus://` 链接**：注册 `tauri-plugin-deep-link`（Windows 写 HKCU 的 URL 协议，不需要管理员权限），协议 `agentnexus://enroll?invite=<token>` 交给单实例的 `launch()` 处理，见 §11.5。

### 9.7 NSIS hooks（`nsis/hooks.nsh`）

从 0.8.78 起只有一种安装方式（`installMode: "perMachine"`，要管理员）：核心是系统服务。“仅为我安装”取消了：装在某个用户登录里的核心只能取到那一个登录的桌面，远程桌面（RDP）一断开就没有画面，也看不到锁屏、UAC 和登录界面。下文的“为所有用户安装”就是现在的安装方式。

旧的用户级安装自己转成系统服务，最多出现一次 UAC，没有别的提示：

1. 旧版本的更新器照常在没人看着的时候运行新的安装程序（`/S /R /UPDATE`）。安装程序的清单不要求提权（`RequestExecutionLevel user`），由 `.onInit` 决定：没有管理员权限、是更新、并且 `HKCU` 里登记着这个用户自己的安装，就原地更新（`$ForUser`），设备马上重新在线；其他情况用 `runas` 重新启动自己。清单里要求管理员不行：旧更新器会先停掉核心，再卡在没人点的 UAC 上，设备从此离线。
2. 原地更新时 `NSIS_HOOK_POSTINSTALL` 把安装程序自己留在 `%LOCALAPPDATA%\AgentNexus\system-setup.exe`，数据目录在别处的安装也一样。
3. 新核心（`agent_nexus/system_install.py`，由自动更新的循环每分钟看一次）在设备不忙、有人在用（一分钟内有键鼠输入，没锁屏，没有全屏程序）时，用 `ShellExecuteEx runas` 启动它，屏幕上只有 UAC 窗口。拒绝或没人理就继续按用户级安装运行和更新，24 小时后再问一次。核心不等安装程序结束：安装程序要等核心退出。
4. 安装程序这时有管理员权限：装到 Program Files，`--setup-system` 停掉用户级核心（每个用户的数据目录以窗口登记的 `active-root` 为准，没有登记才是 `%LOCALAPPDATA%\AgentNexus`：最早的安装把数据放在别处，默认目录里可能是很久以前的一份）、把配置、`secrets`、插件搬到 `%ProgramData%\AgentNexus`、注册服务、删掉用户级安装和它的登录启动项，最后以用户身份打开窗口，窗口删掉留下的 `system-setup.exe`。原来的数据目录保留。`%ProgramData%` 里若有以前卸载系统安装后留下的数据（没有 `.system` 标记），而用户级核心在那之后还用过并且已接入网关，就把旧数据移到 `replaced-<秒>`，用用户级的。

本来就有管理员权限的（关掉了 UAC，或内置 Administrator 登录）在第 1 步直接变成系统安装，没有任何窗口。

- `NSIS_HOOK_PREINSTALL` 和 `NSIS_HOOK_PREUNINSTALL`：停掉服务和各用户的窗口（`ANX_STOP_SYSTEM`，见下）。
- `NSIS_HOOK_POSTINSTALL`：执行 `nsExec::ExecToLog '"$INSTDIR\agent-nexus.exe" --setup-system'`，在安装器里完成原本首次启动才做的事——把内嵌的冻结运行包释放到 `runtime/<版本>-<hash8>/`（§9.5），再运行 `core\anx.exe self-check` 确认它能起来（§9.5.1）。不再建 Python 环境：P3 之前这里用随包的 Python 和 uv 缓存离线 `uv sync --frozen --no-dev --compile-bytecode`，写 `.anx-env-ready`，这些都已删除。进度显示在安装器的详细信息里；失败不中断安装，首次启动照旧补全。更新走同一个安装器，所以更新后打开也不用等。
- `NSIS_HOOK_POSTINSTALL` 最后还运行 `agent-nexus.exe --install-cli`（每次更新也运行，`cli_path.rs`）：把当前运行环境的 `bin\anx.exe`（原生转发器，§9.5.1）复制到 `$INSTDIR\bin`（内容相同不动，运行中的旧文件先改名再替换），旁边写 `anx.root`（数据根）和一个给 Git Bash 用的无扩展名 sh `anx`（关掉 MSYS 路径转换），删掉以前的 `anx.cmd`；转发器不写死运行环境，每次运行时读 `runtime\current`，更新换运行环境、清掉旧的以后照样能用。运行包里没有转发器时撤掉旧的 `anx.exe`、`anx`、`anx.cmd` 并报错。安装时运行环境还没准备好、没能加到 PATH 的，记 `CliPathPending = 1`，之后每次启动（核心应答后：仅为我安装时是窗口，为所有用户安装时是服务）由 `cli_path::refresh` 补上；已经设好的只重新复制启动器，用户自己从 PATH 里删掉的不会被加回；记录的 `CliPath` 和现在运行的安装目录不一致（仅为我安装和为所有用户安装之间换过、换了目录）而新目录里有安装程序放的 `anx` 时，跟到新目录：旧条目是我们加的就从 PATH 去掉，新目录按 `--install-cli` 重新设好（之前这种情况每次刷新都被跳过，`anx` 一直指向已被清理的运行环境）。`bin` 里只有这几个文件，不放 python、agent-nexus.exe，所以不会遮住别的命令。再把这个目录**追加**到安装范围的 PATH 末尾（仅为我安装：`HKCU\Environment`；为所有用户安装：`HKLM\...\Session Manager\Environment`，只有管理员能写的 Program Files），保留值的类型（REG_EXPAND_SZ）和 `%VAR%`，大小写和末尾 `\` 不同也算已有、不重复添加；在 `HKCU|HKLM\Software\AgentNexus` 记 `CliPath`，只有是我们加的才记 `CliPathAdded = 1`。PATH 在 Rust 里改而不在 NSIS 里改：NSIS 字符串约 1024 字符，长 PATH 会被截断。之后广播 `WM_SETTINGCHANGE`，新开的终端就能用 `anx`。`anx.exe` 不带 `--root`：`paths.default_root` 认出版本化运行环境（`runtime/<tag>/.anx-runtime-complete`），返回真正的数据根，不会把运行环境里随包的 `agent-nexus.json` 当成根。
- 为所有用户安装时的服务生命周期（`system.rs`、`service.rs`、`hooks.nsh`、`linux_update.py`），目标是更新以后服务一定在运行，不需要用户去“服务”里手动启动：
  - 停止：`NSIS_HOOK_PREINSTALL`/`PREUNINSTALL` 先请服务停止，最多等 60 秒；只有到时还没停的，才先清掉服务的失败重启操作（`sc failure ... actions= ""`），再结束 session 0 里的 `agent-nexus.exe`（连同核心进程树）。以前不等就 `taskkill /F /IM agent-nexus.exe`，会杀掉正在自己停止的服务，SCM 当成崩溃 5 秒后又把它拉起来，正好撞上安装。各用户的窗口（session 1 及以上）照旧直接结束。
  - 服务进程收到 Stop/Shutdown 只置一个标志并立即报 `STOP_PENDING`；启动核心（`bootstrap::start_core`）的每一步之间、等核心应答的 120 秒里、核心运行时、重启前的等待里都看这个标志，一秒内响应。以前 Stop 只是排进队列，启动核心时最多两分钟没人读：`--setup-system` 等停止超时后照样往下走，`sc start` 得到 1056 当成成功，之后服务才读到那个旧的 Stop 并以退出码 0 干净地停掉，SCM 的失败重启不会触发，结果什么都没在运行。停止时先请核心关闭（`/api/manager/shutdown`，读超时 5 秒）：有应答、或端口能连上（核心在监听只是忙，比如更新期间）都给满 25 秒正常退出；只有端口拒绝连接（核心还在启动、没开始监听）才 1 秒后结束进程树，不再空等 25 秒。
  - `--setup-system`：`stop_service` 必须等到 `STOPPED`（问两次，各等 45 秒，再不行就从 `sc queryex` 拿 PID 结束进程，期间关掉失败重启），停不下来就不改任何设置、返回错误。服务一旦被停下，之后无论哪一步失败（加固目录、释放/同步运行环境、写标记、注册服务）都先记下错误、照样启动服务，再返回错误。启动后等 `RUNNING`，10 秒后再确认还在运行，掉了就再启动，共三次。进度和错误带 UTC 时间戳追加到 `%ProgramData%\AgentNexus\.anx\logs\setup-system.log`（静默安装、更新任务里没人看得到 stdout；超过 1 MB 时旧的改名为 `.log.1`）。这个日志只在 `.anx` 已经只归 SYSTEM 和 Administrators 所有之后才写：之前的安装锁定过（HKLM 里的 `RuntimeProtected` 标记，卸载时清掉）就从一开始写，否则先缓存在内存里，等这次 `configure` 先创建并锁定 `.anx`（现在排在加固 `runtime`、释放运行环境之前）再一次写出。ProgramData 的继承权限允许普通用户抢先建 `AgentNexus\.anx\logs`（比如做成指向系统目录的 junction）或预置日志文件，提权运行的安装程序不能顺着它写、改名；路径上（根目录、`.anx`、`logs`、日志文件本身）有任何重解析点就只输出到 stdout。
  - `NSIS_HOOK_POSTINSTALL` 在 `--setup-system` 之后无论它报什么都再 `sc failure`（恢复失败重启）+ `sc start` 一次；安装中途失败（`.onInstFailed`，旧版本还在）时，如果是这个安装程序停的服务，也同样把它启动起来。
  - 核心自己的更新（`linux_update._apply_windows`）：建一个以 SYSTEM 运行的计划任务 `AgentNexusUpdate`，触发器是当天 00:00 的 ONCE（已经过去，不会自己触发），只用 `/Run` 启动一次。以前触发器设在两分钟后又 `/Run`，安装程序会跑两遍，第二遍在服务刚启动时又把它停掉。任务命令是 `cmd.exe /c "start "" /wait "<安装包>" /S /UPDATE & sc.exe start AgentNexus"`：安装程序没走到 post-install 就失败或被杀掉时，服务也会被启动。0.8.77 及更早的服务还会传 `/AllUsers`，新的安装程序忽略它。
  - 桌面 `--check-update` / `--apply-update` 只提交到同一数据目录的本机系统服务，服务不在或范围不符时不回退至桌面安装器。手工安装、卸载时由 Windows 请求管理员授权。
  - `startup.log` 每次启动核心时轮换并保留前两次（`startup.log.1`、`.2`），以前只留一份，更新里核心连着启动几次，出事的那次记录就被覆盖了。`[desktop]` 行带 UTC 时间戳。服务模式下 `start_core` 一开始就轮换，这次启动的说明（释放运行环境、出错原因）都在新的 `startup.log` 里，不会落到马上被改名为 `.1` 的上一份末尾。
- `NSIS_HOOK_PREUNINSTALL`（真正卸载，不是更新）：`--remove-cli` 只删除我们加的那个 PATH 条目和 `bin` 里的文件。`NSIS_HOOK_POSTUNINSTALL` 再删一次 `bin` 里的文件并 `RMDir "$INSTDIR\bin"`（卸载程序只删它自己装的文件）。
- 为所有用户安装时 `--setup-system` 在释放运行环境**之前**先建好 `runtime` 和 `tools`（`tools` 是 spawn_manager 加到 PATH 前面的备用目录），把它们连同里面的一切的属主改成 Administrators（`takeown /A` + `icacls /setowner`：属主自带 WRITE_DAC，否则用户事先建好或安装期间放进去的文件夹、文件可以被他改回可写），先 `/reset` 去掉显式 ACE，再设成 SYSTEM、Administrators 完全控制，Users 只读执行（ProgramData 继承的 ACL 允许任何用户在里面建文件，往 venv 里放 `.pth` / `sitecustomize.py` / DLL 就能以 SYSTEM 运行）。第一次做这件事时（全新安装、从没有这一步的版本升级、卸载后数据目录被重建）里面已有的内容都不可信：先递归收回整棵树的属主和权限（里面任何东西都不再能被普通用户改写），再整个挪走删除；整个挪不动（有文件正被使用）就逐项挪进 `<根>\runtime.untrusted-<pid>`（`tools` 同理，这个临时目录每次都新建，不用已存在的）再删。仍被占用、挪不动的项（典型的是旧运行环境 `runtime\<旧版本>`：用户长时间运行的 `anx exec`、插件还在用它的 python）**不原地删**（删一半对谁都没好处），只记进不可信列表：HKLM\Software\AgentNexus 的 `Untrusted_runtime` / `Untrusted_tools`（REG_MULTI_SZ，和 `RuntimeProtected` 放在一起，只有管理员能写；不放在目录里的列表文件，因为改 ACL 收不回普通用户在收回之前就打开的句柄，他可以通过旧句柄改写那个文件。非系统根仍是 `runtime\.untrusted` 文件，实际只在测试里出现），日志里点名是哪一项、被哪些进程（pid 和名字）占用，安装照常继续：照样释放、同步运行环境，照样启动服务。连临时目录 `<根>\runtime.untrusted-<pid>[-n]` 都建不出来（用户把这些名字都占了）时，目录里剩下的全部记进列表，同样继续；之后的重试遇到这种情况只记日志、保留列表。列表里的项永不再用——`install_runtime` 不复用它（连同 `<名>.tmp`），本版本自己的目录也在列表里时（同版本修复安装、旧副本仍被占用）改用 `<tag>-r2`、`-r3`……（`current` 写实际目录名，`anx.cmd`、`paths.default_root` 都按 `current` 走）；`current` 原来指向的不可信项不会变成 `previous`；`prune_runtimes` 不保留它们，空闲后删掉并更新列表。指针文件 `current`、`previous` 本身挪不动（有人开着它，可能通过旧句柄改写内容）时同样记进列表，但这次接管算没完成：不记 `RuntimeProtected`，报错点名（运行环境照样准备、服务照样启动，下次安装再整体接管）；列表里的 `current` 的内容一律不信——`install_runtime` 每次都用新文件改名覆盖它（`current`、`previous` 平时也都这样写，从不原地改写，旧句柄只能碰到旧文件），覆盖成功才从列表去掉，覆盖不了这次照样从自己选的目录启动（`start_core` 不按 `current` 走）；它还在列表里时 `prune_runtimes` 什么都不删（它会按 `current` 决定保留谁），服务也不刷新 PATH 上的 `anx`（`cli_path` 按 `current` 复制启动器）；列表里的 `previous` 空闲后直接删掉。`tools` 里还有不可信项时，`spawn_manager` 不再拿根目录的 `tools` 当 PATH / uv 的备用目录（版本化布局里运行环境自己的 `tools` 本来就在）；之后每次 `--setup-system` 也再挪一次列表里的项，并清掉以前没删完的 `*.untrusted-*` 临时目录（跳过重解析点）。释放新运行环境一律先解到 `<名>.tmp` 再改名，`.tmp` 或没有完成标记的同名目录删不掉时不往里解、不改名过去，换下一个名字。接管做完（含有项记进列表的情况）就在 HKLM\Software\AgentNexus 记 `RuntimeProtected=1`（只有管理员能写；数据目录里的标记文件可以被人预先放好），以后的更新不再整体清理；指针被占用时不记（见上）；列表写不进去时也不记、报错，而且这时目录里可能留着没记进列表的不可信内容，安装**不**在安装阶段准备运行环境（照样启动服务；HKLM 对管理员写不进去实际上不会发生）。卸载（`--remove-system`）时删掉这个值和两个列表。以前这一步遇到占用就整体失败（“无法清理 …\runtime（请关闭正在使用它的程序后重试）：拒绝访问 (os error 5)”），每次更新都失败、标记永远记不上、安装时不准备运行环境，服务首次启动才花几分钟建 venv。递归收回属主和权限（`takeown /R`、`icacls /T`）只在第一次接管时做：记上 `RuntimeProtected` 之后，`runtime`、`tools` 本身带可继承的只读授权，之后释放进去的新运行环境创建时就继承了，每次更新只核对这两个目录本身（属主和授权，不遍历）。以前每次更新都对 `runtime` 下所有保留的运行环境（几万个文件）递归做两遍，0.8.40 在一台电脑上让安装多花了约 8 分钟，这期间服务一直没起来。
- 加固之前 `--setup-system` 先结束我们自己的会话助手（核心在每个用户会话里启动的 `core\anx.exe session-helper`，P3 之前是 `python -m agent_nexus.session_helper`）：只结束可执行文件在 `<根>\runtime\` 下、命令行里有 `agent_nexus.session_helper` 或 `\core\anx.exe session-helper` 的进程，用户从运行环境里跑的 `anx exec`、插件不动；新核心启动后会重新拉起会话助手。
- macOS 没有安装程序：客户端每次启动写 `<root>/bin/anx`（先 `exec` .app 里的 `Contents/Resources/runtime/core/anx`，§9.5.1；.app 不在了才读 `runtime/current`；都找不到时提示先打开 Agent Nexus，退出 127），本机控制台“设置 → 终端里的 anx”把登录 shell PATH 上已有的 `~/.local/bin`、`~/bin` 里的 `anx` 链接到它；都不在 PATH 上时用 `~/.local/bin`，并在 `~/.zprofile`（zsh）或 bash 读的第一个启动文件里加一段带标记的 `export PATH="$HOME/.local/bin:$PATH"`（`agent_nexus/owner_cli.py`）。不写 `/usr/local/bin`：脚本和它启动的运行环境都在这个用户自己可写的数据目录里，系统目录里的链接会让其他账户（包括 `sudo anx`）运行这个用户控制的代码。只替换或删除指向我们脚本的符号链接和我们自己的 PATH 段，别人的 `anx` 不动。macOS 没有卸载程序：删除应用不会移除链接，控制台的“移除”会（连同 PATH 段）；之后再运行留下的 `anx` 会提示 `rm` 哪个文件。Ubuntu 的 deb 带 `/usr/bin/anx`：指向冻结核心 `/usr/lib/agent-nexus/core/anx` 的符号链接（bootloader 经 `/proc/self/exe` 找到 `_internal`；§9.5.2），由 dpkg 管理，卸载时自动删除。系统服务模式下要写根目录的命令用 `sudo anx …` 或 `agent-nexus anx …`（后者自己加 sudo；`exec`/`devices`/`wait`/`kill`/`cp` 只连本机核心，不需要 sudo）。
- `NSIS_HOOK_POSTUNINSTALL`：删除 Run 值。
- 卸载时**不删除**数据根，提供一个“同时删除数据”的复选框，默认不勾选；命令行可以用 `anx purge`，需要确认。


### 9.8 打开窗口：没有多余的加载页，也没有空白页

运行环境（Windows 的 `runtime/<tag>/`，冻结版只需解压；macOS 直接用 .app 里的）由安装程序准备好（§9.7 的 `--setup-system`），正常打开不应该再看到“正在准备运行环境”。下面关于 `.venv`、`.anx-env-ready` 和 `uv run` 的几条是 P3 之前的做法，Windows 和 macOS 已经不用（冻结的核心报告的阶段数是 2：没有依赖同步那一步），现在只剩开发 checkout 走这条路（Ubuntu 自 P4 起也是冻结版，§9.5.2）。实现（`bootstrap.rs` 的 `StartupView`、`log_stage`、`installed_runtime`、`spawn_manager`，页面 `desktop/dist/index.html`）：

- **窗口等知道显示什么再打开**。用户打开应用（双击、开始菜单、托盘“打开”、`agentnexus://` 链接）时不再先开启动页：bootstrap 第一步只读配置、ping 一次核心（Linux、macOS 上端口拒绝连接几毫秒就失败；Windows 会重发 SYN、直到连接超时才放弃，所以 ping 的连接超时只给 150 毫秒，本机回环上真正在监听的端口不到 1 毫秒就连上）。核心已经在应答（为所有用户安装时的服务；仅为我安装时窗口进程重启过、核心还在）就直接打开控制台，中间不闪启动页；释放运行环境（新版本第一次启动可能要好几秒）、设自启、刷新 PATH 都在打开之后、另一个线程里做，这次启动随即结束——期间核心退出了，看门狗照常重启它（以前这几步做完之前看门狗调 bootstrap 会因为“正在启动”直接返回，窗口停在已经没人应答的控制台）；这几步出错记进 `startup.log`。核心没有应答时立刻打开启动页（从第一帧起就是带动画的加载视图，见下一条；以前要等释放运行环境、设自启、第二次 ping、启动核心之后才开窗口，用户点了好几秒没反应）；启动失败（包括 ping 之前的配置错误）也打开它显示错误。登录自启（`--autostart`）照旧只有托盘、不开窗口；自启正在拉起核心时用户点开，启动页立即打开。
- **启动页默认是加载视图，不是空白页**：从第一帧起显示应用图标（蓝色圆角方块、白色枢纽环和三个节点，SVG 内联在页面里）、“Agent Nexus”和一行状态（“正在启动”加三个依次闪烁的点）。图标的动画：中心环轻微收缩再弹回（网关发出），三个节点依次放大并向外扩一圈涟漪（设备逐个连上），方块外缘一圈光晕随之扩散，周期 2.4 秒；`prefers-reduced-motion` 时全部静止，图标就是静态图标。跟随系统浅色 / 深色，不加载任何外部资源。以前的“安静视图”前 1.5 秒什么都不显示，看起来像窗口卡住了。窗口在页面加载出来之前先刷成页面的背景色（`console_window.rs` 的 `STARTUP_BACKGROUND`，按系统主题取浅色 `#f5f7fb` 或深色 `#0d1117`，和 `index.html` 的 `--bg` 一致，有单元测试核对），WebView 初始化的那几十毫秒也不是白屏、深色模式下不闪白。核心通常几秒内应答，期间不出现步骤列表、日志，应答后同一个窗口直接导航到控制台。
  - **没有用独立的透明启动窗口**（`transparent: true` + `decorations: false` 的无边框小窗，核心起来后再开主窗口）：Windows 上 WebView2 的透明需要窗口和 WebView 两层都透明，部分显卡 / 远程桌面下会出现黑底或残影，无边框窗口没有系统阴影、不能拖动、点击会穿透透明区域；macOS 透明 WebView 要开 `macOSPrivateApi`；还要多管一个窗口的生命周期（托盘“打开”、链接、关闭和重开都要在两个窗口之间切换）。同一个窗口里的加载视图在三个平台上表现一致，出错时也在同一页原地显示。
- **启动页只有加载视图，没有步骤页**：不论快慢都只显示图标、名字和一行状态（payload 的 `message`，例如“正在准备运行环境”“正在安装所需依赖”），以前慢启动或超过 15 秒时切到的“完整视图”（五个步骤、已等待秒数、程序目录、日志尾部）已删除——它在 Ubuntu 上每次启动都会出现（启动器等待时总报第 3 步），在 macOS 上慢启动时也出现过。真正失败（`error`）时图标停止动画并变灰，状态行换成一句简短的“没能启动”和恢复提示，启动日志（`logs`）折叠在 `<details>` 里，需要时展开看。payload 只需要 `message`、`error`、`logs`；页面对旧字段（`stage`、`elapsed`、`root`、`detail`）一律忽略，桌面壳（`bootstrap.rs` 的 `progress`）和 Ubuntu 启动器（`ubuntu_launcher.py` 的 `progress`）都只发这三个。失败时简短原因取 `message`，若只是通用的“启动失败”则取日志第一行。
- **正常启动不做依赖同步，也不多启动一次 Python**：冻结的运行环境里没有 Python 环境要检查或建立，核心就是 `core/anx(.exe) --root <root> serve`，只此一条路径；旧布局留下的 `.anx-env-ready` 只在 bootstrap 的旧文件清单里被删除。
- **内置插件也不同步依赖**：冻结的内置插件的命令是 `{dir}/bin/anx-<name>`（scripts/freeze.py 写进随包的清单），直接启动，不经过 `uv run`；只有用户自己安装的 Python 插件还用随包的 `tools/uv`（Python 和缓存在 `<root>/.anx/uv-python`、`<root>/.anx/uv-cache`）。以前为旧 `.venv` 布局准备的 `bundled_launch` / `paths.env_prepared` 已删除。
- **核心一应答就切到控制台**：等待时每 200 毫秒 ping 一次（以前 1 秒；Windows 上一次被拒绝的 ping 再加最多 150 毫秒连接超时，所以实际约每 350 毫秒一次，以前约 1.5 秒），启动页按时钟约每秒更新一次、阶段变了立即更新（不按轮询次数数，Windows 上不会变成每 3 秒多一次）。状态“正在安装所需依赖”只在确实由 `uv` 建环境时才显示：用准备好的环境启动的核心自己的输出里出现 Installing / Downloading（比如装插件）不会改变状态行。
- **已释放的运行环境原样复用**。`install_runtime` 先找本版本已完整（有 `.anx-runtime-complete`）、不在 `.untrusted` 里的目录，`current` 指向的那个优先，找不到才往第一个空闲的名字里解包。以前它按 `<tag>`、`<tag>-r2`… 的顺序取第一个完整的或能放进去的：同版本修复安装时 `<tag>` 不可信、这个版本去了 `<tag>-r2`；核心应答后 `prune_runtimes` 删掉空闲的 `<tag>` 并把它从列表去掉；下一次启动（服务重启、重启电脑、开窗口）`<tag>` 空着又可信，就把整个运行环境重新解到 `<tag>`、`current` 指过去，而新目录里没有 `.anx-env-ready` 也没有 `.venv`，`uv` 重新建环境（启动日志里的 `Creating virtual environment ... Installed 90 packages`）。

节省的时间：已在运行时不再显示启动页（以前要先建一个 WebView 加载启动页、再导航到控制台）；冷启动少一次 Python 启动（约 1–2 秒）；发现核心应答平均早约 0.4 秒（Linux、macOS），Windows 上从约 1.5 秒一次变成约 0.35 秒一次，平均早约 0.6 秒，开窗口前的两次 ping 也从约 1 秒变成约 0.3 秒；修复安装后的启动不再重新解包、重建环境（以前每次服务重启都要几十秒到几分钟）；正常启动不出现任何多阶段加载页，只有几秒的带动画加载视图，没有空白页。

---

### 9.9 窗口的标题栏和菜单：每个平台按自己的习惯

同一套命令（`winbar.js` 的 `MENUS`），三种做法（界面细节见 ui-spec.md §1.8）：

- **Windows**：控制台窗口不用系统标题栏，像 ChatGPT 的 Windows 桌面版那样由页面画一条 40px 的窗口栏（侧栏开关、后退 / 前进、文件 编辑 视图 帮助 菜单、拖动区、窗口按钮）。Windows 应用的菜单本来就在窗口里。（Linux 上的 Tauri 窗口同样。）
- **macOS**：菜单放在系统菜单栏（Apple HIG 的全局菜单栏；编辑菜单用系统自带的项，⌘C / ⌘V / ⌘Z / ⌘A 在每个输入框里原生可用），窗口是 Overlay 标题栏、保留红黄绿按钮，页面只画一条拖动区放侧栏开关和后退 / 前进，不画菜单和窗口按钮，也不接快捷键（系统菜单接，不会执行两次）。
- **Ubuntu**（GTK 启动器）：真正的 `Gtk.HeaderBar` 加一个主菜单（GNOME HIG：标题栏放导航和主菜单，不放菜单栏；窗口按钮的位置跟随系统的按钮布局；移动、缩放、贴靠是合成器的事，Wayland 下也一样），页面什么都不画。

为什么不三个平台都用页面画的栏：macOS 的菜单不在全局菜单栏里、编辑菜单不是系统的，用起来就不像 Mac 应用（服务、⌘H、窗口菜单、帮助搜索都没有）；GNOME 下无边框窗口要自己实现拖动和缩放（Wayland 只从合成器知道的那次鼠标按下开始移动窗口），按钮布局（左 / 右）也要自己读，原生标题栏这些都现成。

- **窗口**（`console_window.rs` 的 `Chrome`，`window_shell.rs`）：Windows / Linux 上 `decorations(false)` + `shadow(true)`。tao 对无边框窗口自己做命中测试：带阴影时左右下三边用系统的不可见边框缩放、顶边由 `WM_NCHITTEST` 返回 `HTTOP`，所以仍能拖边缩放；Windows 11 上还有圆角和系统阴影（Windows 10 上是 1px 边线）。macOS 用 `TitleBarStyle::Overlay` + `hidden_title`，内容延伸到顶，保留系统的红黄绿按钮（`console_window::centre_lights` 让它们在 40px 的栏里居中，见 §22.10），页面不画窗口按钮。Windows 11 悬停最大化按钮弹出的贴靠布局（Snap Layouts）需要原生标题按钮，这里没有；Win+方向键、拖到屏幕边缘贴靠照常可用。孤立的生命周期验证示例（`examples/console_lifecycle.rs`）没有 `Chrome`，仍是系统标题栏。
- **页面怎么知道在桌面应用里**：窗口的初始化脚本（`window_shell::bridge_script`）在页面脚本之前定义 `window.__ANX_DESKTOP__`，只在顶层框架、只对启动页（`tauri://localhost` / `http(s)://tauri.localhost`）和本机回环的 http 控制台定义；它只是告诉页面“在桌面应用里”，本身不授予任何权力。
- **谁能调用窗口操作**：页面只能调一个应用命令 `window_shell(action, value)`，动作是固定的枚举（`state`、`minimize`、`toggle_maximize`、`close`、`start_dragging`、`toggle_fullscreen`、`zoom`（钳到 0.5–2）、`open_data_dir`、`open_log_dir`、`open_homepage`、`quit`、`menu_state`（0–47 的整数，只改原生菜单的勾选和可用状态）），不接受页面给的路径、URL 或脚本：数据目录取 bootstrap 找到的根目录，日志目录是其中的 `.anx/logs`，主页是常量 `https://github.com/muxigame/agent-nexus`，退出走托盘同一个 `quit`。访问控制交给 Tauri 2 的 ACL：
  - `build.rs` 给应用命令声明了 ACL 清单（`AppManifest::new().commands(&["window_shell"])`），于是没有能力（capability）的页面一律调不到它（Tauri 2.11 对远程来源本来也要求能力，这里本地页面也一样）。
  - `capabilities/startup.json`：只给本地的启动页、只给 `main` 窗口、只有 `allow-window-shell` 一项。插件（updater、process、autostart……）的命令没有授予任何页面，和以前一样。
  - 控制台由核心在 `http://127.0.0.1:<端口>` 提供，对 Tauri 是远程来源。打开或导航到控制台时（`console_window::open` / `navigate_if_open`）运行时加一条能力：`remote` 只有 `http://<host>:<port>/*`（`window_shell::console_pattern`：只认 http、`127.0.0.1` 或 `localhost`、端口照实际配置，IPv6 回环不加——URL 模式表达不了带方括号的主机），`local: false`，只在 `main` 窗口，只有 `allow-window-shell`。窗口跟着链接去了别的网站、或者本机别的端口上的页面（插件自己的网页），都没有这条能力，Tauri 在命令执行前就拒绝。
  - 命令自己再核对一次调用它的是控制台窗口（标签 `main`），而且窗口当前的页面是启动页或控制台**现在的**地址（`window_shell::may_call`）。Tauri 不能撤销已加的能力，所以运行中控制台换了端口（改了配置、命令行给了另一个回环地址）后，旧端口的模式仍在；这一步让旧端口上后来出现的别的程序拿不到窗口操作。
  - 已在 Linux（WebKitGTK）上端到端验证过：同一个窗口导航到本机另一个端口后直接 `invoke` 被拒绝，回到控制台的端口后通过 `__ANX_DESKTOP__` 调用被执行。单元测试核对模式只匹配那个来源、静态能力只有本地页面、页面会发的动作都认得而其他的不认。
- **窗口状态推给页面**：页面加载完、窗口大小变化（含最大化、全屏）、获得 / 失去焦点时，外壳 `eval` 设 `window.__ANX_WINDOW__ = {maximized, fullscreen, focused}` 并派发 `anx:window` 事件；页面据此切换最大化 / 还原图标、失焦时变淡。
- **拖动**：栏上空白处 `mousedown` 时调 `start_dragging`（和 Tauri 自带的 `data-tauri-drag-region` 同一个做法，系统接管拖动、贴靠），`detail === 2` 时调 `toggle_maximize`；macOS 在双击松开且没移动时才最大化。
- **启动页**也在这个窗口里，所以它有自己的拖动条和三个窗口按钮（`desktop/dist/index.html`，同样只在有 `__ANX_DESKTOP__` 时显示；macOS 只有拖动条，Ubuntu 的 `linux-gtk` 什么都不画）。从启动页进入控制台时用 `location.replace`（`console_window::replace_startup`，3 秒后仍在启动页就改用 `navigate`），启动页不留在历史里，后退回不到它；页面的后退在 Navigation API 说不能后退时也不动作。
- **窗口永远不会停在没有栏的页面上**：
  - 导航只跟随启动页、`about:blank` 和当前控制台的来源（`console_window::may_show`，`on_navigation`）；别的 http(s) 链接用默认浏览器打开，窗口不动。
  - 控制台加载完成时（`on_page_load` 的 `Finished`）如果核心的端口连不上（核心死了或正在为更新重启，WebView 显示的是自己的错误页），窗口回到启动页并显示“正在重新连接 Agent Nexus 核心服务…”；bootstrap 的监视线程下一次 ping 成功时（`console_window::recover`）回到控制台。核心被看门狗重启时 `ready` 本来也会导航回去。
  - 控制台来源上没有窗口栏的页面（核心回了错误而不是控制台）：初始化脚本里的兜底条（`window_shell::FALLBACK_BAR`；Ubuntu 的窗口有原生标题栏，不需要它）在加载 2.5 秒后仍没有 `.winbar` / `#winbar` 时放一条 32px 的灰条，可拖动、双击最大化，有重新加载 / 最小化 / 关闭；页面的栏出现就移除。
  - 核心没在应答时“重新加载”会先 ping。万一仍停在别处，Alt+F4、任务栏和托盘仍能关闭窗口。
  - Windows 上无边框窗口拖边缩放是读 tao 的实现得出的，还没在真实的 Windows 10 / 11 上跑过。
- **macOS 的菜单栏**（`app_menu.rs`，只在 macOS 上由 `Builder::menu` 安装；代码在所有平台都编译，以便在 Linux 上做类型检查和单元测试）：表 `MENUS` 列出六个菜单（Agent Nexus、文件、编辑、视图、窗口、帮助），`tests/test_winbar_ui.cjs` 核对它和 `winbar.js` 的 id、文字和 macOS 快捷键一致。系统自己的项用 `PredefinedMenuItem`（关于、服务、隐藏、隐藏其他、全部显示、撤销、重做、剪切、复制、粘贴、全选、最小化、缩放、前置全部窗口），窗口 / 帮助菜单交给 `set_as_windows_menu_for_nsapp` / `set_as_help_menu_for_nsapp`。菜单项 id 带前缀 `anx-menu:`（托盘的 `open` / `quit` 也会到全局的 `on_menu_event`）。点击后 `app_menu::dispatch`：打开数据 / 日志目录、项目主页、关闭窗口、全屏走 `window_shell::perform`（与页面调用的是同一个固定动作，没有新权力）；退出在窗口显示控制台时交给页面（先确认），否则直接走托盘的 `quit`；其余是页面命令，只在窗口当前就是控制台的来源时 `eval` `window.__ANX_RUN__("<id>")`——id 是表里的常量，用 JSON 字符串转义。Mac 上菜单栏在窗口关掉后仍在：此时页面命令记为待办（`MenuState.pending`，只留最后一个），`bootstrap::open_console` 像托盘的“打开”一样开窗口，控制台页面挂载时发出的第一个 `menu_state` 到达 `perform` 后由 `app_menu::page_ready` 执行它；控制台隐藏或最小化时先 `show` / `unminimize`。外观 / 风格的勾选只在命令立即执行时先按组勾上，待办的等页面报告。关于面板用 `credits` 放说明和项目主页（muda 的 `website` / `comments` 在 macOS 上不显示）。`window_shell` 对 `quit` 和 `menu_state` 返回 `null`（只发不收）。页面用 `menu_state` 报告外观 / 风格和能否后退 / 前进，`app_menu::sync` 据此勾选 `CheckMenuItem`、启用 / 禁用后退和前进；点外观 / 风格的项时先按组勾选（`CheckMenuItem` 点了会自己翻转）。**没在真实的 Mac 上跑过**：这里只能编译 Linux 和 Windows 目标，macOS 专属的几行（`Builder::menu`、两个 `set_as_*_for_nsapp`）由 `cfg(target_os = "macos")` 隔开。
- **Ubuntu**（`packaging/ubuntu/ubuntu_launcher.py`，GTK 3 + WebKitGTK 4.1）：窗口标题“Agent Nexus”，`set_titlebar` 一个 `Gtk.HeaderBar`（`show_close_button=True`，最小化 / 最大化 / 关闭按 `gtk-decoration-layout` 放）。左边：侧栏开关和 `linked` 的后退 / 前进（`Gtk.Button` 用 `set_action_name` 绑应用动作，可用与否随 `WebView.can_go_back()` / `can_go_forward()`，在 back-forward list 的 `changed` 和每次加载完成时更新）；右边：`Gtk.MenuButton`（`open-menu-symbolic`）弹出 `Gio.Menu` 模型的 popover。菜单与快捷键来自同一张表 `GTK_MENU` / `GTK_KEYS`（node 测试核对它们和 `MENUS` 的 id、文字、快捷键一致；Ctrl+W / Ctrl+Q 是 GNOME 自己的键）；每个命令是一个 `Gio.SimpleAction`（外观 / 风格是带字符串状态的单选动作），`set_accels_for_action` 设快捷键。缩放一组用 `display-hint: horizontal-buttons` 显示成一排按钮，中间显示当前百分比。
  - **按键先给页面**：GTK 默认在把按键交给焦点控件之前先匹配快捷键，那样 Ctrl+B 会从终端（tmux）里被抢走、Alt+← 会从输入框里被抢走。窗口的 `key-press-event` 在焦点是 WebView 时先 `propagate_key_event`：WebKitGTK 把按键异步送进网页，网页没用掉的键会再以一次新的 `key-press-event` 交回窗口（WebView 不再接它），这时再 `activate_key` 走应用快捷键；处理函数总是返回 TRUE，不让默认处理把同一个键再送进网页。F11 例外，任何时候都先是全屏。Alt+← / Alt+→ 也例外：WebKitGTK 的默认按键处理把方向键（带 Alt 也一样）当作自己用掉了，从不交回窗口，所以 GTK 的 `<Alt>Left` 快捷键在焦点是 WebView 时永远等不到它；这两个键由页面处理（`winbar.js` 的 `NATIVE_PAGE_KEYS`：GTK 模式下冒泡阶段的 `keydown`，跳过已 `preventDefault` 的、文本框和终端里的，调 `run("back")` / `run("forward")` 并 `preventDefault`）。GTK 的快捷键表里保留它们（键盘快捷键窗口和焦点不在 WebView 时用）。仓库测试 `test_ubuntu_keys_in_the_real_window` 在 Xvfb 里用真实的 GTK 窗口和合成按键事件验证：文本框里 Ctrl+B 触发侧栏开关，模拟终端（`keydown` 里 `preventDefault`）里 Ctrl+B 留给终端，文本框里 Alt+← 不后退，焦点在页面上时 Alt+← / Alt+→ 后退 / 前进，且应用动作 back / forward 没有再执行一次。
  - **命令去向**：新对话、新终端、查找、侧栏、重新加载、外观 / 风格、检查更新、复制诊断信息在页面里执行（`run_javascript` 调 `window.__ANX_RUN__(id)`，只在当前页是控制台时；启动页上不做事）；后退 / 前进（`go_back` / `go_forward`）、缩放（`set_zoom_level`，档位同页面，存进 `$XDG_CONFIG_HOME/agent-nexus/desktop.json` 的 `zoom`，启动时读回，只接受档位表里的值；不放数据目录，因为系统安装时它属于服务用户）、全屏、打开目录 / 主页（`Gio.AppInfo.launch_default_for_uri`）、关闭窗口、键盘快捷键（`Gtk.ShortcutsWindow`，由同一张表生成 GtkBuilder XML）、关于（`Gtk.AboutDialog`，版本取自核心的 `/api/ping`）、退出（`Gtk.MessageDialog` 确认后走托盘的 `stop`）由启动器自己做。
  - **深浅**：标题栏跟随应用的外观——深色 / 浅色时设 `gtk-application-prefer-dark-theme`，跟随系统时读 `org.gnome.desktop.interface color-scheme`。建窗口前先设一次（WebKitGTK 的 `prefers-color-scheme` 也由它来，启动页第一帧就对），应用持有一个 `Gio.Settings` 监听 `changed::color-scheme`，运行中切换系统深浅也跟上。外观 / 风格动作在会话总线上可见（`org.gtk.Actions`），参数只接受 `THEMES` / `STYLES` 里的值，别的忽略。页面怎么告诉启动器：WebView 有自己的 `UserContentManager`，user script 定义 `__ANX_DESKTOP__`（`shell: "gtk"`、`platform: "linux-gtk"`、`controls: false`），`call` 发 `window.webkit.messageHandlers.anx.postMessage(JSON)`；启动器只认 `menu_state` 一种消息。消息处理器对 WebView 加载的每个页面、每个框架都可见，所以每次启动生成一个随机令牌（`secrets.token_urlsafe`），只写进 user script（只注入启动页和控制台的顶层框架，在网址检查之后），留在闭包里不挂到 `__ANX_DESKTOP__` 上，每条消息带着它；Python 端用 `hmac.compare_digest` 核对令牌，并且页面是启动页（`file:///usr/lib/agent-nexus/`）或控制台自己的回环端口时才接受。注册消息处理器或建 user script 失败时页面照常工作，只是单选项和标题栏深浅只跟随菜单本身。
  - 窗口用 `decide-policy` 只跟随启动页和控制台，别的链接交给默认浏览器；控制台因核心不在而 `load-failed` 时显示启动页，每 2 秒探一次端口，通了就回到控制台；从启动页进入控制台用 `location.replace`。以前的网页窗口栏用到的东西（隐藏的标题栏部件、拖动 / `begin_move_drag`、推窗口状态、兜底条、窗口动作的消息）都已删除。
  - 在 Xvfb（X11，GTK 内置的 Adwaita 主题）下用真实窗口截过图：浅色 / 深色、主菜单展开、键盘快捷键窗口、关于对话框。**还没在 Ubuntu 的 GNOME 会话（Yaru 主题、Wayland）里看过**。
- 测试：`window_shell.rs` 与 `app_menu.rs` 的单元测试、`tests/test_window_bar.py`、`tests/test_winbar_ui.cjs`、`tests/test_ubuntu_lifecycle.py`。

### 9.10 P2P 直连和 Windows 防火墙（`firewall.rs`、`agent_nexus/p2p_firewall.py`）

问题：`muxi-p2p-agent.exe`（P2P 隧道代理，由 `p2p.py` 启动，监听打洞用的 UDP/TCP）第一次监听时 Windows 防火墙会弹出“允许访问”确认窗口，而防火墙规则按**程序路径**记。以前它从版本化运行环境 `runtime\<tag>\tools\` 直接启动，每次更新都是一个新路径，确认窗口每次更新后都会再弹（常被别的窗口挡住，没人点，直连就一直不通，退回网关中转）。

- **固定路径**：核心启动时 `p2p_firewall.launch_path` 把当前运行环境的 `muxi-p2p-agent.exe` 和旁边的 `msquic.dll`（只这两个，`FILES`）复制到 `<数据根>\tools\p2p\`，从那里启动。只在内容变了时复制（大小 + 修改时间相同即视为相同，修改时间不同再比 SHA-256）；先写 `<名>.new` 再改名替换，目标正在运行（运行中的 exe、已加载的 DLL 不能覆盖，但能改名）时先改名为 `<名>.old`（上一次的 `.old` 还被占用、删不掉时改用 `<名>.<pid>.old`，不放弃固定路径），下次再清掉。复制只在内容变化时发生（平时只比较大小和修改时间），所以在核心启动时做。复制失败就照旧从运行环境启动（服务会为这个路径补规则；用户自己运行的核心则会被再问一次）。`ANX_MUXI_P2P` 显式指定的程序、macOS / Linux / Android 都不变。单靠这一点，确认窗口就最多弹一次（之后路径不变，Windows 记得答案）。
  - 为所有用户安装（核心是服务，以 SYSTEM 运行代理）：这个目录在 `tools` 里，`tools` 已被 `--setup-system` 接管为只有 SYSTEM、Administrators 可写（§9.7），新建的子目录创建时就继承只读授权，普通用户不能往里放 DLL 或替换程序。`--setup-system` 每次（服务已停）先结束从 `tools\p2p\` 运行的代理进程，把整个旧目录挪进新建的 `tools\p2p.untrusted-<pid>` 删掉（挪不动就报占用者、不用这个目录），再新建、从当前运行环境复制，成功后才在 HKLM\Software\AgentNexus 记 `P2PProtected=1`；`tools\p2p` 在 `Untrusted_tools` 列表里、`tools` 是重解析点、接管没完成（没有 `RuntimeProtected`）时都不记。核心（`ANX_SYSTEM_SERVICE=1`）只有看到这个值才用 `tools\p2p`，否则仍从运行环境启动，绝不以 SYSTEM 启动普通用户可能放进去的程序。卸载（`--remove-system`）删掉这个值。
  - 用户自己运行的核心：`<数据根>\tools\p2p\`，以用户身份复制和启动；卸载、更新时 `shutdown.rs` 按 `tools` 结束残留进程（`PROGRAM_DIRS`）。
- **防火墙规则**：入站、允许、任何协议（QUIC/UDP 和 TCP）、所有配置文件，名为 `Agent Nexus P2P`，`program=` 固定路径（`netsh advfirewall firewall add rule name=... dir=in action=allow program=... enable=yes profile=any edge=no`；不需要 Teredo 边缘穿越，`edge=deferuser` 反而会再询问用户）。添加前先按**名字加程序**删除（`delete rule name=... program=...`），重复执行结果相同，也不会删掉同一台电脑上其他用户仅为我安装的同名规则。
  - **阻止规则**：Windows 自己的确认窗口没人点、或点了“取消”，都会给这个程序留下入站阻止规则，阻止优先于任何允许。所以添加允许规则时同时删除**程序正好是这个路径**的入站阻止规则，其他路径的同名规则不动。删除（`--remove-system`、`--remove-firewall`）删掉这个程序的**所有**入站规则。删除的规则名写进日志 / 输出。netsh 根本无法运行时返回错误，不记成“已删除”。
  - PowerShell 字符串里的路径一律用 `ps_literal`（`firewall.rs`）：单引号和 PowerShell 同样当作单引号的 U+2018–U+201B 都加倍。
  - 安装版（核心是服务）默认允许，不需要任何人点：`--setup-system`（已提权）每次都添加，结果写进 `setup-system.log`；此后服务每次启动代理前自己检查（`p2p_firewall.ensure`，由 `p2p.Daemon` 的 `prepare` 调用），规则缺失或有阻止规则时用 netsh 重建，正常时什么也不运行。`--remove-system` 删除。
  - 用户自己运行的核心（开发检出、0.8.77 及更早的用户级安装）：由用户在控制台“设置 → P2P 防火墙”点“允许 P2P 通过防火墙”：核心用 `ShellExecuteEx runas` 启动 `agent-nexus.exe --allow-firewall --root "<数据根>"`，Windows 弹出 UAC，等它结束拿退出码；拒绝授权（ERROR_CANCELLED）只提示，不重试。`--root` 明确传入，因为批准 UAC 的管理员可能是另一个账户，他的数据目录不是这个。只有这一次点击会请求授权，启动时不会自动、也不会反复提权。同一页还有“删除规则”（`--remove-firewall`）；有阻止规则时按钮仍是“允许…”，点它会一并删除阻止规则。`--root` 的值以反斜杠结尾时把结尾的反斜杠加倍（`CommandLineToArgvW` 规则），盘符根目录 `C:\` 不会变成 `C:`。等待提权进程最多 120 秒，超时（`WAIT_TIMEOUT`）返回 `pending`（“还在等待…稍后刷新”），不把仍在运行的 259 当成失败。
  - **旧副本留下的规则**：`--setup-system` 用 `firewall.rs` 的 `purge_stale` 删除其他路径的 `muxi-p2p-agent.exe` 留下的入站规则：任何用户 `AppData\Local\AgentNexus\` 下的（旧的用户级安装，每个版本一对）、本数据根旧运行环境里的、以及临时目录里程序已不存在的。别的软件自带的 muxi-p2p-agent、临时目录里还在的副本都不动。只删规则，不以 SYSTEM 删用户目录里的文件（可能被联接点重定向）。
  - 状态（`GET /api/p2p/firewall`）：直接读注册表 `HKLM\SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules`（每条规则一个字符串，普通用户可读，一千多条约 10 毫秒），看是否有启用的、名为 `Agent Nexus P2P`、程序是这个路径的入站允许规则，以及针对它的启用的阻止规则。设置页只在规则缺失或被阻止时显示“允许”按钮；服务模式下点它由服务自己改规则，不经过 UAC。`POST {action: allow|remove}` 需要控制台的 `X-ANX` 头；服务模式不能删除这条规则（409）。
- **不要在别人的电脑上从新路径启动测试用的代理**：每个新路径都会弹一次确认窗口，并留下一对阻止规则。测试时设 `MUXI_BIND_ADDRESS=127.0.0.1`（只监听回环，不触发防火墙）和 `MUXI_NO_PORT_MAP=1`（不碰路由器）。
- 测试：`firewall.rs`（路径、规则参数含 `edge=no`、`ps_literal`、清理旧规则的脚本、`.old` 被占用时改名、按内容复制、来源只取 `runtime\current` 指向的可信运行环境）、`system.rs`（`tools\p2p` 每次新建、旧内容不留，只结束固定目录里的代理）、`tests/test_p2p_firewall.py`（路径选择、规则解析、服务自己补规则且正常时不动、读不到规则时不动、只有服务会自动改、提权命令行和超时）。真实的 netsh 规则由 CI 的 `installer-smoke` 在一次性 Windows 上检查：安装后只有允许规则、旧副本的规则已清、别的软件的规则还在、阻止规则能被修掉、卸载后不留规则。UAC 流程（只有用户自己运行的核心会用）没有自动测试。

## 10. 版本管理

- **唯一版本源**：`agent_nexus/__init__.py` 中的 `__version__`。
  - pyproject 用 `dynamic = ["version"]` 加 `[tool.hatch.version] path = "agent_nexus/__init__.py"`。
  - `scripts/version.py set X.Y.Z` 改写 `__init__.py`、`desktop/src-tauri/Cargo.toml` 的 `[package].version`（同时更新 Cargo.lock），以及 `plugins/device/mcp-service.json` 的 version。
  - tauri.conf.json 不写 version。
  - `scripts/build_ubuntu.py:9` 原来的 `VERSION` 改为从 `__init__.py` 读取。
  - `scripts/version.py check` 在 CI 里校验以上各处一致；release 时还要校验 tag `vX.Y.Z` 与源码版本一致。
- 第一个版本是 **0.2.0**，大于现有的 0.1.0（Cargo、Tauri、Python）和 0.1.4（deb），updater 和 dpkg 的版本比较都能单调递增。
- 独立的版本线：mcpkit 用 `mcpkit-vX.Y.Z`；各插件在自己的仓库打 tag；契约有 `anx.device/1`、manifest v2、link-protocol v1（只追加 features；protocol 字段固定为 1，直到某个破坏性改动所有节点都已升级）；`gateway.sqlite3` 的 `schema_version` 为整数。
- 服务端 zip 改名为 `agent-nexus-gateway-<ver>.zip`，内含 `SHA256.json` 和 `deploy/gateway/upgrade.py`，这样 upgrade 脚本就不再只存在于仓库里。云端 release 目录从 `releases/<sha16>` 改为 `releases/<ver>-<sha8>`。`/healthz` 返回 `{"status","service":"agent-nexus-gateway","version","features","db_schema"}`。

---

## 11. R7：公开仓库、CI 与发布

### 11.1 公开前的清理

1. **公开仓库用全新的孤儿历史**（M13 修订：只有第一次是孤儿提交；之后 `make_public_branch.py` 每次刷新都以现有 `public` 末端为父提交，`public` 只前进不重写，推送无需 force，旧 `v*` tag 仍在其历史里）。基线 f343399 注明了 “local only, not for publishing”，`main` 和 `legacy` 分支都**永不推送**。从清理后的工作树执行 `git checkout --orphan public && git commit`。本地 `.git/config` 设置 `remote.origin.push = refs/heads/public:refs/heads/main`，再加一个 pre-push hook，拒绝推送 `public` 以外的分支（嫁接自 B）。
2. **清理清单**（已用 grep 核实，命中以下文件）：
   - 文档和配置：`README.md`（root SSH 和 IP，第 69 行附近）、`builtins/codex-mcp/README.md`、`config/server.workspace.example.json`。
   - 代码：`mcpm/enrollment.py:28-39`（写死的域名，改为构建期注入，见 §11.4）、`scripts/build_release.py:36-38`。
   - 脚本：§2 列出的那批迁到 ops 仓库；`probe_cloud_release.py`、`probe_cloud_concurrency.py`、`probe_ubuntu_cloud.py`、`verify_public_client.py` 改为参数化（`--url`），不再写死默认值。
   - **测试夹具**：`tests/test_build_pipeline.py`、`tests/test_cloud.py`、`tests/test_enrollment.py`、`tests/test_verify_client_artifacts.py` 中的域名统一换成 `hub.example.test`，enrollment 的白名单改为从测试注入。
   - `deploy_cloud_host.sh:5-6` 写死的哈希改为参数；`upgrade_cloud_release.py:59-63` 删除 e636183 特例，`assert` 改为显式的 `if/raise`；nginx 只保留通用的反向代理示例，不提同机其他服务和 443 分流。
3. **防护措施**：
   - `scripts/scrub_check.py`：规则包括 IPv4（放行 127.0.0.1、0.0.0.0 和文档示例网段）、`root@`、私有域名和用户目录名、`agent_prefix`、私有 enrollment 文件名、单文件超过 5 MB。**规则正文放在 CI secret `SCRUB_PATTERNS` 里，仓库里只放通用规则**，这样仓库中不会出现明文域名。例外写在 `.scrub-allow`，每条必须带理由。
   - 另外运行 gitleaks，并配一个 pre-commit hook。
   - 首次推送前人工检查 `git ls-files` 和 `git status --ignored`。按 CLAUDE.md 的要求，先看 `git status` 再 `git add`，**禁止 `git add -A`**。
4. **LICENSE**：核心仓库用 **Apache-2.0**（决策 D1，M0 已加）。`THIRD_PARTY_NOTICES.md` 继承 codex-mcp 的条目，并注明 OmniParser 和 ultralytics 是按需下载的 AGPL 依赖，不随包分发。

### 11.2 工作流

| workflow | 触发条件 | 内容 |
|---|---|---|
| `ci.yml` | push / PR | ① `hygiene`（ubuntu）：`version.py check`、`scrub_check`、gitleaks、`schemas/` 与 mcpkit 模型一致性检查、所有示例清单通过 schema、`private-guard`（工作区出现 `secrets/`、`.private/`、`build-enrollment.json` 就失败）② `python`（windows-latest 与 ubuntu-latest）：`uv sync --frozen && uv run pytest`，Linux 上包一层 `xvfb-run -a`，包含 `tests/compat` ③ `sdk`：两个平台跑 mcpkit 的 pytest，再对模板执行 `plugin new` 和 `smoke` ④ `device`（windows 和 ubuntu）：`plugins/device` 的 pytest，加上 conformance，Windows 专属工具只在 windows 上跑 ⑤ `console`：`node --test tests/test_console_ui.cjs`（包含 schema 表单的用例）⑥ `desktop-check`（windows）：用 `build_release.py runtime --stub-frozen` 生成只有冻结布局的 stub 运行包设置 `ANX_RUNTIME_ARCHIVE`，跑 `cargo check` 和 `cargo test`（bootstrap.rs 的单元测试），再跑 `desktop/anx-forwarder` 的 `cargo test` ⑥′ `installer-smoke`（windows-latest、macos-26、ubuntu-22.04）：真实冻结、构建不签名的安装包 / ad hoc 的 .app / `.deb`，静默安装、启动到 `/api/ping`、卸载，macOS 加 `codesign --verify --deep`，Windows 加 Defender 扫描（§9.5.1）；Ubuntu 在干净的 22.04 和 24.04 容器里 apt 安装、`/usr/bin/anx --version`、`agent-nexus --serve` 到 `/api/ping` 和 device 运行、`/usr/lib/agent-nexus` 一字节不变，再断网以普通用户启动（`ubuntu_offline_smoke.sh`）、在真 systemd 上由 postinst 建系统服务并加入网关（`ubuntu_headless_smoke.sh`；以前单独的 `ubuntu-package` job 合并到这里，§9.5.2） ⑥″ `frozen-smoke`（三个平台）：冻结后跑 `scripts/frozen_smoke.py` ⑦ `android-java`（ubuntu）：装 `platforms;android-36`，只放图标、不放 Python runtime（`assets/`、`jniLibs/` 为空），跑 `gradle -p android :app:assembleDebug`，检查 Java 与 manifest 能编译（真正的 APK 由 `release.yml` 的 `android` job 构建） |
| `release.yml` | tag `v*` | 校验 tag 与版本一致 → windows：`freeze.py --bootloader-from-source` 冻结、`frozen_smoke.py` → `build_desktop.py --frozen`（冻结运行包、`anx` 转发器、`cargo tauri build --bundles nsis`，使用 secrets `TAURI_SIGNING_PRIVATE_KEY` 和 `_PASSWORD`）→ `defender_scan.ps1`（§9.5.1）→ macos（每个架构先原生冻结、冒烟，运行包作为 bundle 资源进 .app；矩阵：`macos-26` 构建 Apple 芯片 `aarch64`，`macos-15-intel` 构建 Intel `x64`；`build_p2p_tools.py --rid osx-arm64|osx-x64` 从固定版本源码编出 MsQuic 和 OpenSSL 3.5，`cargo tauri build --bundles app,dmg`，产物 `agent-nexus_<v>_<arch>.dmg` 与带签名的更新包 `.app.tar.gz` + `.sig`；有 `APPLE_*` secrets 时做 Developer ID 签名和公证；没有时若有 `MACOS_SELFSIGN_P12` / `MACOS_SELFSIGN_PASSWORD` 就用项目自签名证书签名（见 22.1），都没有才 ad-hoc 签名并给 warning）→ android（`build_p2p_tools.py --rid linux-bionic-arm64`、`build_android.py wheels`、`build_android.py apk`，用发布密钥库签名得到 `agent-nexus_<v>_arm64.apk`；没有 `ANDROID_KEYSTORE_BASE64` 时整个 job 只给 warning、什么都不构建，发布照常进行；有密钥库却没有 `ANDROID_KEYSTORE_PASSWORD` 时在第一步就以 `::error::` 失败，不等到构建完才在 Gradle 签名时失败）→ feed：等 windows 和 macos 都完成后，`make_latest_json.py` 生成唯一的 `latest.json`（`windows-x86_64`、`darwin-aarch64`、`darwin-x86_64` 三个平台）。macOS 必须有两个架构的固定签名构建；矩阵不 fail-fast，但任一失败或被禁用（`ANX_RELEASE_MACOS=false`）会阻断 feed 与发布（§22.1）→ linux（ubuntu-22.04）：`build_release.py gateway`、`build_p2p_tools.py --rid linux-x64`、`freeze.py` 冻结并在断网容器里 `frozen_smoke.py`、`build_ubuntu.py --frozen`（只构建公开版，§9.5.2）、`verify_ubuntu.py`、22.04/24.04 容器里 `installer_smoke.py ubuntu`、断网启动和无桌面服务器两个冒烟→ `test_no_private_payload.py`：解开所有产物，断言不含 `.private/`、`enrollment.json`、`agent_prefix` → 生成 `SHA256SUMS` → `publish-oss`：经 GitHub OIDC 换取阿里云 STS（`aliyun/configure-aliyun-credentials-action`，仓库变量 `ALIYUN_ROLE_ARN`、`ALIYUN_OIDC_PROVIDER_ARN`，不存长期 AccessKey），`publish_oss.py` 把全部产物传到 `agent-nexus/releases/<版本>/`，逐个经公网地址核对大小，全部通过后才替换 `agent-nexus/latest.json`（预发布 tag 不替换）；同时照旧建 GitHub draft release 作为存档。updater 只读 OSS 上的 `latest.json`（`make_latest_json.py --base-url` 让其中的安装包地址也指向 OSS）。0.2.0 及更早的客户端读的是 GitHub 的 `releases/latest`，所以第一个改用 OSS 的版本还要在 GitHub 上 publish 一次，老客户端才能升级过来 |
| `deploy-gateway.yml` | workflow_dispatch，或 release 发布后手动触发；使用 environment `production`，需要 reviewer 批准 | secrets：`DEPLOY_HOST`、`DEPLOY_USER`（专用用户 `anx-deploy`：authorized_keys 设 `restrict`，sudoers 只允许执行 `/opt/agent-nexus/bin/anx-upgrade`）、`DEPLOY_SSH_KEY`、`DEPLOY_KNOWN_HOSTS`，可选 `GATEWAY_PROBE_TOKEN`。步骤：scp 服务端 zip 到 `/opt/agent-nexus/incoming/` → `ssh … sudo anx-upgrade --package … --sha256 …`（沿用现有逻辑：备份、校验、`uv sync`、`--check-config`、切换 symlink、重启、轮询 healthz，失败自动回滚）→ 在 runner 上探测 `/healthz` 中的 version 和 OAuth metadata。**不**使用 `verify_cloud_host.py` 作为门禁，因为它要求恰好 6 个 MCP 且 PC 在线 |
| `plugin-ci.yml` | `workflow_call`（可复用） | 输入：`os`（默认 `["windows-latest"]`）、`python`、`node`。步骤：checkout → setup-uv → `uvx --from "git+https://github.com/muxigame/agent-nexus@mcpkit-v0.2.0#subdirectory=sdk/mcpkit" mcpkit plugin validate .` → `uv run pytest` → `mcpkit plugin smoke .` → gitleaks。tag 触发时执行 `anx plugin pack`，把 zip 和 sha256 发布到插件仓库自己的私有 Release |

### 11.3 插件仓库的最小 CI

```yaml
# anx-plugin-<x>/.github/workflows/ci.yml
on: [push, pull_request]
jobs:
  ci:
    uses: muxigame/agent-nexus/.github/workflows/plugin-ci.yml@v0
    with: {os: '["windows-latest"]', python: "3.12"}
```

wecom、unity 等插件只在 windows 上跑；ones、jubian-go、payment 在两个平台上跑。

### 11.4 私有入网版：只在本机构建，永不进入公开 CI 和 Release（决策 D3）

- **保留**私有入网版，作为只在本机运行的构建目标（`scripts/build_private_desktop.ps1`，放在 `muxigame/agent-nexus-ops`）。公开仓库的 `ci.yml`、`release.yml` 里没有任何私有版 job，`private-guard` 和 `test_no_private_payload.py` 保证公开产物里不含私有载荷。
- `enrollment.py` 不再写死域名。入网地址来自本机的入网 profile（`.private/enrollment.json`），构建时写入 runtime 的 `.private/endpoint-allow`，运行时只接受其中列出的地址。公开代码里不含 token，也不含域名。
- `build_private_desktop.ps1 -Enrollment <vault>/repo/secrets/build-enrollment.json` 只在本机运行，输出到仓库外的目录。overlay 设置 identifier 为 `io.github.muxigame.agentnexus.private`、productName 为 `Agent Nexus Private`，updater 为 `off`。
- 公开路径 `anx enroll --file <profile.json>` 保留（公开安装包加入网文件）。给新设备分发时，**首选**下面的邀请码。

### 11.5 邀请码入网与每设备凭据（决策 D3，新增）

**生成邀请**（只有 owner）：网关网页控制台或本机控制台的“设备 → 邀请新设备”（本机控制台经 `hub_call device_admin {op:"invite_create"}`），CLI `anx-gateway invite create [--ttl 24h] [--label …] [--agent-id …]`。
- 邀请是**一次性**的，默认 24 小时过期（`invites.default_ttl_s`，上限 `max_ttl_s` 7 天）。网关只保存 secret 的 sha256（`invites` 表），明文只在创建时显示一次。
- 展示两种形式，内容等价：
  - 邀请码：`anx1.<base64url(json{"hub":"<public_url>","id":"<invite_id>","secret":"<32 字节随机>"})>`，自带网关地址，复制粘贴即可；
  - 链接：`agentnexus://enroll?invite=<同一个邀请码>`，另附二维码。
- 控制台列出未使用的邀请，可以随时作废。

**使用邀请**（公开安装包，首次启动）：
1. 根目录里没有 `cloud` 段、也没有私有 profile 时，首次启动的控制台显示“加入你的 Agent Nexus”页：粘贴邀请码（或点击 `agentnexus://` 链接自动填入），也可以选择“仅本机使用”跳过。
2. 设备向邀请里的 `hub` 发 `POST /enroll {invite_id, secret, hostname, device:{platform, os, arch, form}, agent_id?}`（HTTPS）。网关校验 secret 摘要、未过期、未使用、未作废，然后在同一个事务里把邀请标记为已使用。
3. agent_id：邀请里指定了就用它；否则用主机名转成的 slug，重名时加 `-2`、`-3`。不能用保留名（`hub`、`me`、`all` 等），也不能和 `agents` 映射里已有的 id 冲突。
4. 网关生成**每设备凭据**（32 字节随机 token），只存 sha256 到 `device_tokens`，明文只在响应里返回一次；`devices.enrolled_via='invite'`，`hostname` 记为设备自报值（决策 D6）。
5. 设备把 token 写入 `secrets/cloud/device-token`（`protect()`），在 `agent-nexus.json` 写 `cloud: {enabled:true, url, agent_id, token_secret:"cloud/device-token"}`，然后正常连接 `/ingress/{agent_id}`。
6. 失败时显示原因（过期、已使用、网关不可达），不重试同一个邀请。

**ingress 鉴权**：先按今天的 `agents` 映射（agent_id → 环境变量里的 token 摘要，cloud.py 的 ingress）校验；不在映射里的 agent_id 再查 `device_tokens`（未吊销）。两套并存，已有设备不需要重新入网。

**吊销**：设备列表里每台设备有“吊销”按钮（网关网页控制台和本机控制台都有；CLI `anx-gateway device revoke <agent_id>`）。吊销后：`device_tokens.revoked_at` 置位；网关立即关闭该设备的 ingress 连接（WebSocket close code 4401，reason `revoked`），之后的 hello 一律拒绝；设备端看到 4401 后停止重连，控制台显示“已被吊销，可用新邀请重新加入”。该设备上的地址标记为 ended，发往它们的未读邮件按 §8.11 走升级流程；固定到它的连接器显示为 `host_revoked`。按 `agents` 映射入网的旧设备，吊销按钮提示“需要从 gateway.env 删除该 token”（不在 0.2 自动改写 env 文件）。

**设备列表**（网页控制台和本机控制台共用）：显示名（可编辑备注名）、主机名、agent_id、在线状态、版本、入网方式、最后在线时间，以及“安装到此设备”（§6.11）和“吊销”两个操作。

**实现说明（M16，2026-11-10）**：
- 代码：`agent_nexus/invites.py`（编码、`POST /enroll`、ingress 校验、吊销）、`store.py` 迁移 4（`invites`、`device_tokens`，`devices` 增加 `version`、`revoked_at`）、`console.py`（控制台 API）、`gateway_admin.py`（`anx-gateway invite|device`）、`join.py`（设备侧）。网关新增特性 `invites/1`。
- ingress 顺序：`agents` 映射 → `device_tokens` → `agent_groups` 前缀。用**已吊销**的 token 连接时网关先 accept 再以 4401 `revoked` 关闭（直接拒绝握手只会得到 HTTP 403，设备分不清是吊销）；错误 token 仍是 1008/403。设备端（`agent.py`）收到 4401 后状态为 `revoked` 并停止重连。
- CLI 吊销直接改数据库；运行中的网关每 3 秒扫描一次，已无有效 token 的邀请设备会被以 4401 断开。
- 被吊销设备的 agent_id 可以被同一台机器用新邀请重新使用（不再加 `-2`）；仍有效的 agent_id、`agents` 映射里的 id、保留名都不能用。`agents` 映射现在可以为空（只用邀请码的网关）。
- `POST /enroll` 也接受整串邀请码 `{"invite": "anx1.…"}`；错误码：400 `invalid_invite`（格式或 secret 不对，未知 id 与错误 secret 不区分），410 `expired|used|revoked`，409 `agent_id_taken`，400 `reserved_agent_id`。
- 设备端写入 `cloud: {enabled, url, agent_id, token_secret: "cloud/device-token"}`，保留原 `cloud` 段的 `workspaces`、`mcps` 等键，去掉 `token_env`；`anx leave` / “退出网关”删除 token 并把 `enabled` 置为 false。

---

### 11.6 macOS 与 Android 客户端

| 平台 | 安装包 | 构建 | 自动更新 | 签名与缺省行为 |
|---|---|---|---|---|
| macOS Apple 芯片 / Intel | `agent-nexus_<v>_aarch64.dmg`、`agent-nexus_<v>_x64.dmg`（下载页按芯片分两项） | `release.yml` 的 `macos` 矩阵，每个架构一台对应的 runner（runtime 里有原生 CPython 和包）；`build_release.py` 在 zip 里保留 Unix 权限和符号链接，`bootstrap.rs` 解压时还原 | 与 Windows 同一套 Tauri updater：`latest.json` 的 `darwin-aarch64` / `darwin-x86_64` 指向 `.app.tar.gz`，`minisign` 签名（`TAURI_SIGNING_PRIVATE_KEY`）；Tauri v2 按 `<os>-<arch>` 选平台（先找 `darwin-aarch64-app`，再找 `darwin-aarch64`）。`auto_update.py` 照常调用 `agent-nexus --check-update` / `--apply-update`（`ANX_DESKTOP_APP` 指向 app 里的可执行文件），更新替换整个 `.app` 后重启 | 没有 `APPLE_*` secrets 时用自签名证书签名（`MACOS_SELFSIGN_*`，见 22.1；授权跨更新保留），再没有就只有 ad-hoc 签名；两者都未公证，首次打开要在“系统设置 → 隐私与安全性”点“仍要打开”；更新包由 updater 自己的签名校验，不受影响。`TAURI_SIGNING_PRIVATE_KEY` 缺失时与 Windows 一样让发布失败 |
| Android 10+（arm64） | `agent-nexus_<v>_arm64.apk` | `release.yml` 的 `android` job（ubuntu）：CPython 官方 Android 版、cibuildwheel 交叉编译的依赖、`linux-bionic-arm64` 的 P2P 工具（`libmuxip2p.so`、`libmsquic.so`） | 核心的 `linux_update.py`（Android 分支）从网关 `/api/downloads` 找最新 `.apk`，下载到 `<root>/.anx/updates` 并核对 SHA-256，写 `.anx/android-install.json`；应用（`Updates.java`）确认 APK 是本应用且 versionCode 更高后发通知、控制台打开时弹窗，经 FileProvider 交给系统安装程序（`REQUEST_INSTALL_PACKAGES`，首次需在“安装未知应用”里允许）。Android 一定要用户确认，所以 `auto` 模式在 Android 上是“自动下载、提示安装”。通知由 `CoreService` 在等待核心进程的循环里每 3 秒检查一次（`process.waitFor(3, SECONDS)`，不是一次阻塞到核心退出）。弹窗每个版本只问一次：点“稍后”后在应用运行期间不再主动弹出，从“安装未知应用”设置页或安装程序返回时才再问；设置页的“立即更新”写入新的 `asked_at`，应用见到后再问一次。自动轮次不重写已有的同一请求。流量计费网络（`ConnectivityManager.isActiveNetworkMetered`，应用写到 `.anx/android-network.json`）上自动轮次不下载 APK（体积超过 100 MB），等连上不计费网络再下；“立即更新”照常下载，已下载的包照常提示。装好后 `MY_PACKAGE_REPLACED` 重新启动核心 | 必须一直用同一个发布密钥库签名（secrets `ANDROID_KEYSTORE_BASE64`、`ANDROID_KEYSTORE_PASSWORD`，可选 `ANDROID_KEY_ALIAS`（默认 `agent-nexus`）、`ANDROID_KEY_PASSWORD`（默认同密钥库密码）），否则系统拒绝覆盖安装；没有密钥库时不发布 APK，有密钥库没有密码时发布失败 |

- 设备名：Android 上 `platform.node()` 总是 `localhost`，应用把“设置 → 关于手机”里的设备名（没有时用厂商 + 型号）传给核心（`ANX_ANDROID_DEVICE_NAME`），`join.local_hostname()`、`device_info` 的 `hostname` 和插件不在时的设备块都用它；`device_info.form` 为 `mobile`。
- 后台保活（Android）：目标是在不进厂商白名单的前提下，做到普通应用能合法做到的程度。微信、QQ 清理最近任务后仍在，是因为厂商（MIUI/HyperOS、ColorOS 等）把它们默认放进了白名单，Agent Nexus 做不到；它能做的是下面这些，全部是公开 API，不用双进程互拉、无障碍服务、无声音频这类手段。
  - **独立进程**：`CoreService`、Python 核心子进程、`BootReceiver`、`KeepAliveReceiver`、`KeepAliveJob` 都在 `:core` 进程里（`android:process=":core"`，服务 `android:stopWithTask="false"`）；控制台（WebView）在主进程。原生 Android 上有前台服务的进程本来就不会因为划掉卡片被结束，独立进程是为厂商的清理准备的：清理若只结束任务所在的进程，核心不受影响；代价是多一个进程、主进程每次划掉都会被结束。小米/HyperOS 上是否有用尚未在真机验证。两个进程共享的状态放在 `files/keepalive/` 的小文件里（SharedPreferences 跨进程不可靠）：`service.json`（状态文字、`:core` 的 pid、本次开机时间、安装时间、`running`），控制台的状态行从这里读，不再读 `CoreService` 的静态字段；`stopped`（主人停止）；`killed.json` / `seen`（意外被杀的记录和主人已看过的那一次）；`battery-asked`。
  - **意外被杀的判定**（被杀包括主人自己清理最近任务和强制停止，面板的提示不说是谁做的）：新的 `:core` 进程创建服务时，发现 `service.json` 里是另一个 pid 的 `running`、同一次开机（开机时间相差不到 1 分钟）、同一次安装（`lastUpdateTime` 相同），且主人没有停止过，就记一次被杀（时间取旧进程最后一次写状态，运行中至少每分钟写一次）。重启、应用更新、主人停止都不算。控制台见到新的被杀记录就自动打开“后台保活”面板。
  - **恢复途径**（主人停止后全部不生效）：`START_STICKY`（系统重启服务）；核心运行期间一直保持一个约 1 分钟后的重启闹钟、每 30 秒往后推（`KeepAlive.armWatch`，独立的 request code）：小米等手机的一键清理可能在 `onTaskRemoved` 送达之前就结束进程，这个闹钟那时已经登记好了，清理最近任务（不同于强制停止）不会取消闹钟，所以进程被杀后约一分钟内（非精确闹钟可能再晚一些）会响；`onTaskRemoved` 和系统停止服务（`onDestroy`）时再排一个 5 秒后的闹钟；两个闹钟都由 `KeepAliveReceiver` 处理，服务已经是前台服务就什么也不做，`startForeground` 被拒绝只在后台运行的服务会再启动一次以重新进入前台，启动被拒绝时 5 分钟后再试；`JobScheduler` 每 15 分钟的持久化看门狗（`setPersisted`，开机后仍在）；开机和更新后的 `BootReceiver`。闹钟只在不需要权限时用精确闹钟（Android 11 及以下，或已有精确闹钟权限），否则 `setAndAllowWhileIdle`；应用不声明 `SCHEDULE_EXACT_ALARM`。Android 12+ 不允许从后台启动前台服务，闹钟和看门狗能启动它，靠的是主人允许了“忽略电池优化”（豁免名单之一），所以首次打开时说明原因后请求一次 `ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`；被拒绝时 `startForegroundService` 的异常被捕获，等下一条途径再试。监督线程和核心子进程属于 `:core` 进程而不属于某个服务实例：系统停止服务（不是主人）时核心照常运行，下一个服务实例接手同一个监督线程，不会再起第二个核心抢端口；状态文件只在服务实例存在时由监督线程写入，每次写用唯一的临时文件名并在进程内加锁。
  - **主人停止**：通知上的“停止”和面板里的“停止服务”发 `ACTION_STOP`，写下 `stopped`、取消闹钟和看门狗；之后开机、更新、闹钟、看门狗、打开应用都不会再启动它，只有主人点“启动”。控制台设置页的“退出”只结束核心，服务照旧会把它拉起（与之前相同）。
  - **“后台保活”面板**（原生界面，`MainActivity`）：从启动页按钮、通知的“后台保活”操作、`agentnexus://keepalive` 打开，被杀后自动打开。显示电池优化和通知权限的状态，按钮跳到厂商的自启动和省电策略页面（`OemSettings`：小米/红米 `com.miui.securitycenter` 的 `AutoStartManagementActivity`、`com.miui.powerkeeper` 的 `HiddenAppsConfigActivity`；华为/荣耀、OPPO/一加/realme、vivo、三星各自的页面），逐个尝试，`ActivityNotFoundException` / `SecurityException` 就试下一个，最后落到应用详情页；并说明怎样锁定最近任务卡片（HyperOS：最近任务里长按或下拉卡片 → 锁定）。应用读不到厂商的自启动开关，面板只能请主人自己确认。
  - **诚实的限制**：在小米等手机上，“一键清理”会结束应用的全部进程，自启动关闭时系统还会拦下闹钟、看门狗和粘性重启；开启自启动、省电策略“无限制”、锁定卡片之后，服务要么不被清掉，要么回来：`onTaskRemoved` 赶在被杀之前送达时约 5 秒，否则靠预先登记的闹钟约 1 分钟（取决于厂商实现，只能在真机上验证）。系统设置里的“强制停止”会取消应用所有闹钟和任务，Android 不允许任何应用自己恢复，要等主人再打开一次。看门狗的 15 分钟是 JobScheduler 的下限，应用待机分组较低时系统会进一步推迟。`REQUEST_IGNORE_BATTERY_OPTIMIZATIONS` 在 Google Play 上有用途限制；应用通过网关下载页分发，若以后上架 Play，需要按其政策说明用途。
- 发布检查：`test_no_private_payload.py` 像打开 zip 一样打开 `.apk`（包括其中的 `assets/runtime.zip`），像 `.exe` 一样逐字节检查 Mach-O 可执行文件（macOS job 把 `artifacts/agent-nexus` 也传进去，`.app.tar.gz` 里的同一个文件也会被查到）；`.dmg` 只按文件名检查，它装的就是 `.app.tar.gz` 里的那个 app。
- 下载页：`downloads.json` 和网关列表都不含更新包 `.app.tar.gz`；访问者是 Android 时主推 `.apk`，是 Mac 时主推 Apple 芯片版 `.dmg`，否则主推 Windows。

## 12. R8：线上切换方案（顺序与回滚）

### 12.1 门（gate）

| 门 | 内容 | 什么时候必须通过 |
|---|---|---|
| G0 | 兼容矩阵（§3.3）全部通过，包括“新 agent → legacy_mcpm 网关”的录制测试 | 任何阶段开始之前 |
| G1 | 本地全栈演练：`smoke_local_cloud.py` 的扩展版，在本机同时跑新网关、legacy 网关、旧 agent 和新 agent，覆盖全部组合，以及邮件、唤醒（用假的 claude/codex）和插件安装 | 阶段 2 之前 |
| **G2** | **网关回滚的端到端演练**：在云主机上用**现有的 legacy release**（`/opt/mcpmanager/current`）配一份测试配置，在 `127.0.0.1:8442` 起一个临时实例。试运行的新 manager（`pc-next`）通过 SSH 隧道连上去，跑一遍 §3.3 的“新 agent → 旧网关”断言（真实环境版） | 阶段 3（网关正式切换）之前；阶段 4、5 每升级一台设备之前，都要确认 G2 的结论仍然适用于该设备的版本 |
| G3 | 每台设备都跑过 `anx wake doctor` | 该设备开启唤醒之前 |
| G4 | 每个阶段的回滚步骤都实际演练过一次（网关回滚在 8441/8442 上演练） | 阶段 3 之前 |

### 12.2 阶段 0：冻结、备份、预检

1. 保险库自检：对照 README 清单，逐个比较 38 个副本与原件的 sha256（`anx secrets restore --vault … --verify-against <root>`，只读）。
2. **离开云主机的备份**（嫁接自 C）：在云主机上打包 `/etc/mcpmanager`、`/opt/mcpmanager/current`，以及 `/var/lib/mcpmanager`（`oauth.sqlite3` 用 `sqlite3 .backup` 导出），scp 到本机 `WorkSpace/mcp/backups/<date>/`。这个目录和保险库一样，不进任何仓库。
3. 盘点现状：通过 `workspace_list` 和 `mcplist` 记录三台设备的平台（**remote-2 是 Windows 还是 Ubuntu，在这一步确认**）、根目录、启动方式、运行中的插件和 `mcp-manager.json` 的 sha256；记录云端 release 的 sha；用 ChatGPT 和 Claude 各跑一次 `set_workspace → exec_command`，作为基线。
4. **并发 agent 预检**（手工执行；原计划的 `preflight.ps1` 没有做成脚本，评审 gap）：
   - 列出命令行或 cwd 位于 `WorkSpace/mcp` 下的 claude、codex、python 进程（不包括 manager 自己和它管理的服务）。
   - 检查两个 worktree 的 `git status`。
   - 检查 `WorkSpace/mcp` 下 10 分钟内被修改过的文件（排除 logs 和 sqlite）。
   - 在协作信箱 `WorkSpace/home/mail` 里留言，说明切换窗口。
   - 任何一项异常就中止，并列出明细，交给用户确认。
   - 阶段 2、4 开始前各再跑一次。

### 12.3 阶段 1：本地演练（G0、G1）

全部在本机完成，不影响线上。

### 12.4 阶段 2：并行试运行（嫁接自 C，但不改 nginx）

1. **网关试运行**：在云主机上把新 release 安装到 `/opt/agent-nexus`，unit 名为 `agent-nexus-gateway-trial`，监听 `127.0.0.1:8441`。配置由 `anx-gateway migrate` 生成，状态目录是 `/var/lib/agent-nexus-trial`，**使用 oauth.sqlite3 的副本**。`agents` 里只额外加一个 `pc-next`，它的 token 只写进试运行实例的 env。**不改 nginx。**
2. **本机试运行 manager**：
   - 安装 NSIS 版 Agent Nexus。因为 identifier 不同，它和旧的便携 exe 不冲突。
   - 执行 `anx migrate --from WorkSpace/mcp --to %LOCALAPPDATA%\AgentNexus-trial --port-offset 100 --agent-id pc-next --cloud-url ws://127.0.0.1:18441 --apply`。根目录**独立**，和 legacy 共用的只有 link 插件的代码目录，manager 端口为 8499，插件端口为 8500 起。
   - 建 SSH 隧道 `ssh -N -L 18441:127.0.0.1:8441 -L 18442:127.0.0.1:8442 <hub-host>`。
   - 插件：device 用新版；ones、jubian-go、payment、chrome-devtools、unity 用 link 模式，在偏移后的端口上运行。
   - **wechat 在试运行 manager 上禁用**，因为 UI 自动化发送是单实例的，不能让两个 manager 同时操作企业微信。
3. **验证**：
   - 在本机用 bearer 客户端（例如 Claude Code 临时连到 `http://127.0.0.1:18441/mcp`）验证：旧的 `set_workspace` 调用、`use_device`、device 工具、各插件的 `tooluse`、邮件往返、未读提醒（含错误路径）、claude 和 codex 唤醒、companion 唤醒、离线排队（停掉试运行 manager 后发信，再启动）。
   - 执行 G2：同一个试运行 manager 改连隧道 18442（legacy 临时实例），跑“新 agent → 旧网关”的断言。
4. **回滚**：停掉两个临时实例，卸载试运行版（数据根保留）。线上始终没有受到影响。

### 12.5 阶段 3：网关正式切换（窗口约 5 分钟）

> 实现：`scripts/cutover/gateway-cutover.sh`（含失败自动回滚）与 `gateway-rollback.sh`，用法见 `scripts/cutover/README.md`。2026-11-10 已在云主机上用 8441（试运行 unit 与 legacy release 的配置副本轮流扮演新旧网关）演练过切换、失败自动回滚与手动回滚（门 G4）。`anx-gateway migrate` 同时复制 `<config>/secrets`（OAuth 密码与 bearer）。

1. `systemctl stop mcpmanager-cloud`。从最新的 `/var/lib/mcpmanager/oauth.sqlite3` 再用 `.backup` 复制一份到 `/var/lib/agent-nexus/`（试运行期间旧网关上可能有新的 client 注册），media 缓存也一并复制。
2. 启用正式 unit `agent-nexus-gateway`，监听 `127.0.0.1:8440`，`public_url` 与原来相同：`systemctl disable mcpmanager-cloud && systemctl enable --now agent-nexus-gateway`。**nginx 不需要改动**，因为端口和路径都没变。停掉 trial unit。
3. 三台旧版设备（protocol 1，没有 features）会自动重连，URL 和 token 都不变。
4. 验证：`/healthz` 返回新版本；ChatGPT 和 Claude 的现有连接器**不需要重新授权**就能执行 `workspace_list → set_workspace → exec_command`；`device_list` 能看到三台设备；`mcplist` 中 MCP 齐全；`/media` 可用；邮件互发和未读提醒正常（这时设备还是旧版，唤醒会显示 `unsupported`，属于预期）。
5. **回滚**：`systemctl stop agent-nexus-gateway`，把 `/var/lib/agent-nexus/oauth.sqlite3` 用 `.backup` 拷回 `/var/lib/mcpmanager/`，以保留切换期间新签发的 token（两边是同一种 mcpkit schema），然后 `systemctl enable --now mcpmanager-cloud`。设备会自动重连。代价是邮箱数据在旧版里看不到；新库保留，再次切换时可以继续使用。
6. 观察 48 小时。

### 12.6 阶段 4：本机 pc-main（就地迁移）

1. 跑一遍预检，然后手工执行 §9.3 的完整停止流程（原计划的 `stop-legacy.ps1` 没有做成脚本）：requested 关闭 → 核实端口 8399-8408 已释放、没有残留的 breakaway 进程 → 必要时 taskkill。同时卸载阶段 2 的试运行版。
2. `anx migrate --in-place --from WorkSpace/mcp --apply`：在同一个根目录里生成 `agent-nexus.json`，`mcp-manager.json` 不动；业务插件用 link 模式指向 `mcp-manager/builtins/<x>`；device 用新 runtime 里的版本；复制 `watchers.sqlite3`；jubian 的明文密码转存到 secrets。
3. 启动 Agent Nexus。它会以 `pc-main` 的身份连接正式网关，wechat 也启用（空配置）。
4. 验证：所有插件都是 running；`device_list` 中这台设备的 features 齐全；企业微信 `get_messages`，并给文件传输助手发一条消息；G3：claude、codex、gpt 唤醒各做一次端到端测试；注销后重新登录，只出现托盘、不弹窗口；`/api/ping` 返回两个键。
5. 之后逐个把 link 插件换成从私有仓库 `anx plugin install`，再用 `anx secrets restore` 把 payment 的配置和二维码放回去，每换一个验证一个。
6. **回滚**：执行 `agent-nexus.exe --shutdown-manager`（§9.3），再双击 `mcpm-desktop.exe.lnk`。旧根和旧配置都没有动过。注意：新版的自启 Run 值要用 `--set-autostart=off` 关掉，否则下次登录时新旧两个版本会同时启动。

### 12.7 阶段 5：remote-1、remote-2（远程，一次一台，间隔 24 小时）

1. 前提：G2 结论适用于目标版本；这台设备的 Phase 0 盘点已经完成。私有插件在切换后由控制台设备列表的“安装到此设备”从 pc-main 中转安装（决策 D4，§6.11），远程设备不需要 GitHub 凭据；中转之前，旧插件目录照旧以 link 模式运行。
2. 通过网关，用该设备上 legacy 的 `exec_command` 投放切换包：setup.exe（来自公开 Release，核对 SHA256SUMS）、切换脚本和回滚守护脚本（计划中的 `anx-cutover.ps1`、`rollback-guard.ps1` 不在仓库里，执行这一阶段时按下面的步骤现写）。
3. **注册两个一次性计划任务**（嫁接自 B 和 C；用计划任务是因为切换过程会杀掉执行它的 exec 会话）：
   - `anx-cutover`（T+30 秒）：
     1. 静默安装 `setup.exe /S`。
     2. 执行 `anx migrate --from "%LOCALAPPDATA%\Roc\MCPManager\client" --apply`。私有版设备会带上 `cloud` 段和 `secrets/cloud/enrolled-agent`，`enrollment.py:20-21` 保证不会重新入网，**agent_id 和 token 都会保留**。
     3. 对旧 manager 执行 §9.3 的停止流程。
     4. 启动 `agent-nexus.exe --autostart`。
     5. 在 180 秒内轮询本机 `/api/cloud`，直到状态为 `connected`，并且收到带 features 的 ready（成功时写入 `.anx/connected.ok`）。
     6. 超时就**自动回滚**：执行 `--shutdown-manager`、`--set-autostart=off`，然后重新启动旧的 `mcpm-desktop.exe`。
     7. 结果写入 `%TEMP%\anx-cutover.json`。
   - `anx-rollback-guard`（T+15 分钟）：如果 `connected.ok` 不存在，而且旧 manager 也没有在运行，就执行同样的回滚。这一步兜住切换脚本自己中途退出的情况。
4. 验证：网关上 `device_list` 显示该设备的 `agent_version=0.2.x` 并带有 features；通过新 device 插件读取 `anx-cutover.json`；`anx wake doctor` 结果上报（G3）；之后删除 guard 任务。
5. 如果 remote-2 是 Ubuntu：`apt install ./agent-nexus_0.2.0_amd64.deb`，然后执行 `anx migrate --from ~/.local/share/roc-mcp-manager/client`，用 `systemd-run --user --on-active=30s` 运行同一逻辑的 `anx-cutover.sh`，guard 用 `--on-active=15m`。
6. **私有版的身份迁移要在演练里测试**（评审 gap）：在 M14 中，用一份私有版根目录夹具（`cloud.enabled=true`、`token_secret=cloud/enrolled-agent`、带 `.private/enrollment.json`）跑一遍迁移，断言 agent_id 和 token 引用都没有变化、没有触发入网、`.private` 没有被复制。
7. 回滚：由看门狗自动完成，也可以通过网关或在现场手动执行。

### 12.8 阶段 6：收尾（稳定 2 周后）

- `gateway.legacy_tools = "hidden"`。
- 连接器收编（M11 之后）：把设备本地的 http/sse 连接器逐个“迁移到网关”（§7.1），在网关上重新登录 OAuth 并调用一次验证，然后删除设备本地条目；stdio 的收编为“固定到本设备”。
- 删除 `/opt/mcpmanager` 下除最后一个 release 以外的内容（先归档到离开云主机的备份），旧 unit 文件保留一个月。
- 等所有插件都升级到 mcpkit 0.2 后，影子根目录机制自然不再使用。
- 旧根 `%LOCALAPPDATA%\Roc\MCPManager` 和 legacy worktree 在用户确认后删除。
- `MCPM_*` 回退和 `mcpm` shim 保留到 1.0。

---

## 13. 有序实施里程碑（每个都附验收测试）

| # | 里程碑 | 内容 | 验收测试 |
|---|---|---|---|
| **M0** | 仓库卫生与兼容夹具 | 清理 §11.1 所列；脚本迁出；`scrub_check`、gitleaks；冻结 `tests/compat/legacy_mcpm`；录制 legacy 握手和 catalog 夹具；`ci.yml` 的 hygiene 和 python 两个 job | `git ls-files` 中不含保险库 38 个文件对应的任何路径，也不含 §11.1 列出的命中项；scrub 和 gitleaks 无告警；现有 17 个测试文件在两个平台上全部通过；兼容矩阵中“新 agent → legacy_mcpm 网关”的基线组合通过（这时“新 agent”就是当前代码） |
| **M1** | 改名与 shim | `mcpm` 改名为 `agent_nexus` 并保留 shim；CLI `anx*` 及旧别名；`env.py`、`paths.py`；`/api/ping` 返回双键；`X-ANX` 头；mcpkit 0.2 支持两种文件名和 `ANX_ROOT` | `python -m mcpm.cli status` 与 `anx status` 输出一致；`python -m mcpm.cloud --check-config` 返回 0；只有 `mcp-manager.json` 的根目录能正常加载，且不会写入它；两个文件都存在时优先使用 `agent-nexus.json`；`MCPM_ROOT` 仍然生效并打印一次警告；旧 bootstrap 能通过 ping 拉起新 manager；Rust 单元测试中 `find_root` 能识别两种文件名 |
| **M2** | 版本单一来源 | `version.py set/check`；hatch 动态版本；Tauri 不写 version；Ubuntu 构建读取统一版本 | 改一次版本，所有位置同步；手动制造不一致时 CI 失败；tag 与版本不一致时 release 失败 |
| **M3** | 迁移与凭据恢复 | `anx migrate`（含 dry-run、in-place、port-offset、agent-id）；`anx-gateway migrate`；`anx secrets restore`；影子根目录；`watchers.sqlite3` 复制；明文密钥转存 | 用旧根夹具迁移后，`plugins.device`、`connectors`、`{"$secret"}` 都正确；**旧根所有文件的 sha256 和 mtime 都不变**；重复执行没有差异；restore 计划能逐条对应保险库清单，未映射的项会列出；目标已存在且内容不同时不覆盖；输出中不含任何凭据值；旧 mcpkit 插件通过影子根读到控制台写入的配置；私有版根目录夹具迁移后身份不变（§12.7 第 6 条） |
| **M4** | 网关演进 | 特性协商；`device_list` / `use_device` 及别名；`legacy_tools` 开关；Hub 的 mcp 别名解析；句柄持久化（SQLite）；`--check-config` 对未知键宽容；media 路由兼容；`hub_call` 通道；设备显示名与备注名（决策 D6） | 兼容矩阵全部通过；网关重启后旧 `workspace_id` 仍然有效；规则式 schema 快照通过；旧版 cloud.json 能通过 check；旧 agent 不会收到任何新方法；新 agent 连旧网关时不发送 `hub_call`；**显示名**：catalog 带 `device.hostname=<hostname>` 的设备，没有备注名时 `device_list`、`workspace_list`、`mail_who` 的 `display_name` 等于主机名；设置备注名后（网关 API 和 `hub_call device_admin` 两条路径各测一次），上述输出、`use_device` 返回值、未读提醒文本、唤醒提示词都显示备注名，`agent_id` 不变；`use_device(device_id=<备注名>)` 能路由；两台设备备注名相同时按名字调用返回带候选列表的错误；旧 agent（没有 hostname）显示 agent_id |
| **M5** | device 插件与能力契约 | 改名并加 aliases；`device_info`、`notify`、`file_*`、`agent_sessions`；catalog 中的 `device` 块；平台目录拆分；`anx device conformance` | 工具名和注解快照与 legacy codex-mcp 一致（只新增）；conformance 在 windows 上通过；ubuntu 上 `screen` 显示 `available:false` 并给出原因；`tooluse("x/workspace", "exec_command")` 通过别名路由；`media_get` 使用 `mcp:"workspace"` 仍能取到文件；对不具备能力的设备调用时，错误中包含能力名；`device_info` 返回 `hostname`；`notify(actions=[…], dry_run=true)` 在声明 `toast_actions/1` 的设备上通过 schema 校验 |
| **M6** | 邮箱核心与未读提醒 | store；`mail_*` 系列工具；身份绑定与重新附着；presence；`MailNoticeMiddleware`（两种失败形态、client_id 回退、计数器）；保留策略任务 | 两个客户端分别 `use_device(session_name=…)`：A 给 B 发信；B 调用无关的 `toolsearch`，结果最后一个 TextContent 以 `[agent-nexus 邮箱]` 开头，`_meta["agent-nexus/mail"].unread == 1`，structuredContent 中有 `_mail`；B 调用一个会抛 RoutingError 的原生工具，以及一个返回 ToolFailure 的直出设备工具，两个错误结果中都带提醒；带严格 outputSchema 的工具结果仍能通过校验；`mail_read` 之后提醒消失；`@device:x` 群组正确展开；网关重启后邮件、地址、句柄都还在；不带 workspace_id 的调用使 `notice_missed` 计数加 1；保留策略任务清理过期数据（用可注入的时钟：已读 90 天后删除，未满 90 天保留）；**发件人状态与撤回（决策 D9）**：`mail_status` 依次返回 `delivered` → `read`；收件人未读时 `mail_recall` 成功，收件人的 `mail_inbox` 和提醒里不再出现该邮件、`mail_read` 返回 `recalled`；已读后撤回返回 `already_read`；非发件人撤回返回 `not_sender`；群发时只撤回仍未读的收件人；**真实 ChatGPT 和 Claude.ai 的探测结果写入 `docs/compat-clients.md`** |
| **M7** | 唤醒与离线队列 | WakeDispatcher；`session_wake`、`session_probe` 反向 RPC；claude、codex、companion、notify 适配器；hook 集成；`wake_report`；`fallback_exec`；`anx wake doctor` | 用假的 claude/codex 脚本记录 argv 和 cwd：收件人 idle 时 1 秒内被唤醒，命令行与模板一致；active 时不唤醒；`probe.live=true` 时为 `skipped_active`；设备离线时为 `waiting_device`，重连后 2 秒内派发；连发 5 封邮件只产生 1 个 job；运行期间到达的新邮件在 report 之后触发第二次唤醒；收件人下一次调用使 job 变为 `acked`；ack 超时后重试，超过上限为 failed，并有系统邮件；旧 agent 为 `unsupported`；网关重启后 job 继续执行；假 chatx 收到 `POST /event`，`watch_event(evt)` 返回唤醒提示词；`max_thread_hops=2` 时第 3 跳只投递不唤醒；**权限模式（决策 D2）**：未设置时假 claude 的 argv 含 `--dangerously-skip-permissions`、假 codex 含 `--dangerously-bypass-approvals-and-sandbox`；地址设为 `full-access` 时 codex argv 含 `sandbox_mode="danger-full-access"` 与 `approval_policy="never"`；设为 `inherit` 时两者都不含任何权限参数；`permission_default` 和设备侧翻译表覆盖都生效；**未读升级（决策 D9，可注入时钟，阈值缩短到秒级）**：未读满 `rewake_after_s` 时恰好多一次唤醒（收件人 active 时也唤醒），重复扫描不再唤醒；满 `notify_owner_after_s` 时 `me` 的收件箱里出现一封 system 提醒，同一周期多封合并；满 `expire_after_days` 时投递变为 `expired`、相关 job 取消、发件人收到一封 system 邮件，`mail_status` 显示 `woken` 之后为 `expired`；中途 `mail_read` 后不再升级；网关重启后不重复执行已完成的级别；所有阈值设为 `null` 时对应一级不触发；**真机上 `anx wake doctor` 对 claude、codex、gpt 各通过一次，无人值守运行时没有出现交互提示** |
| **M8** | 插件平台 | 清单 v2 与 schema 生成；git、path、link、archive 安装；版本化目录与 `current`；更新失败自动回滚；卸载；配置页与 schema 表单；secret API；actions 与 status | fixture 插件从本地 bare 仓库安装后为 healthy；更新到一个健康检查必定失败的版本时自动回滚，数据保留，状态为 `update_failed`；卸载后数据保留，`--purge` 才删除；含 `../` 的压缩包被拒绝；缺少必填项时为 `needs_config` 且不启动；node UI 测试覆盖分组、下拉、文件夹、secret 字段；`GET config` 响应和 `agent-nexus.json` 中都找不到 secret 明文 |
| **M9** | mcpkit 插件工具链与六仓库拆分 | `plugin new/validate/smoke`；`plugin-ci.yml`；六个私有仓库；mcpkit 改为 git 依赖；§6.11 的设备间中转安装（`plugin_pack`/`plugin_install`、`relay_report`）与压缩包回退 | 每个插件仓库的 CI 都通过；在干净的根目录从 git URL 安装 6 个插件，全部 healthy；**wecom 在零配置、零 secret 的情况下变为 running，并能收发消息（真机）**；payment 经 `secrets restore` 恢复后可用；`smoke` 能发现缺少注解的工具；**中转安装（决策 D4）**：测试里起一个网关和两个临时根目录的 agent，A 已安装 fixture 插件、B 没有且**没有任何 git 凭据**（`GIT_ASKPASS`、凭据助手都置空）：从设备列表 API 发起“安装到 B”后 B 上为 healthy，锁文件 `source.type=relay`、`from=A`，sha256 一致；包里不含 A 的 `.venv`、`plugin-data`、`secrets`；网关状态目录中没有落盘任何插件文件；篡改一个分块时 B 拒绝安装；超过 `max_package_mb` 时拒绝；目标平台不符或对端是旧 agent 时返回可读错误；A 升级到新版本后 B 显示“从 A 更新”；真机上从 pc-main 向一台远程设备中转一次私有插件 |
| **M10** | 连接器（静态） | 网关单一注册表（`connectors` 表、`/api/connectors`、`hub_call connector_registry`）；网关内的 `ConnectorHost`（`hub/<name>`）；`run_on` 与 `connector_sync` 下发到设备；设备本地 `connectors` 与 `cloud.mcps` 的收编；headers、bearer、`{secret:}` 引用；shared 会话；`auto` 传输探测与 SSE 回退；`@name` 别名与 fingerprint 去重；`anx connector probe` | **云端托管（决策 D10）**：从网关 API 和本机控制台（`hub_call`）各添加一个本地 stub HTTP 连接器，两者写入同一个注册表、彼此可见；`run_on` 默认是 `gateway`；**所有设备都断开时** `hub/<name>` 仍出现在 mcplist 和 toolsearch 中，并能通过 tooluse 调用；只支持 SSE 的 stub 在 `auto` 模式下能连上；headers 被正确注入，密钥值不出现在 `GET /api/connectors` 响应和 catalog 里；**固定到设备**：stdio stub 只能选设备，经 `connector_sync` 下发后以 `<agent_id>/<name>` 出现，10 个句柄并发调用时只启动 1 个子进程，设备离线时显示不可用；旧 agent 上显示 `pending_device_upgrade`；设备本地已有的连接器显示为 `device-local`，“迁移到网关”后 fingerprint 相同、mcplist 只出现一次，`@name` 优先路由到 `hub` |
| **M11** | 连接器 OAuth | `ConsoleOAuth`（网关和设备两种回调）；网关域名上的固定回调 `/oauth/connectors/callback/<name>`；网关状态目录与设备 secrets 两种 token store；主动刷新；`needs_login` 状态；给 `me` 的系统邮件；static client 和 CIMD；resource 参数核实；真实服务探测 | 以 mcpkit PasswordOAuth 作为授权服务器：**网关托管的连接器**在网页控制台点登录后，DCR 注册的 redirect_uri 是网关 `public_url` 下的固定路径，回调完成后 `auth_state=ok`，token 文件在网关状态目录且权限为 0600，此后所有设备离线时仍能调用；state 错误或过期、以及未登录 owner 会话的回调都被拒绝；固定到设备的连接器走 loopback 回调，同样能登录（DCR + PKCE）后调用；把 access token 设为 5 秒有效期后能自动刷新；吊销 refresh token 后状态变为 `needs_login`，tool_call 立即返回可读错误，不会挂起，也不会弹出浏览器，`me` 的收件箱里出现一封带登录链接的系统邮件；**`docs/connectors-tested.md` 记录阿里云和 Cloudflare 以网关托管方式的实测结果，并各成功调用一次** |
| **M12** | 桌面 | NSIS；hooks；updater；autostart；argv 动词；`--shutdown-manager`（§9.3）；runtime 版本化；Linux user unit 与 XDG autostart；托盘角标与更新菜单（决策 D7）；`agentnexus://` deep link | **托盘图标单元测试**（`tray.py` 的合成函数，不需要真实托盘）：四种 `(connected, update_available)` 组合各生成一张图，已连接时右下角是绿点，有更新时左上角出现橙色向上箭头，两者不重叠，无更新时左上角与底图一致；菜单在 `desktop-update.json` 有版本时为“更新到 vX.Y.Z”，没有时为“检查更新”，文件变化后菜单刷新；**只在点击后安装**：发现新版本后不调用 `download_and_install`，直到执行 `--apply-update`；配置 `mode=auto` 时按 `notify` 处理并有 warning；在干净的 Windows 用户下：安装 → 注销再登录，只出现托盘，manager 在运行；托盘切换自启后 Run 值相应变化，升级后用户的选择保持不变；本地起一个静态服务提供 0.2.1 的 latest.json，`notify` 模式下点击更新：旧 manager 和插件全部退出、没有残留的 python.exe、没有 access denied、0.2.1 使用新的 runtime 目录启动；签名被篡改时拒绝安装；卸载后没有残留进程、Run 值被删除、数据保留；旧便携 exe 与新安装版可以同时存在；打开 `agentnexus://enroll?invite=…` 会把邀请码填进正在运行实例的入网页（没有运行时先启动）；Ubuntu VM 上重新登录后 user unit 在运行 |
| **M13** | CI、发布与部署 | `release.yml`、`deploy-gateway.yml`；`anx-deploy` 用户和 sudoers；`upgrade.py` 参数化；私有版放入 ops 仓库，只在本机构建（决策 D3） | 在测试 tag `v0.2.0-rc.1` 上：draft release 中有 setup.exe、.sig、latest.json、gateway zip、deb、SHA256SUMS，且**没有任何私有版产物**；公开仓库的所有 workflow 文件中不出现 `build_private_desktop`、`enrollment` 构建参数（静态检查）；minisign 验签通过；no-private-payload 测试通过；本机运行一次私有版构建，产物在仓库外，updater 为 off；deploy job 部署到阶段 2 的 8441 试运行实例上，probe 通过；人为制造 check-config 失败时自动回滚 |
| **M14** | 切换演练 | 阶段 0–2；门 G0–G4 | 每一个门都留有可复查的记录（日志和命令输出）；回滚演练都在 5 分钟内恢复 |
| **M15** | 正式切换 | 阶段 3–6 | 每个阶段的验证清单都打勾；切换后 48 小时内三台设备都带 features 在线；`events` 表中有统计出的唤醒成功率 |
| **M16** | 邀请码入网与每设备凭据（决策 D3，取代原来的可选 `cloud-main` 节点） | `invites`、`device_tokens` 表；`POST /enroll`；网页控制台、本机控制台与 `anx-gateway invite create` 三处生成邀请；首次启动的“加入”页；ingress 双重鉴权（`agents` 映射 + `device_tokens`）；吊销与 4401；设备列表 | 生成的邀请码解码后含 `hub`、`id`、`secret`，网关库里只有 secret 的 sha256；公开安装包（测试中为临时根目录的 manager）粘贴邀请码后完成入网：`secrets/cloud/device-token` 已写入、`agent-nexus.json` 有 `cloud` 段、连上 `/ingress`、`device_list` 中显示名为主机名；**同一邀请第二次使用被拒绝**；过期的、已作废的、secret 错误的邀请都被拒绝且不产生设备；两台主机名相同的设备得到 `-2` 后缀的 agent_id；保留名不能使用；按 `agents` 映射入网的旧设备照常连接（兼容）；**吊销**：在线设备的连接在 1 秒内以 4401 关闭，之后用同一 token 的 hello 被拒绝，设备停止重连，其他设备不受影响；吊销一台不影响同一邀请批次的其他设备；输出和日志中不出现 token 明文 |
| **M17** | 收件箱、`ask_user`、toast 与 PWA（决策 D11） | 收件箱页（本机控制台/桌面端/网关网页）；以 `me` 回复；`ask_user` 与 `asks` 表；`request_user_input` 并入；`toast`、`toast_dismiss` 反向 RPC 与 `ask_answer`；托盘“收件箱（N）”；网关 `/inbox/` PWA 与 OAuth 登录 | 发给 `me` 的邮件出现在收件箱线程中，所有声明 `toast_actions/1` 的在线设备（假的 device 插件）收到带 `link` 的 toast；在收件箱以 `me` 回复后，原发件人的地址被唤醒（假 claude 记录到 argv）；`ask_user(options=["a","b"], recommended="b")` 的问题卡片顺序为 b、a、其他；从 toast 按钮作答（`hub_call ask_answer`）后提问者收到 `kind=answer` 的邮件并被唤醒，其他设备收到 `toast_dismiss`；第二次作答返回“已回答”；`blocking=true` 在超时内作答时直接返回答案且不唤醒，超时则返回 `open`、之后仍以邮件送达；选项超过 3 个时 toast 只有“打开回答”；旧版设备收到普通 notify；`request_user_input`、`_async`、`_result` 的 schema 快照不变，网关可用时问题出现在收件箱，网关不可用时退回本机弹窗；**PWA**：未登录访问 `/inbox/` 被重定向到网关现有的 OAuth 登录，登录后 cookie 为 HttpOnly/Secure/SameSite=Strict；`manifest.webmanifest` 合法，service worker 不缓存 `/api/inbox/*` 响应；手机视口（375 px）下 node UI 测试覆盖线程列表、回复和问题卡片；没有企业微信或邮件桥接的配置项 |
| M18（可选） | 扩展 | 限制开关产品化；lite 节点注册（§14，复用 M16 的邀请码）；PWA Web Push | lite 节点用邀请码入网并在线 |

依赖关系：M0 → M1 → M2 → M3 → M4 → (M5 ‖ M6) → M7；M8 依赖 M3，可以与 M4–M7 并行；M9 依赖 M8（中转安装还依赖 M4 的 `hub_call`）；M10 依赖 M4 和 M8；M11 依赖 M10 和 M6（`needs_login` 系统邮件）；M12 依赖 M1 和 M2，可以与 M3 之后的工作并行；M13 依赖 M12；M16 依赖 M4，deep link 部分依赖 M12；M17 依赖 M5、M6、M7；M14 依赖 M4–M7、M12、M13；M15 的阶段 3（网关）只依赖 M4 和 M6（M7 不是前置条件，唤醒随设备升级生效），阶段 4 依赖 M5、M7、M8、M12（插件用 link 模式，**不依赖 M9 的拆仓**），阶段 5 还要求 M13，远程设备的私有插件在阶段 5 之后用 M9 的中转安装替换 link 模式。M16、M17 不是切换的前置条件，可以在 M15 之后上线。

---

## 14. 将来的 lite 节点注册与 token 轮换（只做设计，M18）

- 现状：`agents` 映射是 agent_id 到环境变量名，变量里存 token，比较的是 sha256 摘要（cloud.py 的 ingress）；`groups` 按前缀分组，供 portable 入网使用。M16 起另有 `device_tokens` 表（§11.5）。
- 注册：**直接复用 §11.5 的邀请码**（决策 D3）。控制台生成邀请时可以选“手机/边缘设备”，以二维码显示 `agentnexus://enroll?invite=…`；手机 App 扫码后调用同一个 `POST /enroll`，换取每设备 token，写入 `device_tokens`，不再改写 `gateway.env`，也不需要重启网关。
- 轮换：`device_tokens` 允许同一设备有两条未吊销的 token（新旧并存），`anx-gateway device rotate <id>` 生成新 token 并通过反向 RPC 下发给设备，设备确认后吊销旧 token。
- 推送唤醒：lite 节点在 hello 中声明 `push: {provider: "fcm"|"apns", token}`，网关的 `push` 适配器在节点离线时发送静默推送。

---

## 15. 主要风险

| # | 风险 | 缓解 |
|---|---|---|
| R1 | `session_probe` 只是启发式判断，如果误判为“不活跃”，`--resume` 会让正在交互使用的会话多出一个分支 | hook 上报提高准确度；每个地址只有一个活跃唤醒；`idle_after_s` 可以调；`skipped_active` 会记录 |
| R2 | resume id 选错（同一目录有多个会话） | 优先用 hook；`mail_who` 显示 `resume_source` 和置信度，可以人工纠正；自动命名的地址只有 resume id 才能唤醒，不按 workdir 续上“最后一个”会话 |
| R2a | 自动名按（设备，OAuth client，workdir）分配：同一目录并发的两个同类会话共用一个 client，重连后 `base` / `base-2` 可能互换，邮件落到另一个对话 | 复用前先认调用方自己的上一个句柄（属于当前持有对话，同一对话的重新绑定不算接管）；活跃的持有者不被抢；被接管的旧句柄失去邮箱身份，不能读、抢回或改名；接管时清掉前一个对话的 resume id 和标题；显式名不能抢别人的自动地址；需要确定身份时显式传 `session_name`（或带 `workspace_id` 改名）；文档写明 |
| R3 | companion 唤醒不保证送达（依赖 ChatGPT 的 DOM；有草稿时会放弃；30 秒超时；chatx 接受请求就算 delivered） | 以收件人的下一次调用作为 ack，超时后重试；提醒文本是兜底 |
| R4 | 无人值守的权限参数（跳过确认）意味着被唤醒的会话可以不经确认执行命令 | 这是用户要求的“先不设限”，默认 `bypass`（决策 D2）；每个地址可以改为 `full-access` 或 `inherit`；翻译表可以配置；设置入口只在控制台和 CLI，agent 不能通过工具参数修改 |
| R5 | 身份不设防：持有句柄，或者用同名同 kind 重新绑定，就能读取别人的邮箱 | 用户已接受；`acl.mode` 和 `bind_to_oauth_client` 已预留 |
| R6 | 失控循环消耗额度 | `max_thread_hops` 等开关默认关闭；`events` 统计；控制台显示每小时唤醒次数 |
| R7 | 无状态客户端不带 workspace_id，收不到提醒 | instructions 引导；client_id 回退；`notice_missed` 计数 |
| R8 | ChatGPT 对 structuredContent 和 `_meta` 的处理可能变化 | M6 实测并记录；`notice.structured` 可以切换 |
| R9 | OAuth 服务之间的差异（不支持 DCR、不接受 loopback、要求 CIMD） | static client、CIMD、headers 模式；M11 实测 |
| R10 | 连接器所在设备离线时不可用 | 远程连接器默认跑在网关（决策 D10），不依赖设备；只有固定到设备的 stdio/受 IP 限制的连接器受影响，`@name` 自动选择其他承载设备 |
| R11 | 远程设备没有 GitHub 凭据 | 不再需要：设备列表的“安装到此设备”经网关中转（决策 D4，§6.11）；回退为压缩包 |
| R12 | 每次桌面更新都要下载完整 runtime（约 34 MB 起） | 可以接受；插件不打包进去，体积会下降 |
| R13 | SmartScreen 警告（安装包没有 Authenticode 签名） | 用户决定不做代码签名（决策 D5）；首次安装点一次“仍要运行”；静默安装和 updater 更新不受影响 |
| R14 | 上游许可证（unity-mcp、wecom-reader）以及 AGPL 的 vision 依赖 | 插件仓库私有；AGPL 部分按需下载，不随包分发 |
| R15 | 公开仓库残留敏感内容 | scrub 是硬门；万一推送出去，**立即轮换** enrollment 和 agent token，不能只靠改写历史 |
| R16 | 网关是单进程 | Hub、调度器、中间件都假设单 worker；已持久化，重启是安全的；多 worker 不在本设计范围内 |
| R17 | 切换窗口内正在进行的调用会丢失 | 现状如此；邮件和 job 都已持久化 |
| R18 | 本机就地迁移期间，有其他 agent 在写 `WorkSpace/mcp` | 阶段 0、2、4 都跑 preflight；协作信箱留言；不使用 `git add -A` |
| R19 | 新旧两个版本的自启项同时存在 | 回滚步骤中明确执行 `--set-autostart=off`；新旧 identifier 不同，Run 值名也不同，可以分别检查 |
| R20 | 网关托管连接器后，第三方 MCP 的 token 集中在云主机上，网关被攻破会一并泄露 | 用户为 7×24 可用接受的取舍（决策 D10）；token 文件 0600、属主为专用用户；控制台只写不读；可以把敏感连接器固定到设备；离开云主机的备份（§12.2）同样包含这些文件，按凭据对待 |
| R21 | 邀请码在有效期内泄露，被别人拿去入网 | 一次性、默认 24 小时过期、只存摘要；设备列表能看到每台设备的入网时间和主机名，可以立即吊销（§11.5） |
| R22 | 网页收件箱/PWA 暴露在公网 | 复用网关现有的 OAuth 登录；cookie 为 HttpOnly/Secure/SameSite=Strict；service worker 不缓存邮件内容 |
| R23 | 插件中转把一台设备上的代码装到另一台设备上，来源设备被篡改时会扩散 | 安装前在发起的控制台显示来源设备、版本、commit 和 install steps，由用户确认；sha256 端到端校验 |
| R24 | 本机 MCP 不要凭据：登录这台电脑的任何用户（含 Windows 远程桌面会话）的任何进程都能用它，以这台设备的身份使用网关工具 | 与现有的 8399 控制台、8400 设备插件同一信任边界；设备凭据只留在客户端进程里，CLI 配置里不写任何秘密（比把 owner 令牌明文贴进 `~/.claude.json` 更好）；`mcp_local.peers = "accounts"` 只放行核心、执行账户和当前登录用户的进程；`mcp_local.enabled=false` 或网关的 `mcp_devices=false` 关闭；网关吊销立即生效。同一用户下的恶意程序不在防护范围内（§19.6） |

---

## 16. 评审 gaps_in_all 对照表

| 评审 gap | 本文的处理 |
|---|---|
| 旧 WorkspaceProvider 遇到 `mcp="device"` 或别名条目时的行为 | §3.1 已对照代码核实：`mcp="device"` 可以正常工作；别名条目会导致 mcplist 和 toolsearch 重复，所以默认不发；§3.3 用 `legacy_mcpm` 做录制测试 |
| 网关回滚的端到端测试 | §12.1 的 G2：用真实的 legacy release 在 8442 上演练，同时作为本地 compat 测试 |
| 可选 `workspace_id` 对客户端缓存 schema 的影响 | §3.4 的规则式快照；只允许追加可选参数 |
| 本机新旧版本共用根目录和端口、停止顺序 | 试运行使用独立根目录并偏移端口（§12.4）；§9.3 的五步停止流程，确认 breakaway 进程已退出 |
| 私有版设备迁移后不丢 enrollment/token | §3.1 已核实 enrollment.py:20-21；§12.7 第 6 条，以及 M3、M14 中的夹具测试 |
| 并发 agent 编辑共享根目录 | §12.2 第 4 条 preflight，阶段 2、4 开始前各跑一次 |
| 无人值守唤醒的参数 | §8.7 的模板（codex 参数已在本机核实）和按地址配置的权限模式（决策 D2，默认 bypass），`anx wake doctor` 作为真机验收 |
| 注销或锁屏时的唤醒 | §8.7 的状态表 |
| ChatGPT 和 Claude.ai 对提醒的实际展示 | M6 的实测项和 `docs/compat-clients.md` |
| 不带 workspace_id 时的身份回退和指标 | §8.6：client_id 回退加 `notice_missed`、`notice_fallback_used` 计数 |
| 阿里云和 Cloudflare 的真实鉴权行为 | §7.4 的 `connector probe` 和 M11 实测，实测前不下结论 |
| 远程设备安装私有插件的凭据 | §6.11 的设备间中转安装（决策 D4），远程设备不需要凭据 |
| 邮箱数据保留、附件、库大小 | §8.4 的保留策略、附件规则和容量估算；§8.11 的未读升级与 30 天过期（决策 D9） |
| lite 节点注册和 token 轮换 | §14，复用 §11.5 的邀请码 |
| Linux 和 macOS 的自启、私有版的更新 | §9.6 及 M12 的 Ubuntu 用例；私有版 updater 固定为 off |
| LICENSE 和测试夹具的泄露审计 | §11.1（夹具清单已经过 grep 核实），Apache-2.0（决策 D1） |

---

## 17. 用户决策（原 Open decisions；2026-11-10 已全部拍板）

> 本节只保留每个问题和最终结论的对照，**详细内容以文首“决策日志”为准**。原先列出的推荐默认值和备选方案已经失效，不再保留。

| # | 问题 | 结论 | 见 |
|---|---|---|---|
| 1 | 公开仓库的许可证 | **Apache-2.0**（M0 已加 `LICENSE`、`THIRD_PARTY_NOTICES.md`） | D1、§11.1 |
| 2 | 被唤醒会话的权限模式 | **按邮箱地址配置**：`bypass`（默认）\| `full-access` \| `inherit` | D2、§8.7 |
| 3 | 私有入网版以后怎么办 | **保留**，只在本机构建，永不进公开 CI 和 Release；**另加邀请码**入网、每设备凭据、可逐台吊销 | D3、§11.4、§11.5 |
| 4 | 远程设备怎么获取私有插件 | **修订（D4r）**：插件包保存在网关的插件库，控制台“安装到…”一键安装（原结论“经网关从已有该插件的设备中转”作废）；远程设备不需要 GitHub 凭据（PAT 方案作废） | D4r、§6.12 |
| 5 | 是否购买 Authenticode 代码签名证书 | **不做代码签名** | D5、§9.4 |
| 6 | 本文件以及设备 id 是否进入公开仓库 | 保留 `docs/design.md`，只用角色名（pc-main、pc-next、remote-1、remote-2）；主机名、IP 不写进本文。**M0 已执行** | 文首说明 |
| 6b | 设备显示名 | 默认取设备自报的主机名，控制台可设备注名，agent 处处看到备注名，`agent_id` 不变 | D6、§5.5 |
| 7 | 桌面更新策略 | 托盘绿点表示连接；有更新时另一角出现**橙色向上箭头**角标；右键菜单“更新到 vX.Y.Z”或“检查更新”；**只有用户点击才安装**（取消 `auto`） | D7、§9.2、§9.4 |
| 8 | 唤醒判定为空闲的阈值 `idle_after_s` | **120 秒** | D8 |
| 9 | 邮箱保留期 | 已读保留 **90 天**；未读 1 小时再唤醒一次、24 小时转告 owner、30 天归档为过期并通知发件人；发件人可查询状态、撤回未读；阈值都可配置 | D9、§8.11 |
| 10 | 是否做 7×24 连接器节点（cloud-main） | **不需要**：连接器注册表放在网关，远程 HTTP/SSE 连接器默认在网关里运行，OAuth 在网关域名上完成；stdio、受 IP 限制的可以固定到设备 | D10、§7 |
| 11 | 发给 `me` 的邮件提醒到哪里 | agent-nexus 内部处理：收件箱页、在线设备的 Windows toast（可点击跳转、简单问题直接按钮作答）、新工具 `ask_user`、手机网页收件箱（PWA，复用 OAuth 登录）；`request_user_input` 并入；不做企业微信或邮件桥接 | D11、§8.12 |
| 12 | GPT Companion（chatx） | 保持独立应用，wake 适配器对接它，chatx 不改；打包成插件是以后的选项 | D12、§8.7 |

## 18. 设备间文件复制（file_copy；files/2、fxjob/1）

### 18.1 目标

AI agent 通过网关 MCP 在任意两台在线设备之间（或同一台设备内）复制**文件或整个文件夹**（递归），二进制、几 GB 的数据都可以。此前只有人能在本机控制台“文件”页传单个文件，agent 没有任何办法在设备之间搬文件（实际案例：把几年的 1 分钟 K 线从 Windows 台式机同步到 Mac 和 GPU 主机）。

网关工具（`file_copy_tools.py`，列在 `RESERVED_TOOLS`，未改动任何旧工具的 schema）：

| 工具 | 作用 |
|---|---|
| `file_copy(src_device, src_path, dst_device, dst_path, overwrite=false, route="auto"\|"p2p", concurrency?)` | 启动后台任务，立即返回 `job_id`、`mode`（push / pull / local / gateway）、运行设备 |
| `file_copy_status(job_id, wait_ms≤50000)` | 进度：`files{total,done,skipped,failed,in_progress}`、`bytes{total,done}`、`rate_bps`、`eta_s`、`current`、`routes`、`verified`（sha256 / size）、`errors`（前 50 条）+ `errors_total`、`warnings`、`message`；`wait_ms` 等到任务**结束**或时间到才返回（不是每完成一个文件就返回）；`state` 为 `unknown` 表示运行任务的设备暂时联系不上 |
| `file_copy_cancel(job_id)` | 取消；已完成的文件保留，正在写的临时文件删除 |
| `file_copy_list()` | 网关上的中转任务 + 各在线 `fxjob/1` 设备最近 24 小时的任务 |

结束状态：`completed` / `completed_with_errors` / `failed` / `cancelled` / `interrupted`。`interrupted`、`failed`（例如对方离线）或 `unknown` 之后，用相同参数再调用一次 `file_copy` 即可：已完成的文件跳过，未完成的续传。重复调用也是单向同步的方式（新增和改动的文件；目标端从不删除任何东西）。工具描述里写明了这些，agent 不会在 `interrupted` 上一直轮询。

路径语义：各设备自己的绝对路径写法（`~` = 该设备终端账户的主目录，和“文件”页相同）。`dst_path` 是源**变成**的路径（`cp src dst`，目标文件夹已存在就合并）；以 `/` 或 `\` 结尾表示复制**到**这个文件夹里（保留源的名字）。相对路径一律以“名字列表”传递，由各设备按自己的规则拼接，Windows 和 macOS/Linux 之间不会混用分隔符。

### 18.2 数据路径：谁来搬字节

任务在**一台设备上运行**（runner），网关只发起（反向 RPC `fxjob_start`）并转问状态：

| 顺序 | runner | 条件 | 数据路径 |
|---|---|---|---|
| 1 | 源设备（push） | 有 `fxjob/1` 且未锁定 | 本机读盘、计算 sha256；写对方：直连隧道 → 中转设备（端到端加密）→ 网关 HTTP 中转（用本机设备凭据） |
| 2 | 目标设备（pull） | 同上 | 读对方（同样的线路顺序），本机写盘 |
| 3 | 同一台设备（local） | 有 `fxjob/1` | 本机复制，同样走临时文件 + 改名 |
| 4 | 网关自己（gateway） | 两边都不能运行任务 | 网关把源的 `fx_read` 泵进目标的 `fx_put_*`：任何 `files/1` 设备都行，但很慢（约 100 KB/s 量级），返回里有提示；最多 2 个并发，每个任务 2 个文件并行，每个文件预读 3 块（内存 ≤ 3 MiB × 2） |

1 和 2 之间：如果“不运行任务的一方”没有 `remote-hub/1`（无法被打洞连入）而另一方有，就让另一方运行，这样仍能直连。`route="p2p"` 时不允许网关中转：两边都不能运行任务直接报错；runner 打不通直连也不退回网关中转（多 GB 的数据推荐用它）。

选这个方案的原因：复用“文件”页已有的线路选择（`files_link` / `p2p_link` / `files_drop` / `connector.hold` / 票据预取）；有直连时字节根本不经过网关；遍历和源端哈希在源设备本地完成；网关只保存任务指针，权限检查留在原处（见 18.6）；push、pull、本机、网关泵送共用同一个引擎（`file_copy.py`，只是端点实现不同）。

任务编号是 `<runner 的 agent_id>:<随机串>`（网关泵送的是 `gateway:<随机串>`），网关重启后仍能向 runner 查询状态。设备上每 5 秒把快照写到 `.anx/fxjobs/<id>.json`，管理器重启后这些任务列为 `interrupted`（“设备重启中断；重新调用 file_copy 会跳过已完成的文件并续传未完成的文件”）。自动更新会重启管理器：有任务在运行时推迟安装（日志 “auto update: <版本> postponed (文件复制进行中)”），与 Agent 对话、远程会话一起按 §9.4“忙时推迟”处理，最多推迟 24 小时。

### 18.3 协议增补

功能串：设备 `files/2`（共享端理解下面的扩展）、`fxjob/1`（能运行任务：`fxjob_start/status/cancel/list`）；网关 `files/2`（文件中转透传新字段、新增路由、有 file_copy 工具）。`device_list` 里每台设备多了 `file_copy`（`fxjob/1`）和 `files_v2`（`files/2`）。设备 `agent-nexus.json` 的 `files.enabled=false` 关掉文件传输（既不能做源也不能做目标），`files.jobs=false` 只是不在本机运行任务（网关会改用另一方或自己泵送）。

`FileShare`（`file_share.py`，旧调用的默认行为不变）：

- `begin` 新参数：`on_exists`（`rename` 默认 = files/1 行为 \| `overwrite` \| `error` \| `skip_same`）、`resume_key`（`[A-Za-z0-9_-]{8,64}`，临时文件名固定为 `.<name>.<key>.anxpart`，带 `resume` 时追加并返回 `have`）、`mtime_ns`、以 `base` + `rel`（名字列表）指定目标；返回加 `have`、`exists`。
- `finish` 新参数：`sha256`（与写入的字节比对，不一致删除临时文件，`code:"checksum"`）、`mtime_ns`、`wait_s`（续传的文件要整体重新哈希，在线程里做；`wait_s` 内没做完就答 `{"state":"hashing"}`，调用方再问）。覆盖时 Windows 上 `PermissionError` 重试 3 次（杀毒软件或打开的句柄），仍失败报“目标文件被占用”。
- 带 `resume_key` 的上传在空闲回收或无 `discard` 的 `abort` 时只关闭句柄、保留临时文件；取消和校验失败带 `discard` 删除。续传过的文件 `finish` 时必须带 `sha256`，否则拒绝（`code:"unverified"`，删除临时文件，引擎从 0 重传）：之前写下的字节没有别的办法证明属于这个文件。`finish` 返回 `checked`（是否真的比对了 sha256），`verified:"sha256"` 只据此计算。
- 临时文件名可预测（`resume_key` 来自公开信息），所以按不可信对待：新建一律先删掉同名项（删的是链接本身）再 `O_CREAT|O_EXCL|O_NOFOLLOW`、权限 0600；续传只接受本进程所有、`st_nlink==1` 的普通文件（`lstat` 与打开后的 `fstat` 的 dev/ino 一致），否则从 0 开始；`stat_many` 的 `have` 同样只认这种文件；重新哈希用 `O_NOFOLLOW` 打开并核对 dev/ino，改名前再 `lstat` 核对一次，被换掉就放弃（`code:"checksum"`）。`_give` 用 `lchown`。
- 权限位：`begin` 可带 `mode`（源文件的权限位，来自 `walk`）。改名前（句柄还开着时 `fchmod`）：覆盖已有文件 → 沿用被替换文件的权限和属主（`fchown`），不再交给终端账户；新文件 → 源的权限位（不含 setuid 等）再减去进程 umask；没有 `mode`（旧源）→ `0666 & ~umask`，与以前相同。所以 0600 的密钥复制过去仍是 0600，覆盖 root 的 0640 文件后仍是 root 的 0640。文件夹的权限位不复制（新建文件夹用默认权限）。
- 以 `base` + `rel` 访问（复制任务）时，`rel` 下的每一层都用 `lstat` 检查，符号链接或 junction 一律拒绝（`code:"link"`）：读之前（`stat_file`、`hash`，最后一层再用 `O_NOFOLLOW` 打开）、写之前（`begin` 在建文件夹前后各查一次）、`mkdirs`、`stat_many`（目标本身是链接时报 `link`，引擎记错误“目标位置是符号链接，不覆盖也不跟随”）。遍历只在开始时做一次，复制可能持续几小时，这样中途把文件或文件夹换成链接也不会读到或写到树外。顶层路径本身（`src_path` / `dst_path`）是链接时照常跟进。`begin` 新建的文件夹逐个交给该用户（root 运行的核心不再留下属于 root 的文件夹）。
- 新操作：`walk`（按名字排序的先序遍历，每页 ≤2000，游标是上一页最后一条的 `rel`；每页按游标二分定位，只对本页返回的条目做 `lstat`，超过 512 项的文件夹的有序名字表在页与页之间缓存 120 秒（第一页总是重新列出），所以一个 40 万文件的平铺文件夹总代价是线性的；一页超过 20 秒就提前返回 `next`；条目带 `mode`；符号链接和 Windows junction 标 `link`、不跟进；读不了的文件夹作为带 `error` 的条目，遍历继续；顶层是符号链接则跟进）、`stat_many`（≤1000 项，用 `lstat`：是否存在、大小、mtime、是否链接、续传临时文件已有字节 `have`，以及目标位置所在磁盘的 `free`、`platform` 和展开 `~` 后的 `base`；顺带删除所在文件夹里 7 天没动过的 `.*.anxpart`，每个文件夹每小时最多扫一次——源文件改了或再没重跑的复制留下的临时文件不会永远占着空间）、`mkdirs`、`hash`（可带 offset/length）。中转名 `fx_walk` / `fx_stat_many` / `fx_mkdirs` / `fx_hash`。
- 名字检查（纯函数 `invalid_name`）：拒绝空名、`.`、`..`、含 `/` 的名字；Windows 上另拒绝 `<>:"|?*`、控制字符、结尾的点或空格、保留名（CON、PRN、AUX、NUL、COM1–9、LPT1–9），报“文件名在 Windows 上无效：…”，不会悄悄改名；Windows 上超过 240 字符的绝对路径加 `\\?\` 前缀。

远程中心（`remote_hub.py`）的 `files` 服务：新帧类型 5 begin、6 result（只有看到对方 `files/2` 的调用方才会发，旧设备永远见不到）；新操作 `walk` / `stat` / `mkdirs` / `hash`（参数放在一个 begin 帧里，因为可能超过 hello 行的 4 KB 上限）、`putx`、`getx`：

- `putx`：一条流、一张票据传很多文件（begin 可带 `mode`）（省掉每个文件一次 0.35–0.7 秒的票据往返——网关在国外时，上万个小 K 线文件主要耗在这里）。每个文件：begin `{seq, base, rel, size, mtime_ns, on_exists, resume_key, offset}`、data 帧、exit `{seq, sha256}`；对方对每个文件恰好回一个 result（可能提前回：拒绝时调用方停止发送该文件的数据，仍发 exit）。临时文件已有字节与 `offset` 不符时回 `{code:"offset", have}`，调用方从 `have` 重发。续传文件重新哈希期间每 5 秒发 ready `{seq, hashing}` 保活，调用方据此延长等待（防止 120 秒超时杀掉一个 20 GB 的续传）。exit `{end:true}` 结束；流中断时临时文件保留供续传；exit `{seq, abort, discard}` 放弃当前文件。调用方在两个文件之间可以发 ready `{keepalive:true}`（只重置对方 300 秒的空闲计时）：push 续传时要先在本机哈希已发送的前缀（在发 begin 之前做，几十 GB 可能要几分钟），期间每 30 秒发一次。
- `getx`：一条流读很多文件。begin `{seq, base, rel | path, offset}` → ready `{seq, name, size, mtime_ns}`（offset>0 时先在本机哈希前缀，期间发保活 ready）→ data → exit `{seq, sha256(整个文件), size, mtime_ns}`；找不到文件回 result `{seq, error}`，流继续可用。

网关文件中转（`files_bridge.py`）：`put/begin`、`put/end`、`put/abort`、`read` 透传上面的新字段（`read` 支持 `base` + JSON 编码的 `rel`，响应头加 `X-ANX-Mtime`）；新路由 `POST /api/devices/{id}/files/walk|stat|mkdirs|hash`，目标设备没有 `files/2` 时 409 `code:"needs_files2"`；设备拒绝时 422 的 body 增加 `reason`（设备的错误码）和 `detail`（如 `have`），`code` 仍是 `files_failed`。`put/end` 的 `wait_s` 最多 20 秒，避免超出网关的 180 秒调用预算。

### 18.4 引擎：计划、校验、续传、并发

1. **扫描**：流式遍历源，计划里只保留紧凑的 `(rel, size, mtime_ns)`（10 万个文件约 10 MB）。符号链接、特殊文件不复制（列在 `skipped`），读不了的条目记入 `errors`。
2. **对照目标**（`stat_many`，每批 1000）：大小和 mtime 都相同 → 跳过（mtime 按目标文件系统的精度比较：目标值是 100 ns 的整数倍时容差 100 ns（NTFS），是整秒时容差 2 秒（SMB、HFS+、FAT/exFAT），`same_mtime`；`begin` 的 `skip_same` 用同一规则）（所以重复调用同一个 `file_copy` 就是幂等的续传）；存在但不同 → `overwrite=false` 记错误“目标已存在且内容不同”，`overwrite=true` 用 `on_exists=overwrite`；有续传临时文件 → 从 `have` 继续。`resume_key = sha256([src_device, src_path, rel, size, mtime_ns, dst_device, dst_path, dst_rel])[:32]`：跨任务、跨网关重启不变，源文件一变就换新键。
3. **动手前检查**（任何字节移动之前失败）：同一设备且目标就是源或在源之内 → 拒绝（用设备自己展开 `~` 后的路径比较：`stat_many` 返回的 `base`，所以 `~/data/inner` 也能识别）；需要的字节数大于目标磁盘可用空间 → “目标磁盘空间不足：需要 X，可用 Y”；目标是 Windows / macOS 时，仅大小写不同的两个源名字其中一个记错误；目标是 Windows 时预先检查非法名字。
4. **复制**：N 个 worker（默认 4，最多 8；网关泵送 2），大文件先排；每个 worker 在一侧保持一条长连接（`putx` / `getx`），多个小文件复用它。读盘在线程里，每次最多 1 MiB（P2P 帧 256 KiB），任何时候都不把整个文件放进内存。
5. **校验**：读源的一方计算整个文件的 sha256（push：runner 读盘时算，续传时先在线程里哈希本地前缀；pull：源设备 `getx` 的 exit；网关泵送：边泵边算，续传时让源设备 `fx_hash` 整个文件，超时按文件大小放宽；`fx_hash` 仍失败时没有源 sha256，目标拒绝保留续传的文件，从 0 重传——绝不会把没校验过的前缀改名成正式文件），目标在改名前与自己写下的字节比对，`verified:"sha256"`。读完后再比一次源的大小和 mtime，变了就按新状态重试一次，仍在变则报“源文件在复制过程中被修改”。
6. **重试**（每个文件最多 4 次，退避 2 / 5 / 15 秒）：线路错误 → 重新选线路（坏掉的隧道 `files_drop`；同一 worker 连续坏两次就改走网关中转），重试前用 `stat_many` 重新问目标的 `have`，从那里续传（问不到就沿用上次的位置，目标会纠正）；`checksum` / `unverified` 从 0 重来一次；连续 `max(4, 并发数+1)` 个文件因线路错误用完全部重试 → **整个任务失败**（“对方设备可能已离线、休眠或网络中断”），而不是把剩下的十万个文件每个都磨 20 多秒；`exists`、非法名字等不重试；`ENOSPC`（含 Windows winerror 112）→ **整个任务失败**（“目标磁盘已满”），正在写的临时文件丢弃以腾出空间；读源时没有权限 → 该文件记错误，继续。
7. **结束**：最后用 `mkdirs` 建出空文件夹；状态 `completed` / `completed_with_errors` / `failed` / `cancelled` / `interrupted`。取消不回滚已完成的文件。

### 18.5 版本降级

runner 从网关给的 `peer_features` 得知对方版本：

| 对方 | 行为 |
|---|---|
| `files/2` | 多文件流、覆盖、续传、目标端 sha256 校验、保留 mtime |
| 只有 `files/1` | 每个文件一条旧的 `put` / `get` 流（或旧的中转调用）；`overwrite` 报“目标设备客户端版本过旧，不支持覆盖（需要 0.8.31 以上）”；按大小判断相同（mtime 拿不到），`verified:"size"` 并给出警告；旧客户端一个文件夹最多列 5000 项，目标文件夹被截断时列表里找不到的文件记错误（“无法确认文件是否已存在，请升级该设备”），不会因为看不见而写出 `name (1)` 的重复文件；做源时用 `list` 递归遍历，`truncated` 的文件夹记错误，中断后从头传；不能建空文件夹（警告） |
| 没有 `files/1` | 报“这台设备的客户端版本不支持文件传输（升级到 0.8.8 以上），或设备上关闭了文件传输” |

### 18.6 权限（没有打开任何新的通路）

- MCP 调用方用的是 owner 的令牌，与收件箱、文件中转认可的是同一个 `server.auth`：owner 本来就能经网关读写任何 `files/1` 设备的文件。
- 设备上的任务用 runner 自己的设备凭据：`remote_ticket` 和文件中转都拒绝已锁定的设备，runner 本地还检查 `lock.require_unlocked()`；网关选 runner 时跳过已锁定的设备。已锁定的设备仍可以作为另一方被操作，也可以被网关泵送——与终端的规则一致（锁定 = 不能操作别人，可以被操作）。
- 关闭 `files.enabled` 的设备不宣告 `files/1`，既不能做源也不能做目标。

### 18.7 陷阱清单

- 事件循环：读、写、哈希、遍历、`os.replace` 都在线程里；RPC 处理函数里只做快速的 stat，`fxjob_start` 在 5 秒内返回，遍历在后台任务里。
- 超时：MCP 客户端约 60 秒 → 后台任务 + 状态长轮询 ≤50 秒；设备 `rpc_timeout` / `Peer.timeout` 180 秒 → 网关对设备的每个调用都有自己的上限：`fxjob_start` 15 秒（超时算作拒绝，换下一个候选或网关泵送，并在后台取消那个可能迟到的任务）、`fxjob_status` 等待时间 + 5 秒（超时答 `unknown`）、`fxjob_cancel` 40 秒、`fxjob_list` 15 秒；半开的连接（休眠的笔记本、断掉的 VPN）不会让工具卡到 180 秒；`fxjob_status` 每次最多等 25 秒，设备端等到任务结束或时间到才答，网关两次询问之间至少隔 2 秒；P2P 帧 60 秒、保存结果按大小放宽（120 秒 + 每 50 MB/s 一秒）并由保活延长；票据 60 秒有效、只用一次 → 打开流之前才取。
- `_reap` 不删可续传的临时文件；任务从不使用 `_free` 的“ (1)”改名（`on_exists` 总是显式的）。
- 中转设备每台最多 32 条流 → 任务并发 ≤8；整个任务期间 `connector.hold()` 保住隧道。
- 符号链接 / junction 不跟进（避免环，也避免复制途中被换成链接后读写到树外，见 18.3）；macOS 的 NFD 文件名原样保留，不做规范化。
- Windows 服务账户（LocalSystem）看不到映射的网络驱动器：路径不存在时提示改用 UNC 路径 `\\server\share`；macOS 上 `~/Desktop`、`~/Documents`、`~/Downloads` 报 “Operation not permitted” 时提示到“系统设置→隐私与安全性→完全磁盘访问权限”允许 Agent Nexus。

### 18.8 测试

- `tests/test_file_share_v2.py`：`on_exists` 四种模式、确定性续传（abort 和空闲回收后临时文件仍在、返回 `have`）、sha256 不一致删除临时文件、mtime 保留、超过 2000 条的分页遍历（无状态、含符号链接和读不了的文件夹）、`stat_many` / `mkdirs` / `hash`、Windows 名字规则、新建文件夹的属主。
- `tests/test_file_transfer.py`：真实 `RemoteHub` 上的 `putx`（一张票据 200 个小文件 + 一个大文件、单个文件出错不断流、offset 不符、续传重新哈希期间的保活）和 `getx`（多文件、续传、缺失文件后流仍可用），以及 P2P 的 `walk` / `stat`。
- `tests/test_file_copy_engine.py`：两个本地端点之间的整树复制（含空文件夹）、目标路径的两种写法、重复运行全部跳过、只读剩余部分的续传、线路中断后重选线路、磁盘满、空间预检、取消、源在复制中被修改、复制进自身被拒绝、并发和块大小上限、长轮询、配置开关、重启后列为 interrupted。
- `tests/test_file_copy_gateway.py`：MCP 工具的标题与注解、push / pull（源锁定）/ 网关泵送 / 同设备、P2P 流两个方向及隧道坏掉后的回退、`files/1` 目标（不能覆盖、按大小校验）、离线与缺功能的报错、取消、新的 Gateway 实例仍能查询设备上的任务、`device_list` 的新字段。
- 评审修复的回归测试：重试从目标的 `have` 续传（断言第二次读的偏移 > 0）；网关泵送续传时 `fx_hash` 失败不会保留未校验的文件；对方一直离线时任务很快失败；目标把 mtime 截成 100 ns / 整秒后重跑仍全部跳过；长轮询等到结束而不是下一个文件（设备任务和网关泵送都测）；临时文件名处预埋的符号链接不被跟随；权限位随文件复制、覆盖保留原权限；源文件复制中被换成符号链接不会被读；目标文件夹被换成链接不会写穿；同设备 `~` 目标识别为复制进自身；旧目标的超大文件夹报错而不是重复；push 续传先哈希前缀、空闲流有保活；分页遍历每个条目只 stat 约一次；无源 sha256 的续传被拒；过期临时文件被清理；不是本进程独有的临时文件从 0 开始；设备不回应时工具在时限内返回。
- `tests/test_file_copy_legacy.py`：对照 0.8.30 真正发布的 `file_share.py`（冻结在 `tests/compat/fixtures/legacy_file_share_0_8_30.py`，校验 sha256）：push 到旧设备、从旧设备 pull、两台旧设备之间网关泵送，各自重跑一次必须全部跳过。
- `tests/test_file_copy_e2e.py`：真实网关端口 + 两条真实设备连接 + MCP 客户端：A 经网关 HTTP 中转（自己的凭据）把文件夹复制到 B 并逐字节比对；A 锁定后改为网关泵送；取消不留临时文件；`file_copy_list` 合并各处任务。

---

## 19. 本机 MCP（设备凭据代理）

### 19.1 目标

装了客户端之后，这台电脑上的 CLI（Claude Code、Codex、Gemini CLI……）和用户自己写的 Agent 直接连 `http://127.0.0.1:<控制台端口>/mcp`（默认 8399），**不需要任何凭据**，得到的工具和连网关 MCP 完全相同。以前每台电脑都要在 CLI 里手动填网关地址和 owner 令牌（网关控制台 → 设置 → 在 AI 客户端中添加 Agent Nexus），经网关模式的对话没有连接器时还会提示“没有配连接器”。

### 19.2 架构

```
CLI ──HTTP（无凭据）──▶ 本机控制台 127.0.0.1:8399/mcp（LocalMcp：guard + 透传）
                          │ 加上本设备凭据：Authorization: Bearer <设备令牌>、X-ANX-Device
                          ▼
                       网关 <mcp path>/device（DeviceMcpAuth）──▶ 与 /mcp 同一个 FastMCP（Gateway.build）
```

- **网关**（`device_mcp.py`，功能 `mcp_device/1`）：`/mcp/device` 和 `/mcp` 是同一个 FastMCP 应用，工具、INSTRUCTIONS、未读邮件提示都相同；调用方 `client_id = "device:<id>"`、`subject = "device"`。每个请求都检查：缺凭据或凭据无效/已吊销 → 401（不带 `WWW-Authenticate`），网关主人关闭了 `mcp_devices` → 403，设备不在线 → 409，设备已锁定 → 423（**整台设备**拒绝，和终端、文件、Agent 中转一致）。`server.auth` 不变：控制台和收件箱仍然只认 owner，`InboxWeb._verify` 另外拒绝 `subject` 为 `device` 的令牌。经设备选出的工作区在 handle 的 meta 里记 `via: device:<id>`。ready 消息的 `anx` 多两个键：`mcp_path`、`device_mcp`。
- **客户端**（`local_mcp.py`）：控制台自己的服务器在 `/mcp` 上应答（Streamable HTTP，无状态）。就绪时把请求原样转发到网关的 `/mcp/device`，只转发 content-type、accept、mcp-protocol-version、mcp-session-id、last-event-id，再加上本设备凭据；本地调用方带的 Authorization、Cookie、Origin、Host、X-ANX-Device 一律丢弃，选不了身份；转发时要求 `Accept-Encoding: identity`，响应体解码后流回（即使网关前面的 nginx / Cloudflare 压缩了，CLI 收到的也是明文），不转发 content-encoding、content-length。响应（JSON 或 SSE）边收边转。CLI 断开（取消、被杀）时立刻关闭到网关的流，不占着共享连接池等长调用结束，审计记 `client_gone`。设备令牌从不离开客户端进程。
- **不就绪时本地应答**：`initialize` 照常成功，instructions 里写原因；`tools/list` 只有 `nexus_status`；其他工具调用返回 `isError` 和原因；不会给 CLI 回 HTTP 401（否则 CLI 会对 127.0.0.1 发起 OAuth）。上游 401 → “已吊销/凭据不被接受”，403 `mcp_devices_off` → “网关主人关闭了设备 MCP 接入”（缓存 60 秒），404/405 → 网关过旧（请求带 `Mcp-Session-Id` 时除外：有状态网关的会话过期了，404 原样交给 CLI，它会重新 initialize），409/网络错误 → 网关未连接，423 → 已锁定。

| 状态 | 原因（中文，显示在设置页和 instructions 里） |
|---|---|
| off | 本机 MCP 已关闭（404） |
| exposed | `manager.host` 不是回环地址：一律 403 |
| not_joined | 这台设备还没加入网关，Agent Nexus 工具不可用 |
| offline | 网关未连接，稍后再试 |
| revoked | 这台设备已被网关吊销，重新加入后才能使用 |
| locked | 这台设备已锁定，解锁后才能使用 Agent Nexus 网关工具 |
| gateway_old | 网关版本过旧，不支持本机 MCP 接入；请把网关更新到 0.8.31 或更新版本 |
| device_access_off | 网关主人关闭了设备 MCP 接入 |
| rejected | 网关不接受这台设备的凭据（已被吊销或需要重新加入；上游 401 后 30 秒内） |
| ready | 已就绪：与网关 MCP 相同的工具，调用方记为本设备 |

本地应答的每个结果都带 `_meta: {"anx/state": 状态, "anx/reason": 原因}`（JSON-RPC 错误放在 `error.data`），脚本（`anx exec`）据此判断，不解析文字。

- **`/mcp/self`**（`LocalMcp.self_app`）：同样的 guard，之后原样转发到**本机的设备插件**（它自己的 `http://127.0.0.1:<端口>/mcp`，加上插件的 bearer 令牌，`local_device.py` 每 5 秒重新读一次端口和令牌），工具和结果都是插件原样的。给 `anx exec .`、`anx devices` 用：不经网关，没加入网关、网关离线或过旧时也能用；但与 `/mcp` 一样服从锁定、吊销和网关主人的设备接入开关：锁定、已吊销（`revoked`，以及凭据刚被网关拒绝的 `rejected`）、设备接入被关闭（`device_access_off`）时只本地应答这个状态，没有设备插件（未运行、连不上）时是 `no_device`。它以设备插件的执行账户运行命令——就绪时 `/mcp` 已经允许任何本机调用方这样做，不是新的权限。审计记 `via: self`。

### 19.3 访问控制（guard）

依次检查，第一条不满足就拒绝：开关关闭 → 404；控制台监听的不是回环地址 → 403；对端 IP 不是 127.0.0.0/8、::1、::ffff:127.x → 403；Host 必须正好是 `127.0.0.1:<端口>`、`localhost:<端口>` 或 `[::1]:<端口>`（不接受 `manager.host`，防 DNS rebinding 和伪造的局域网 Host）；带 Origin 时必须是这三个之一（`null` 拒绝），从不发送 CORS 头；只接受 POST / DELETE（GET 405）；POST 必须 `application/json`（挡住浏览器的“简单请求”）；`mcp_local.peers = "accounts"` 时用 psutil 按完整的四元组（客户端 IP 和端口、服务端 IP 和端口，状态 ESTABLISHED，每次现查不缓存）找到对端进程和用户，只放行核心自己的用户、执行账户和 Windows 当前登录用户；查不到或有多个候选一律拒绝；这时修改本机 MCP 设置（`PUT /api/mcp/local`）也要求同样的账户。注意控制台其余部分仍对这台电脑的所有本地账户开放，`accounts` 只限制本机 MCP；请求体最大 8 MiB。`LocalOnly` 对 `/mcp`、`/mcp/self` 不再要求 `X-ANX`（MCP 客户端不会带），其余路径不变。

每次工具调用在 `<root>/.anx/logs/local-mcp.jsonl`（0600，5 MB × 3 轮转）记一行：时间、状态、工具名、workspace_id 前 8 位、结果、耗时、（peers=accounts 时）对端 pid / 用户；不记参数和结果。

配置（`agent-nexus.json`）：`"mcp_local": {"enabled": true, "auto_config": true, "peers": "any"}`，三项都可省略。地址固定 `http://127.0.0.1:<控制台端口>/mcp`（用 127.0.0.1 不用 localhost：Windows 上 localhost 可能先解析成 ::1），不会和 8400（设备插件）、8401（Unity MCP）、8405 冲突。网关主人的开关在网关控制台“设置 → 在 AI 客户端中添加 Agent Nexus”（`mcp_devices`，默认开）。

### 19.4 CLI 配置里的专用配置项（像 Unity MCP 那样）

`agents/mcp_link.py` 事先在每个已安装 CLI 的用户级配置里写一个名为 `agent-nexus` 的配置项（不含凭据）：

| CLI | 位置 | 内容 | 方式 |
|---|---|---|---|
| Claude Code | `~/.claude.json`（或 `$CLAUDE_CONFIG_DIR/.claude.json`）的 `mcpServers` | `{"type":"http","url":…}` | 能直接运行 claude 时用 `claude mcp add-json --scope user`（Claude 一直在改写这个文件，用它自己的命令不会丢更新）；否则原位编辑 JSON，替换前核对 mtime，冲突重试 3 次 |
| Codex | `$CODEX_HOME/config.toml`（`~/.codex`） | `[mcp_servers.agent-nexus]` `url`、`tool_timeout_sec = 900`（延长 MCP 等待时 86400，`url` 带 `?wait_max=86100`）、`default_tools_approval_mode = "approve"` | 在文件末尾追加一个表；已有这个表时只原位改我们的键（url、超时、审批），用户加的键（`enabled`、`enabled_tools`、`[mcp_servers.agent-nexus.env]` 等）和注释不动；删除时只删这个表；用 tomllib 重新解析，核对其他设置一个不变 |
| Gemini CLI | `~/.gemini/settings.json` | `mcpServers["agent-nexus"] = {"httpUrl":…, "timeout": 900000, "trust": true}`（延长 MCP 等待时 `timeout` 为 86400000，`httpUrl` 带 `?wait_max=86100`） | 原位编辑 JSON；条目里用户加的键（`includeTools`、`headers` 等）保留 |

- 每次写入前先备份为 `<文件>.anx-backup-<时间>`（每个文件只留最新 2 份）；条目已经正确时不写也不备份；写完重新解析校验；保留其他所有条目、格式、BOM 和 CRLF；追加后再删除能还原成原来的字节。临时文件（随机名）和备份从第一个字节起就是原文件的权限（root 时连属主一起），不会有一瞬间对其他用户可读（这些文件常含令牌）；替换前再核对一次 mtime，期间 Claude Code 写过就放弃重来，不会吞掉它的修改。
- **以运行 CLI 的账户写入**：系统服务（Windows SYSTEM、Linux root）把 `python -I -m agent_nexus.cli mcp link --kind K --url URL --json` 作为执行账户（Windows 上是当前登录用户）启动，文件的属主和 ACL 都是那个用户的，绝不写进服务自己的配置目录；单用户安装直接在进程里写。Windows 服务找不到执行账户（没人登录，或终端账户设为 SYSTEM）时什么都不写、不检测、不运行用户目录里的程序（否则会以 SYSTEM 运行别人放进去的 `claude.cmd`，或者把文件属主改成 SYSTEM）。
- **归属记录** `<root>/.anx/mcp-link.json`（`{账户: {CLI: {state, url, path, method, at, backup, created, wait}}}`）：只修改或删除记录为我们写入、且 URL 仍是我们写的那个的条目。我们写过、后来被用户删掉的记为 `user_removed`，不再自动加回。指向网关的外来 `agent-nexus`（就是网关控制台教程里的名字）算作网关连接器——URL 不是回环地址（IP、别名、公开地址都算）或带 Authorization 头即可，不要求主机名一致；回环地址的其他端口或 stdio 记为“名称被占用”，不动它，对话也不再另接一个，只提示用已有的。
- **何时整理**：客户端启动后、连上网关时、首次看到某个 CLI、本机 MCP 设置或端口变化、检测结果变化、每 6 小时，以及设置页的按钮。整理排队合并，正在整理时来的变化会在这次结束后再整理一次（关闭开关不会等到 6 小时后）。规则：本机 MCP 关闭或暴露 → 删除我们的；未加入 / 已吊销 / 网关过旧 / 关闭了设备接入 → 保留已有的（以后会自动生效），不新增（连上网关后的整理会加上）；Codex 版本低于 0.50.0（更老的版本不认只有 `url` 的条目，可能整个 config.toml 都读不了）→ 不写、对话也不临时接入，已有的我们的条目删除；CLI 已经通过网关接入（配置项或账户连接器）→ 删除我们的（除非用户在设置页坚持添加，记为 pinned）；无法确定 → 不添加；确定没有 → 自动接入打开且不是用户删掉的 → 添加；端口变了 → 改写 URL。
- **延长 MCP 等待**（本机 MCP 设置 `mcp_local.extended_wait`，默认开）：由整理（不是安装时）给 Codex 和 Gemini CLI 的 `agent-nexus` 条目把工具超时设为 24 小时（Codex `tool_timeout_sec = 86400`，Gemini `timeout = 86400000`），URL 加 `?wait_max=86100`（比客户端超时略短），网关把这个值当作这个客户端每次调用的等待上限（§20.2）。Claude Code 不动（它的 MCP_TOOL_TIMEOUT 是全局的，长任务用后台 shell 任务等）。归属记录里的 `wait`：`{state: on|modified|unrestored, key, original, absent, wrote, at}`。打开时把当时的值（或“没有这个键”）记为原值——即使是用户改过的——再写我们的；关闭时只有当前值仍是我们写的才恢复原值（原来没有就删掉这个键），用户之后改过就不动，设置页显示“已被手动修改，未还原”；开着时用户改了值也不再改回（显示“等待上限已被手动修改”）。URL 的 `?wait_max` 始终跟随开关。新加条目时开关是开的就直接写 86400，原值记为 900（一次写入、一次备份）。超时键不参与“条目过时”的判断（以前用户改的 `tool_timeout_sec` 会被悄悄改回 900）；改端口等其他更新保留文件里当前的超时值。URL 比较都忽略我们的 `?wait_max`。对话按运行临时接入（flags）仍用不带参数的 URL 和 900 秒；Codex 对话用配置项时也会得到 24 小时的条目。
- **CLI 配置文件编辑器**（设置 → CLI 配置文件，`agents/cli_config.py`）：只能编辑固定的几个文件——`~/.codex/config.toml`、`~/.claude/settings.json`（或 `$CLAUDE_CONFIG_DIR`）、`~/.claude.json`（默认只读，“解锁编辑”后才能改）、`~/.gemini/settings.json`——路径由执行账户自己的环境决定，从不接受浏览器给的路径。读写都以执行账户运行（`python -I -m agent_nexus.cli mcp config <操作> --file ID --json`，正文走标准输入，不进命令行和日志）。保存前校验 TOML/JSON（Gemini 允许注释，只提示），预览 diff，核对打开时的 SHA-256（期间被改过返回 409），保留 BOM 和 CRLF，每次保存先在同一目录备份为 `<文件>.anx-edit-<时间>`（保留 10 份；和自动接入的 `.anx-backup-` 分开清理，链接写入不会删掉手动编辑的备份），备份列表可一键恢复（恢复前同样先备份当前文件）。超过 4 MB 的文件只读。接口 `/api/cli-config*` 只对本机 MCP 信任的账户（核心用户、执行账户、当前登录用户）开放，并且只在控制台监听回环地址时可用。
- 命令行：`anx mcp status`、`anx mcp unlink [--kind K | --all]`，`anx mcp link --kind K --url URL [--remove] [--timeout JSON | --no-timeout]`。客户端没在运行时 `unlink` 只改当前用户的、记录里那个文件，别的账户的条目跳过。
- **卸载**：Windows 卸载程序（不是更新）在停服务之前运行 `agent-nexus.exe --unlink-mcp`，Ubuntu 的 prerm（remove）调用 `POST /api/mcp/local/unlink`：运行中的核心以各 CLI 的账户删掉我们写的条目，并且在退出前不再添加。核心没在运行时条目保留（之后可以 `anx mcp unlink --all`）。

### 19.5 去重：CLI 已经通过别的方式接入网关

`agents/mcp_probe.py` 把一个 CLI 的情况归为：`local`（本机 MCP 的配置项）、`gateway_config`（配置里名字像 Agent Nexus 或指向网关主机的条目）、`gateway_account`（厂商账户里加的连接器）、`both`、`none`、`unknown`、`name_taken`、`unsupported`。账户级连接器不会出现在配置文件里（真机：Codex 用 ChatGPT 登录，账户里加了网关连接器，`config.toml` 里只有 unityMCP 和 node_repl，`codex mcp list` 也看不到它），所以另外检测：

- **Claude Code**：去重只看用户级（`.claude.json` 顶层 `mcpServers`）；某个项目里的条目（`projects[<目录>].mcpServers`、`<目录>/.mcp.json`）只在那个目录里的对话算数，别的目录照样添加或临时接入。被动、权威——对话里 `system/init` 列出实际加载的服务器和工具：名字像 Agent Nexus 的 claude.ai 连接器不管状态（failed / pending / needs-auth，网关可能只是暂时连不上）都算有；同时有 `device_list` 和 `use_device` 的 claude.ai 服务器也算（工具名前缀 `mcp__claude_ai_<名字>__`）；只有所有 claude.ai 连接器都已连接且没有一个是 Agent Nexus 时才记“没有”，否则不改缓存的答案。主动——只在整理和“重新检测”时（不在打开对话时）以该账户运行 `claude mcp list`（30 秒），解析 `claude.ai <名字>: <url>` 行，名字折叠后含 `agentnexus` 或 URL 主机是网关主机即算。
- **Codex**：已登录时以该账户启动 `codex app-server`（stdio JSON-RPC，20 秒）：`initialize` → `initialized` → `app/list` → `mcpServerStatus/list`（0.164.0 的二进制里有这两个方法；不认识的方法返回错误，不算数，两者都没有回答就是“无法确定”），名字折叠后含 `agentnexus`、URL 主机是网关主机、或工具列表同时有 device_list 和 use_device 即算。被动兜底：`codex exec --json` 里 server 为 `codex_apps`、工具是 use_device / device_list 的 `mcp_tool_call`。
- **Gemini CLI**：只看配置文件。dsh 和自定义 CLI：不支持写入。
- 设置页的“我已连接 / 未连接”是用户的手动回答，不过期。“我已连接”在 none / local / unknown / 不支持 时都显示（检测说没有，但账户里其实有），点了之后我们的条目会被删除。
- 结果缓存在 `<root>/.anx/mcp-probe.json`，CLI 版本不变、6 小时内有效；被动观察立即覆盖。打开对话从不等待检测：没有答案就是“无法确定”。
- **只用一个**：本机 MCP 的配置项和别的同时存在时（用户坚持添加，或本来就有），对话用 `agent-nexus`（不需要 owner 令牌、调用记在本设备、名字已知；两边是同一个网关，workspace_id 通用）；否则用找到的那一个；`agent-nexus` 现在用不了（未就绪）而另有网关连接器时改用那个；无法确定时提示词写“只用其中一个连接器”。

### 19.6 Agent Nexus 发起的对话

Codex 的 ChatGPT 账户连接器在 `codex exec` 里调用不了（审批策略 never，app 的工具无法按运行批准），所以 Codex 的 `gateway_account` 也照样写入永久的 `agent-nexus` 条目（`default_tools_approval_mode = "approve"`，无需审批；0.8.34 起，
docs/agent-chat.md §16 前的说明），条目写入前的对话按运行临时接入。

`AgentHub.agent_run_open` 对每个运行调用 `MCPLink.for_run`，得到上面的结果加上接入方式：CLI 自己的配置（`local` / `gateway_*` / `both` / `unknown`）、按运行临时接入（`none`、不支持写入、用户删掉或关闭了自动接入，且本机 MCP 能提供网关工具；自定义文本 CLI 只有命令里有 `{mcp_url}` 时才算能接入，ACP 代理在 initialize 之后才知道，提示词写“尝试接入”，不支持 http 时经网关模式给出警告——claude 的 `--mcp-config <临时目录>/anx-mcp.json`、codex 的 `-c mcp_servers.agent-nexus.url=…`、ACP 声明了 `mcpCapabilities.http` 时 `session/new` / `session/load` 的 `mcpServers`、自定义 CLI 的 `{mcp_url}`；不碰用户的文件），或者 API 模型在进程内接入（列出本机 MCP 的工具、去掉 `workspace_id` 参数并在调用时填入本次的 handle；经网关模式只提供这些工具，`readOnlyHint` 的工具不需要审批）。

- 提示词：新变量 `$mcp`、`$mcp_prefix`、`$mcp_state`、`$target_device`、`$target_workdir`、`$mcp_hint`；新内置片段“Agent Nexus MCP 与工作区”（`nexus_mcp`，两种模式都启用，有 handle 时才出现），写明连接器名和工具前缀、已选好的 `workspace_id`、目标设备和目录（路径用这个目录下的绝对路径）、邮箱地址，不需要先 device_list / use_device。
- 权限：免审批的工具按权限模式给出明确清单，从不放行整个连接器：只读 → 只读工具；逐项审批 → 只读工具 + mail_send + ask_user；自动改文件 → 再加 file_write / edit_file / patch_file（只在经网关模式；直接模式下 CLI 自己的沙箱工具改本机文件）；完全 → 全部。exec_command、write_stdin、keyboard、mouse、tooluse、use_device、file_copy 在完全之外从不免审批——它们由设备内置服务执行，不在 CLI 的沙箱里。Codex：`-c mcp_servers.<连接器>.enabled_tools=[清单]` 加 `default_tools_approval_mode="approve"`（清单外的工具这次对话里根本没有；`codex exec` 从不询问）；账户连接器不加。Claude：`--allowedTools` 是这份清单，其余在逐项审批模式下走审批卡片。启动和 `--resume` 都带。
- “没有配置连接器”的提示已删除；只有经网关模式下什么都接不上（本机 MCP 关闭/暴露/未加入/已吊销/已锁定/网关过旧/网关关闭了设备接入/凭据不被接受，或这个 CLI 接不了，且没有别的连接器）时提示“{CLI} 无法接入 Agent Nexus MCP（原因）”。API 模型的运行整个对话只开一个 MCP 会话（断了下次调用前重连，工具调用本身不重试）；本机 MCP 只回 `nexus_status` 或列不出工具时不缓存，先用自己的工具，30 秒后再列。`agent_info` 每个 CLI 有 `nexus_mcp`；`gateway_mcp` 保留一版（只有什么都接不上时为 false），让网关上旧的 chat.js 也显示正常。

### 19.7 多用户与威胁模型

默认（`peers = "any"`）登录这台电脑的任何用户（含 Windows 远程桌面会话）的任何进程都能使用 `/mcp`，以这台设备的身份调用网关工具。这和现有的 8399 控制台（已经能驱动 Agent、终端、执行账户）以及无凭据的 8400 设备插件是同一个信任边界。缓解：设备令牌从不离开客户端进程，CLI 配置里不写任何秘密（以前用户要把 owner 令牌明文贴进 `~/.claude.json` / `config.toml`）；`peers = "accounts"` 按进程用户过滤；两个开关；网关吊销。同一用户下的恶意程序不在防护范围内（风险 R24）。浏览器攻击由 Host、Origin、Content-Type 三项检查挡住。

### 19.8 测试

- `tests/test_gateway_device_mcp.py`：设备凭据在 `/mcp/device` 上得到与 owner 相同的工具名；工具里 `get_access_token().client_id == "device:pc-a"`；console-run handle 直接用于设备工具和 `mail_send`；use_device 记 `via`；离线 409、锁定 423、开关关闭 403、无效/吊销 401 且无 `WWW-Authenticate`；设备凭据在 `/mcp`、`/api/settings` 上不是 owner；ready 的 `anx` 带 `mcp_path`、`device_mcp`。
- `tests/test_local_mcp.py`：guard 各项、`LocalOnly` 放行 `/mcp` 但其他写请求仍要 `X-ANX`；透传只带设备凭据、SSE 流过；上游 401/403/404/409/423 和网络错误变成本地应答；各不就绪状态只有 `nexus_status`；审计不含参数。
- `tests/test_mcp_link.py`：Codex TOML（BOM、CRLF、注释、unityMCP）追加删除逐字节还原、幂等、备份、端口变更；Gemini / Claude JSON；假 `claude` 命令；以执行账户启动写入子进程；整理规则表（none / local / gateway_config / gateway_account / unknown / pinned / off / gateway_old / 名称被占用 / 用户删除不再加回）。
- `tests/test_mcp_probe.py`：`claude mcp list` 解析与工具前缀、`system/init` 被动检测、假 `codex app-server`（有方法 / 没有方法 / 不回答）、缓存有效期与手动回答。
- `tests/test_local_mcp_review.py`：压缩的上游响应解码后转发、CLI 断开即关闭上游流、有状态会话的 404 原样转发、四元组对端匹配、整理期间的变化不丢、Windows 服务不为“没人”写入、Claude 项目级条目、外来主机的 `agent-nexus`、不能提供网关工具时不新增、旧 Codex、both 时改用另一个连接器、卸载、私密文件的权限和并发写入、权限模式的审批清单、文本 CLI / ACP、`system/init` 的 failed 连接器、API 模型的降级列表和单一会话。
- `tests/test_agents_hub.py`、`tests/test_local_mcp_runs.py`：经网关和直接模式的提示词带连接器名、handle、目标设备、目录和地址；无法确定时用通用写法；Codex 审批覆盖只给这个连接器；按运行接入的 claude `--mcp-config`（每种权限模式）和 codex `-c`；Claude `--allowedTools`；ACP 只在支持 http 时传 `mcpServers`；`{mcp_url}`；API 模型合并本机 MCP 的工具。`tests/nexus_mcp_note.test.cjs`：对话页提示的映射。
- 真机验证（在主人的 Windows 工作电脑上，由主会话做）：Codex 识别为 ChatGPT 账户连接器、`config.toml` 不写入、对话无警告；Claude 的 `agent-nexus` 写进 `C:\Users\<用户>\.claude.json`、属主是该用户、有备份；经网关对话第一次工具调用直接用 handle；锁定后只剩 `nexus_status`；网关关闭设备接入后一个请求内给出原因；Unity 的 8401 不受影响；`codex exec` 调用账户连接器的工具是否需要审批。

## 20. 工具精简、等待上限、默认设备与 shell 选择（0.8.35）

### 20.1 每轮上下文：tools/list 减半以上

测量方法（与 `tests/test_tool_listing.py` 相同）：进程内启动网关，挂一台 Windows 平台的设备（`tests/fixtures/device_tools_0834_windows.json` 是 0.8.34 设备插件的 tools/list），用 FastMCP Client 取 tools/list，按紧凑 JSON 计字符数。

| | 工具数 | tools/list 字符 | INSTRUCTIONS |
| --- | --- | --- | --- |
| 0.8.34 | 60 | 57,953 | 1,509 |
| 0.8.35（默认 `compact`），0.8.34 设备 | 27 | 约 17,100 | 约 650 |
| 0.8.35（默认 `compact`），0.8.35 设备 | 27 | 约 17,300 | 约 650 |

没有删掉任何能力，做法是：

- **少用的设备工具不直接列出**（`gateway.tool_listing = "compact"`，默认）：能力 `uia`、`screen`、`input`（桌面控制）、`watch`、`companion`（GPT Companion 的 watcher）、`ask`（request_user_input*）、`notify`、`agents`、`info`（device_info），以及 `sleep`、`curr_time`、`update_plan`。设备也可以在工具 `_meta` 里写 `"anx/listing": "search"` 自己声明。这些工具仍可**按名字直接调用**，也能用 `toolsearch` 找到、`tooluse` 调用，和插件工具一样。`"full"` 恢复 0.8.34 的完整列表。
- **隐藏但可调用**：旧名 `workspace_list`、`set_workspace`（`gateway.legacy_tools` 的默认值改为 `"hidden"`），以及 `mail_bye`、`mail_recall`、`mail_status`、`file_copy_cancel`、`file_copy_list`、`mcpdetail`。后者在 toolsearch 里以 MCP `nexus` 出现。
- **展示层压缩**（只在 compact 下，调用照旧按原 schema 校验）：`X | null` 且默认 null 的参数显示成 `X`（客户端传 null 时先丢弃）；不带 FastMCP 的空 `_meta.fastmcp.tags`；不带通用的 “任意对象” outputSchema；设备工具的 `_meta` 只保留 `anx/capability`；`workspace_id` 的说明缩成一句。
- **说明文字变短**：设备插件的说明在 `builtins/device/src/server.py` 里改短；**还没升级的 0.8.34 设备**由 `schemas/tool-metadata.en.json` 按原文逐字映射成同样的短说明（`english_metadata`），所以网关升级后立即生效。长说明（file_copy 的全部行为、桌面控制的细节）在本文档和 `builtins/device/README.md`。
- **INSTRUCTIONS** 缩到约 650 字符。

插件（Unity、浏览器等）仍然只在 `mcplist` / `toolsearch` / `tooluse` 后面，不直接列出，但现在两步就能用：

- `toolsearch(query)` 的每个命中只有 `name`、`mcp_id`、`title`、`description`、压缩过的 `inputSchema` 和 `score`（连接器另带 `kind`、`auth_state`），默认 8 条。同一个设备工具在多台设备上只出一条：当前设备的那条，其余设备写在 `also_on`，每项是 `{device, mcp_id}`，旧流程 `tooluse(mcp_id=..., tool=...)` 照样能指定另一台设备。
- `tooluse(tool, arguments)`：`tool` 可以是裸名（唯一时），也可以是 `"server.tool"`（如 `"unity.get_scene"`、`"pc-a/unity.get_scene"`、`"nexus.mail_recall"`），从右往左按已知 MCP 名切分，因为 MCP 名和工具名都允许带点；前缀也可以是设备的显示名或 id（`"PC-B.screenshot"`）。toolsearch 里 `mcp_id` 为 `nexus` 的命中可以按原样 `tooluse(mcp_id="nexus", tool=...)`，`mcpdetail(mcp_id="nexus")` 列出这些网关工具。多处同名时优先当前设备，仍不唯一就报错并列出候选。`mcp_id` 变为可选，旧客户端照旧传 `mcp_id`、`tool`、`arguments` 不受影响。`mcpdetail` 仍可用，只是不再必须。

**结果也更省**：

- `exec_command`、`write_stdin`、`exec_wait`、`exec_kill` 的结果在网关处改成纯文本：一行头加原样输出，不再是换行被转义的 JSON。头的格式如 `[exit 0 · 1.2s · PC-A · bash]`，或 `[running · session 1004 · 50.0s · PC-A · bash] exec_wait(session_id=1004) to continue`；失败是 `isError` 加 `[error · PC-A] …`。原来的字段放进 `_meta["anx/exec"]`，没有 structuredContent，tools/list 里这几个工具也不再声明 outputSchema。不加 structuredContent 是有意的：Codex 只要结果里有 structuredContent 就只把它（JSON 字符串）交给模型、丢掉文本（codex-rs `CallToolResult::as_function_call_output_payload`），只放字段会让 Codex 看不到输出，放完整副本又回到转义的 JSON，而 ChatGPT 两份都读，等于翻倍。**升级须知**：升级网关前就列过工具的 MCP 会话还记着 0.8.34 的 outputSchema，Python / TypeScript SDK 的客户端会在命令已经执行之后把没有 structuredContent 的结果当错误；升级网关后请重连所有 MCP 客户端（Claude Code 里 `/mcp` 重连，ChatGPT 刷新连接器，正在跑的 API 运行重新开始）。设备插件本身的返回值契约不变（wake 等程序化调用方不受影响），所以对 0.8.34 设备同样生效。
- 未读邮件提醒默认只在未读集合变化时出现（`mailbox.notice.repeat` 默认改为 `"on_change"`），不再每个结果都带。
- 有两台以上设备在线时，其他设备工具的结果末尾带一行 `[device: <名字>]`，选错设备一眼能看出来。

已知代价：被延迟的工具（如 `curr_time`、`device_info`）在 Claude / Codex 的只读或逐项审批模式里只能经 `tooluse` 调用，而 `tooluse` 不在免审批清单里，所以每次会弹审批（agent-chat §19 的清单按工具名列出）。直接按名字调用不受影响。

### 20.2 等待上限：每次调用最多阻塞 50 秒

MCP 客户端自己会在约 60 秒时切断一次工具调用（Claude Code 实测 “exec_command timed out after 60s”），而 0.8.34 允许 `yield_time_ms` 到 150 秒。现在：

- 网关配置 `gateway.tool_wait_max_s`（默认 50，范围 5 到 `rpc_timeout_s - 10`）。网关对**设备工具**（包括还没升级的设备）在转发前把阻塞参数压到上限：`exec_command` / `write_stdin` 的 `yield_time_ms`、`exec_wait` 的 `timeout_ms`、`sleep` 的 `duration_ms`、`request_user_input` 的 `timeout_s`（未给时设为上限，因为设备默认 240 秒，比网关的 180 秒预算还长，这是 0.8.34 的旧问题）、`request_user_input_result` 的 `wait_s`。大值照收、静默压低，不报错。`sleep` 被压低时结果说明还剩多少。网关原生的 `mail_wait`、`ask_user(blocking=true)`、`file_copy_status(wait_ms)` 同样以它为上限，超时时返回可继续的句柄（`timed_out`、`ask_id`、`job_id`）。
- 设备设置 `limits.call_wait_max_s`（默认 50）在设备上做同样的限制，直连设备 MCP 的客户端也安全。
- 新工具 `exec_wait(session_id, timeout_ms=30000)`：等一个仍在运行的命令结束或超时，返回这段时间的新输出；超时后用同一个 id 再调。`write_stdin(chars="")` 仍然有效。没有 `exec_wait` 的 0.8.34 设备由网关提供它，转成 `write_stdin(chars="", yield_time_ms=timeout_ms)`。模型不需要定时器或轮询。
- 客户端带了 `progressToken` 时，网关在等待设备、邮件、提问回答和复制状态期间每 10 秒发一次 MCP progress 通知（有的客户端会因此延长超时）；不带就什么都不发。只是锦上添花，从不依赖它。
- 设备上 exec 会话在进程启动后立即登记：调用中途被取消（客户端放弃）时，进程仍在 `exec_list` 里，可以 `exec_wait` 或 `exec_kill`。POSIX 上命令在自己的进程组里运行，`exec_kill` 和 `\u0003` 能结束孙进程。
- 插件和 hub 连接器的工具不能安全地中途返回，不做限制；它们仍受 `rpc_timeout_s`（默认 180 秒）约束。
- **按客户端放宽上限**：MCP 地址带 `?wait_max=<秒>`（5 到 86400，本机 MCP 只转发这一个查询参数）时，这个值就是该客户端的上限（客户端自己同意等那么久，见 §19.4 延长 MCP 等待）。`exec_command`、`write_stdin`、`exec_wait`、`sleep` 更长的等待由网关拆成多次设备调用（每次不超过 `tool_wait_max_s`，都在 Peer.call 的预算和设备的 `call_wait_max_s` 之内），第一次用工具本身，之后用 `exec_wait`（旧设备用 `write_stdin(chars="")`），输出拼接后按 `max_output_tokens` 首尾截断；每段之间核对调用方设备是否已锁定；后面某段失败（设备断线、插件重启、调用方被锁定）时，已经从设备取走的输出照样返回，不带退出码，附注 `wait interrupted: …; call exec_wait to continue`。`request_user_input` 的 `timeout_s`（设备自己的提问超时）和 `request_user_input_result` 仍以 `tool_wait_max_s` 为上限；网关本地的 `mail_wait`、`ask_user(blocking)`、`file_copy_status(wait_ms)` 用这个客户端的上限。tools/list 也带同样的查询，这几个工具说明里的 “max 50000” 换成这个客户端的值。HTTP 流由 sse_starlette 每 15 秒发一次 `: ping` 注释保活；客户端断开时处理协程被取消，正在进行的设备调用随之取消（Peer.call 发 cancel），命令本身继续运行。不带 `wait_max` 的客户端仍是 50 秒。
- **等待地址（wait URL，`agent_nexus/wait_urls.py`）**：仍在运行的 exec 结果（以及未结束的 `file_copy` / `file_copy_status`）带一个能力地址，头里多一行 `wait: curl -sN <地址>`，`_meta["anx/exec"]["wait_url"]` 和复制结果的 `wait_url` 也有。`GET /wait/<令牌>` 以 `text/plain` 分块输出任务的输出直到结束，最后一行 `[anx] exit N` / `[anx] killed (signal N)` / `[anx] device offline; job may still be running (call exec_wait)` / `[anx] revoked` / `[anx] copy done: …`（复制进度行是 `[anx] copying …`，不会被当成结束；地址失效时 404 `[anx] not found or expired …`）。任务所在设备或签发设备断线时，流最多等 3 分钟（`OFFLINE_GRACE_S`，期间写保活行）让它重连，之后用新的 Peer 以同一个 `since` 继续；复制状态 `unknown` 也同样等。流写出的进度记在令牌上，同一地址再次请求从那里继续。令牌 = HMAC(进程内随机密钥, 任务 + 签发者 + 签发者的代数) 的 192 位（同一任务同一签发者重复调用得到同一个地址；设备锁定或吊销时代数加一，之后再签发的是新令牌，旧地址不会复活），只保存它的 SHA-256，查找用常数时间比较；绑定一台设备上的一个任务（设备插件的随机 job uid，插件重启后会话号重用也不会串到别的进程；旧设备退回会话号），只读；任务结束 10 分钟后失效（复制任务的结束也由 `file_copy_status` 的结果触发），没人看到结束的令牌在最后一次使用 24 小时后失效，最长 7 天，每个签发者最多 200 个、每个令牌最多 4 个并发流；网关重启后全部失效。经 `/mcp/device`（设备的本机 MCP）签发的令牌只接受那台设备的凭据（`Authorization` + `X-ANX-Device`，否则 404），设备锁定时 423，`lock_report` 锁定或吊销凭据时立即作废，每段之间也再核对；地址前缀用本机 MCP 加的 `x-anx-wait-base: http://127.0.0.1:<端口>`（只在 `/mcp/device` 上可信），本机控制台的 `GET /wait/<令牌>` 做与 `/mcp` 相同的检查（回环、开关、账户、锁定、加入）后带设备凭据转发。主人直接连网关签发的令牌是纯能力地址，用 `public_url`。网关每段调用设备的内部工具 `exec_tail(session_id, job, since, timeout_ms)`（`_meta["anx/internal"]`，不出现在 tools/list 和 toolsearch）：不消耗输出（MCP 客户端的 `exec_wait` 照样拿到），并刷新 `last_used`（以前没人轮询的命令 1 小时后会被当作闲置杀掉）；没有它的旧设备退回消耗式的 `exec_wait`。设备的输出缓冲受 `limits.max_buffer_chars` 限制（以前无上限），结束后再保留最后约 64 KB 供 `exec_tail` 读。流用原始 ASGI 写，自己监听 `http.disconnect`（Starlette 的 StreamingResponse 静默时发现不了断开），断开即取消正在进行的设备调用；50 秒没输出写一行 `[anx] still running (…)`（`?quiet=1` 不写）。响应头 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`X-Accel-Buffering: no`。uvicorn 访问日志里 `/wait/<令牌>` 和 `/media/<令牌>` 改写成 `/***`。网关 MCP instructions 和对话提示（`devices_cli`）各加一句：长任务用自己 shell 的后台任务等。

### 20.3 默认设备

`workspace_id` 在所有工具上仍是可选参数（无会话的客户端、在两台设备之间交替时需要它）。不传时按顺序：

1. 本次调用所在 MCP 会话里 `use_device` 选的设备（只对有会话的传输有效：网关 `/mcp` 默认 `stateless`，本机 MCP 也是无会话的，每个请求都是新会话，此时这一步拿不到东西）；
2. 经设备的本机 MCP（`/mcp/device`，`client_id = device:<id>`）调用时，就是这台设备自己（默认工作目录），即使没调用过 `use_device`；
3. 网关配置的 `default_workspace`；
4. 只有一台设备在线时就是它（有多个工作目录时用 `default`）；
5. 否则返回明确的错误，列出在线设备，提示 `use_device` 或传 `workspace_id`，**从不随机选设备**。

因为默认的传输都不保留会话，INSTRUCTIONS 和 `use_device` 的 `hint` 不再说“当前设备”，而是无条件要求：之后凡是发给这台设备的调用（包括 `mail_*`、`ask_user`）都带上返回的 `workspace_id`，并写明不带时会去哪里（本机 MCP：这台设备自己；否则：默认设备，多台在线时被拒绝）。没有把选择按设备或 client_id 存到网关：同一台电脑上经本机 MCP 的多个会话（Claude Code、Codex 同时开着）共用同一个身份，存下来会让一个会话的 `use_device` 把另一个会话的命令改道到别的设备，这比报错更糟。

不带句柄的调用不再用每个请求新生成的 session id 作为上游插件会话的作用域（无会话传输下这会让每次调用都新开一个插件会话，一小时内约 256 次就会撞上 `max_sessions`），而是用 `device:<id>` 或 `default`。

邮箱身份不受第 2 步影响：没有 `use_device` 就没有邮箱地址。`mail_inbox`、`mail_read`、`mail_wait`、`mail_bye`、`mail_recall` 的 `workspace_id` 也改为可选（`schemas/mail-tools.v1.json` 同步），能从有会话的选择中取到地址时可以不传，取不到时报错提示先 `use_device`。

### 20.4 shell：执行的是命令，由模型选 shell

`exec_command` 用来在 shell 里执行**命令**，不是跑脚本：没有 python 解释器模式，也没有脚本参数。模型自己选 shell：

- `shell` 取 `bash`、`sh`、`zsh`、`pwsh`、`powershell`、`cmd`（大小写不限，可带 `.exe`）。不传时仍是原来的默认 shell（Windows 上有 Git Bash 用 Git Bash，否则 PowerShell；其他系统 `/bin/bash`）。传一个已存在的路径照旧可用（向后兼容，不写进说明）。
- 每台设备自己检测有哪些 shell（在设备插件里、以执行命令的账户检测，5 分钟缓存），通过 `device_info` 的 `shells`（默认在前）、`shell_default` 和 Windows 上的 `shell_paths` 上报；`device_list` 和 `use_device` 的结果里都有 `shells`，exec 结果头里写着实际用的 shell。
- Windows 上的 `bash` 只会是真的 bash：配置的 `bash_path`、`git` 所在的 Git、`Program Files` / `LOCALAPPDATA` 下的 Git、`C:\msys64`（MSYS2）、`C:\cygwin64`（Cygwin），最后才是 WSL（`wsl -l -q` 有发行版，且不是 SYSTEM 账户）。**从不用 `System32\bash.exe`**（WSL 启动器，CreateProcess 会先于 PATH 找到它），名字一律先解析成绝对路径，工作目录里的同名 exe 也劫持不了。Git Bash 存在时模型在 Windows 上也可以一直用 bash 语法。
- 设备没有所请求的 shell 时返回错误：`shell 'zsh' is not available on <主机名>; available: powershell, pwsh, cmd, bash (default: bash)`。
- 设备设置 `shells`（如 `{"bash": "D:\\Git\\bin\\bash.exe"}`）可以覆盖检测结果。
- 可选参数 `stdin`：作为命令的标准输入写入，然后关闭（EOF），相当于 `cmd < file`。要交互输入时不传它，改用 `write_stdin`。

Windows 上不再多一层转义（POSIX 上 execve 没有命令行解析，原样不变）：

- bash / sh / zsh（Git Bash、MSYS2、Cygwin、WSL）：命令放在环境变量 `ANX_EXEC_CMD` 里，argv 是固定脚本 `eval "unset ANX_EXEC_CMD; $ANX_EXEC_CMD"`，用户的文本不经过 Cygwin 的命令行解析和通配符展开，命令里也看不到多出来的 shell 变量或环境变量。WSL 另加 `WSLENV=ANX_EXEC_CMD/u`；配置的 `bash_path`、`shells` 覆盖或显式路径指向 WSL 启动器（`System32\bash.exe`、`wsl.exe`、`WindowsApps\bash.exe`）时同样加，否则 Linux 一侧拿到空命令、什么都不做却返回 0。
- cmd：`"<cmd.exe>" /d /s /c "<命令>"` 原样交给 CreateProcess（不经过 `list2cmdline`），和人在提示符里敲的一样；`/d` 与 0.8.34 一致，注册表里的 AutoRun（conda init、clink）不会在每条命令前运行。0.8.34 经 `list2cmdline` 把 `"` 转成 `\"`，cmd 不认，`echo "a b"`、`dir "C:\Program Files"` 都会坏，这是修复。asyncio 的公开接口做不到“原样命令行 + /d”，所以这里用 `loop._make_subprocess_transport` 传字符串参数。
- PowerShell：仍是 `-Command`，和以前一样。

其他细节：

- WSL 的 bash 只有在发行版里真有 `/bin/bash` 时才上报（`wsl -d <名> -e test -x /bin/bash`，随检测缓存）；`docker-desktop`、`docker-desktop-data` 不算。只装了 Docker Desktop 的电脑不会被说成有 bash。
- 检测（可能要启动 `wsl.exe`，首次几秒）在线程里跑，不阻塞设备的事件循环；缓存命中时直接返回。
- `stdin` 在后台写入：命令不读输入、输入又大于管道缓冲时，调用仍在 `yield_time_ms` 内返回 session_id。
- `device_list`、`use_device` 带 `shell_default`；网关列出的 `exec_command` 说明不写某一台设备的默认 shell（多台设备共用一份列表），写“默认是该设备自己的，见 device_list 的 shells 第一个”；只有本机 MCP 列出的是这台设备的“default here”。
- 0.8.34 的 Windows 设备没有 Git Bash 时，说明映射成 `shell: powershell|cmd (… no bash on this machine)`，网关直接拒绝发给它的 `shell="bash"`（否则 CreateProcess 会找到 `System32\bash.exe` 跑进 WSL）。

需要在真实 Windows 上确认的：cmd 的引号修复与 `/d`、Git Bash 下单引号与通配符、WSL 在 SYSTEM 账户下不出现、只有 Docker Desktop 时不报 bash。

## 21. Agent 对话：一个会话只有一个写入进程（Codex 写入锁、分叉继续）

背景（主人的 Windows 电脑，codex-cli 0.164.0 实测）：Codex 写一个 thread 时在 `~/.codex/thread-writer-locks/<thread>.lock` 上持有系统锁，进程退出时删掉这个文件。锁被别人持有时 `codex exec resume` 打印 `ERROR codex_core::session: Failed to create session: thread-store conflict: thread X already has an active writer` 和 `Error: thread/resume: thread/resume failed: thread X already has an active writer (code -32600)`，退出码 1，没有任何 JSON 事件。`codex exec fork <SESSION_ID> <PROMPT>`（选项同 exec，必须带提示词）在源 thread 被锁时照样能用：`thread.started` 给出一个新的 thread id，正常跑完这一轮。一直开着的 Codex 桌面版和我们共用 `~/.codex`，它加载过的会话都持有写入锁。以前对话里快速连发、或者另一个窗口接管同一个运行时会撞上这个错误，界面上显示成“Codex 意外退出（退出码 1）”。

- **下一轮先等上一轮的进程退出**（`runner.Runs._settle`）：Codex 先打印 `turn.completed` / `turn.failed`，进程过一会儿才退出、才放开锁。`agent_run_send`（以及 `agent_run_open` 接管已有运行时转发的那条消息）发现上一轮的按轮进程还活着，就先把用户消息和 `running` 状态推出去、立即返回，后台最多等 12 秒（`SETTLE_S`），不退出就结束整个进程树再等 3 秒，然后才启动 `exec resume`；这期间运行报告忙（`busy`，`agent_run_read` / `agent_run_list` 都是），再发消息得到 `busy`，点“停止”直接取消这一轮（不会再启动）。`_spawn` 不再悄悄覆盖一个活着的进程：真遇到了就结束它，并记为“正在退出”。
- **结束了但还没退出的进程**：停止、关闭、空闲回收、卡住的轮次被回收、被替换的进程，在真正退出之前按 (kind, 会话 id) 记着；续接这个会话（`send`，或关闭后马上重新 `agent_run_open`）先等它们退出（各最多 12 秒）。关机时这些进程也一起结束。
- **同一会话的打开串行化**（`AgentHub.agent_run_open`）：按 (kind, resume_id) 一把 asyncio 锁，第二个打开（两个标签页、云端和本机控制台同时）等第一个开完，再查 `_live_run` 时就看到它的运行，转为接管，不会起第二个 codex。
- **Windows：CLI 进程放进随管理器关闭而结束的作业对象**（`winjob`，和 supervisor 启动服务器一样：`CREATE_SUSPENDED` 启动、加入作业、再恢复；普通启动和服务以用户身份 `CreateProcessAsUser` 两条路都是）。管理器崩溃不会留下仍持有锁的 codex.exe。结束进程树时先列出所有子孙进程，`taskkill /T /F` 失败或启动器（node、cmd.exe）已经不在时，逐个结束它们。
- **写入冲突的处理**（`adapters.CodexExec`，按 stderr 识别）：
  - 冲突前 8 秒内（`OWN_WRITER_S`）我们自己这个会话的进程刚退出、被结束，或者还有一个正在退出：同一轮自动重试，最多 3 次，间隔 1.5 秒 × 次数；是同一轮（条目编号、附件、提示词前缀都不变），界面上看不到冲突。
  - 否则（别的进程占着，通常是 Codex 桌面版）：不再显示“意外退出”，而是一条 `error`，`code: "thread_busy"`、`action: "fork"`，文字“这个 Codex 会话正被另一个 Codex 进程占用（通常是 Codex 桌面版打开了同一个会话）。在 Codex 桌面版里切到别的会话或退出它后重试，或者点「分叉继续」在新会话里接着聊。”，状态 `failed`（同样带 `code`）。我们从不结束不是自己启动的进程。
  - 「分叉继续」：对话页在这条错误里放一个按钮，调用 `agent_run_send {rid, fork: true}`（不带提示词时重发上一条消息，不重复显示用户气泡）。注册表新增模板 `fork_command`（Codex：`{bin} exec --json --skip-git-repo-check -C {workdir} {options...} fork {resume_id} {prompt}`，选项位置和 `resume_command` 一样；图片的 `--image=` 紧跟在 `fork` 后面；自定义 CLI 也可以配置）。没有 `fork_command` 的 CLI 得到 `fork_unsupported`。`thread.started` 给出新 id 后运行就跟着新会话走：状态事件带 `forked_from` 和说明“已分叉到一个新会话继续（原会话保持不变）；之后的消息都发到这个新会话”；hub 把会话元数据（rid、地址、上下文、会话文件夹、模型）记到新 id 上，原会话的 `rid` 清掉，用户起的名字带过去，新 id 记下 `forked_from`（会话列表据此把分叉嵌在原会话下面，见 agent-chat.md §3）；对话页把当前会话切到新 id 并刷新会话列表（分叉的 rollout 带 `forked_from_id`，列表按 §3 的分叉规则显示）。之后的消息都 `exec resume <新 id>`。
- 测试：`tests/test_agents_runner.py`（假 codex 按 `FAKE_CODEX_LOCKS` 模拟写入锁）——快速连发等上一个进程退出且不杀它、不退出的进程被结束、等待期间停止取消这一轮、关闭后马上续接等被结束的进程、自己的锁残留时自动重试、外部占用得到 `thread_busy` 且分叉继续后跟随新 id、fork 的参数位置；`tests/test_agents_hub.py`——同一会话同时打开只起一个 CLI、分叉后元数据跟到新 id。

## 22. 远程桌面：采集/输入后端、拒绝码与协议常量（desktop/3 的钩子）

内置 VNC（`agent_nexus/vnc.py`）拆成可以分头改的几块，下一版的 macOS、DXGI、编码器和帧率工作都挂在这里：

- **编码器单独成模块** `agent_nexus/vnc_h264.py`：`H264Encoder`、`h264_available`、`encoded_size`、`MAX_SCALED_PIXELS`。`vnc.py` 原样再导出这些名字（`vnc.H264Encoder` 等），会话和测试照旧用 `vnc.` 前缀，也照旧可以打桩。
- **采集后端** `vnc.open_screen()`（会话开始和 `_recapture` 都用它，在会话的采集线程上调用）：
  - macOS：有 `agent_nexus/vnc_mac.py` 时用 `MacScreen`；
  - Windows：有 `agent_nexus/vnc_dxgi.py` 且已开启（模块的 `DEFAULT = True`，§22.8 起默认开；`ANX_DESKTOP_CAPTURE=dxgi` 强制）时用 `DxgiScreen`，打不开就记一条 WARNING，退回 GDI（`DxgiScreen` 自己也带着 GDI 退路：远程桌面会话、安全桌面、没有帧、旋转的输出）；
  - 其余，以及 `ANX_DESKTOP_CAPTURE=gdi`：`mss` 的 `Screen`（Windows GDI、X11）。
  - 模块按需 `importlib` 导入：没有这个模块（`vnc_mac` 见 22.1，`vnc_dxgi` 见 22.3）或它的依赖缺失（pyobjc、comtypes）都静默/带日志地退回，不影响其他平台。
- **采集接口**（`Screen` 的文档字符串是准）：`grab_raw() -> (bytes|buffer, (w, h), changed)`，`changed` 为 True/False 表示后端自己知道画面有没有变（DXGI 的累计帧、ScreenCaptureKit 的帧状态），None 表示不知道、由会话比较字节；旧的两项返回值按 None 处理。可选 `wait_change(timeout)`；`refresh_hz`（GDI：Windows 上 `GetDeviceCaps(VREFRESH)`，未知时 60）；`point_scale`（每个输入坐标单位对应的采集像素，Retina 为 2，输入后端自己除）。会话现在每帧只判断一次变化（后端给了就用后端的）；预取的画面过期被丢掉时，它的“有变化”不会跟着丢（下一张按“未知”比较）。
- **输入后端** `make_input()`：Windows `SendInput`、macOS 有 `vnc_mac.MacInput` 时用它、其余 XTEST；都没有就只读（和以前一样）。
- **拒绝码**：`vnc.available()` 返回 `(ok, why, code)`，`code` 是短 ASCII 名（`missing_dependency`、`no_display`、`no_desktop`；macOS 由 `vnc_mac.available()` 给，如 `mac_screen_permission`）。`DesktopService.serve` 的 ERROR 帧带 `{"error": "...", "code": "..."}`；会话助手（`session_helper.SessionRegistry`）的拒绝也带码：`no_desktop_user`、`no_session_helper`、`session_helper_timeout`。`vnc.GRANTABLE`（`mac_screen_permission`、`mac_accessibility_permission`）是主人在那台机器上就能修好的原因：web.py 照样提供桌面服务，让查看端拿到码和指引，而不是根本没有“远程桌面”。
- **关闭原因**：`remote.desktop_close_reason(error, code)` 把拒绝变成 WebSocket 关闭码 4404 的 reason：`code:<x> <中文说明>`，ASCII 码在前，整体按 UTF-8 截到 123 字节以内（RFC 6455；一个汉字 3 字节，以前按字符截 120 个会超长），在字符边界截断。查看端按 `code:` 自己显示中文指引（Track B）。
- **协议常量**（私有负数伪编码，旧主机只做成员判断，收到也无害）：`ANX_FPS_BASE = -0x414E5000`，查看端发 `ANX_FPS_BASE - fps`（1..`ANX_FPS_MAX`=240；0 或不发为“自动”）；`ANX_KEEPALIVE = ANX_FPS_BASE + 1` 表示要静止时的心跳。会话解析成 `fps`、`keepalive` 字段，行为见 22.2（主机循环）。
- **特性**：能处理这些的主机宣告 `desktop/3`（web.py、`features.AGENT_OPTIONAL_FEATURES`）；设备列表多一个 `desktop_fps`（对端有 `desktop/3`），查看端据此决定是否提供 60 以上的帧率。
- 测试：`tests/test_desktop_video.py`——再导出、`open_screen` 的选择与退回、macOS 输入分派、`available` 的码与 macOS 委托、ERROR 帧带码且关闭原因不超过 123 字节、帧率/心跳伪编码的解析、后端 `changed` 取代字节比较、刷新率（假的 user32/gdi32）、`desktop/3` → `desktop_fps`、`capture_hz` → `desktop_hz`（假的 Quartz）、`_recapture` 把新屏幕交给输入后端。

**查看端（`static/local/desktop.js`；noVNC 子类在 `static/local/desktop-rfb.js`，纯逻辑在 `static/local/desktop-protocol.js`，两者都不依赖 DOM 和 `/ui/`，node 测试直接加载——子类套在一个假的 RFB 上，检查真正发出的 SetEncodings 和指针节流）：**

- **帧率**：控制中心（§22.7）的“画面”一组在“画质”下面有“帧率”（自动/15/30/60/90/120/144），和画质一样按设备存在 localStorage `anx.desktop.<id>` 的 `fps`（0 = 自动，默认）。90 以上只对 `desktop_fps`（`desktop/3`）的主机提供；旧主机最多 60，而且什么都不发（它的循环本来就是 60）。设备列表还没回来时也什么都不发，回来后再发一次。发送的是 SetEncodings 末尾追加的 `ANX_FPS_BASE - fps`（自动不发）和 `ANX_KEEPALIVE`；改设置时调用 `rfb._sendEncodings()` 立即生效，不重连（和画质一样）。
- **指针频率**：noVNC 每 17 ms 才发一次鼠标移动（`MOUSE_MOVE_DELAY`），而浏览器的 `mousemove` 本来就每帧才来一次，拖动窗口时两者叠加。子类改听 `pointerrawupdate`（鼠标一报告就来，`_handleRawMove`），收到过一次之后不再理会 `mousemove`；没有这个事件的浏览器、触摸和笔照旧走 `mousemove`。两次移动至少隔 `MOVE_GAP` = 5 ms：125 Hz 的鼠标每次都发，1000 Hz 的约每秒 200 次，最后一个位置总会补发；和帧率无关。坐标取整，和 `mousemove` 一致，指针不会差一个像素来回跳。实测（真实页面 + 真实会话，60 Hz，往返 7 ms）：从动鼠标到画面更新平均 58 → 45 ms，1000 Hz 鼠标 42 ms。升级 noVNC 时 `tests/test_desktop_viewer.cjs` 会检查用到的几个内部名还在。
- **静止**：帧率为 0 时状态写“静止”而不是“0fps”（旧主机静止时什么都不发，也是静止）。
- **拒绝指引**：子类重写 `_socketClose` 记下关闭码和 reason，`closeOutcome(close, attempts)` 决定怎么办。4404 不只是主机的拒绝：本机核心自己的隧道 / 网关失败（`web.py remote_desktop_socket`：`p2p_failed` 无法直连、`timeout`、`gateway_unreachable`、`no_relay`、`routing`）也用 4404，而且恰好发生在断网后的重连里。所以只有 `REFUSALS` 里的码才算拒绝：不再自动重连（重连只会再被拒），按 `code:` 显示中文标题、说明、步骤和“重试”按钮：`mac_screen_permission`、`mac_accessibility_permission`（系统设置 → 隐私与安全性 → 屏幕录制 / 辅助功能，必须本人在那台 Mac 前操作；未签名版本更新后要用“−”删掉再“+”加回）以及 `no_display`、`no_desktop`、`no_desktop_user`、`no_session_helper`、`session_helper_timeout`、`missing_dependency`。其中 `session_helper_timeout` 是一时的：首次连接显示指引，重连中则继续退避重连。其他码和纯文本 reason（旧核心、旧主机）：重连中照常退避重连（5 次，提示里是原文）；首次连接显示中性的“无法连接这台设备的桌面”+ 原文 +“重试”，不说“拒绝”。状态胶囊：可授权的为“需要授权”，其余拒绝为“无法共享”，连接失败为“无法直连”。本机核心这几处的 reason 也改用 `remote.desktop_close_reason(exc.message, exc.code)`：带上码，并按 UTF-8 字节截到 123 以内——以前按字符截 120 个，中文的“无法直连：…”可到 360 字节，关闭帧被拒，查看端只看到 1006 没有原因。
- **Mac 权限（设备列表的 `desktop_mac_permissions`，Track A）**：设备页里其他 Mac 缺权限时，名字旁有“需要屏幕录制权限”/“只能查看”标签（悬停是步骤）；本机是 Mac 且缺权限时，本机卡片有“授予…权限”（`POST /api/desktop/permissions {"action": "request"}`，经桌面 App 让 macOS 弹窗）和每个缺的权限各一个“打开…设置”（`open_screen` / `open_accessibility`；只缺一个时就叫“打开设置”）——只放在本机卡片上，因为授权只能在那台 Mac 前做。本机卡片的权限来自网关的在线信息，客户端随目录约 30 秒才报一次；所以缺权限时设备页每次刷新（10 秒，点按钮后立即）另取 `GET /api/desktop/permissions` 的本机实况，授权后很快消失。查看端的栏在缺“辅助功能”时显示“只能查看”（缺屏幕录制时“未授权录屏”）。
- **主机上限**：主机在设备块里报 `desktop_hz`（`vnc.capture_hz()`：Windows `GetDeviceCaps` 的刷新率、macOS 主显示器模式的刷新率、其余 60；不开采集，随目录每 30 秒刷新），设备列表规范成 `desktop_hz`（1 < hz ≤ 1000 的整数，否则 None）。帧率选项高于它时写成“帧率 · 144 · 主机上限 60”（窄屏“144 fps（≤60）”），悬停说明（`fpsTitle`）写“主机上限 N fps（对方显示器刷新率）”：选高了不会多出画面，只降低延迟；自动在 ≥ 90 Hz 的主机上说明网络一直很好时能到 N。旧主机不报，就不显示。
- 尚未做：直接画到可见画布（B5）；GDI 的实际采集帧率（低于刷新率时）还不在“主机上限”里。

### 22.1 macOS：屏幕录制/辅助功能权限、Retina 与输入（Track A）

**为什么是黑屏**：没有“屏幕录制”权限时 macOS 不报错，只给一张假画面（一整块颜色，或只有壁纸），查看端看到的就是黑屏；没有“辅助功能”权限时 `CGEventPost` 的鼠标键盘事件被静默丢掉。两个权限都记在“负责进程”名下：核心是桌面 App 启动的子进程，所以系统设置里那一项叫 “Agent Nexus”；只能由主人本人在那台 Mac 前打开，程序不能远程替他打开。

- **`agent_nexus/vnc_mac.py`**（`vnc.available/open_screen/make_input` 在 darwin 上用它）：全部经 `ctypes` 调系统框架（CoreGraphics、ApplicationServices、CoreFoundation），第一次用到才加载，模块在任何平台都能导入（测试在 Linux 上用假对象跑），不需要新依赖；指针形状用 pyobjc 的 `AppKit`（pystray 在 macOS 上本来就带），导入不了就不发。
- **权限闸门**：`vnc_mac.available()` 用 `CGPreflightScreenCaptureAccess()`（只查询，不弹窗）；为 False 时返回 `(False, "macOS 未授予屏幕录制权限", "mac_screen_permission")`。`DesktopService.serve` 在发 READY 之前拒绝（ERROR 帧带码，查看端关闭原因 `code:mac_screen_permission`），每次拒绝记一条 WARNING，会话根本不开始。
- **纯色提示（不拒绝）**：`CGPreflightScreenCaptureAccess` 从 macOS 10.15 起就有，而 App 最低支持 11.0，所以受支持的系统总有答案，不再有“没答案时抓帧判断再拒绝”的分支（那条分支在实际系统上走不到；在没有这项权限的 10.14 上还会错误地要求授权）。macOS 的“有权限”也可能是错的（ad-hoc 签名更新后旧条目失效、macOS 15 的定期重新确认）：每个会话的前 5 帧若都是纯色（采样约 4096 个像素，亮度方差 < 2），`MacScreen` 记一条 WARNING 并置 `vnc_mac.flat_seen`，之后继续看，出现真实画面就清掉；下一个会话第一帧就有画面也清掉。`permissions()` 据此多一个 `"flat": true`（仅当 `screen` 为 true），查看端可以提示“可能需要在屏幕录制里删掉再加回 Agent Nexus，或显示器在睡眠”，但从不因此拒绝（显示器睡眠时画面也是纯色）。
- **向 macOS 请求，每个版本一次**：某种权限在一个 App 版本里第一次被拒（屏幕录制：serve 拒绝时；辅助功能：`MacInput` 打不开时），`vnc_mac.request_once(kind)` 请求一次，记在 `<数据目录>/.anx/mac-permissions.json`（`{"version": ..., "screen": 时间, "accessibility": 时间}`；换版本清零，因为未签名的新版本在 macOS 眼里是新程序，授权可能没了）。没有数据目录时只在本进程内记。请求经桌面 App 的 argv 动词 `--mac-permissions=request_screen|request_accessibility|request`（单实例插件转给正在运行的 App），这样弹窗和系统设置里的条目都属于 “Agent Nexus”；没有 App（从终端启动的核心）时由本进程直接调用 `CGRequestScreenCaptureAccess()` / `AXIsProcessTrustedWithOptions(prompt)`。只请求缺的那个；macOS 的屏幕录制弹窗每个 App 本来只弹一次，之后的请求只确保 App 出现在列表里。
- **Retina：点 vs 像素**：`MacScreen` 用 `CGDisplayCreateImage(CGMainDisplayID())` 抓主显示器的**像素**（Retina 的全分辨率；只接受每像素 32 位、每分量 8 位、像素格式位 `0xF0000` 为 0 的小端 alpha-first，即内存里 B,G,R,A——10 位打包的广色域图像同样是 32 位，靠后两项挡住；行尾对齐的填充在 `unpad` 里去掉。从 CFData 只拷一次：`from_address` 视图直接切行成帧，不再先 `string_at` 整块再切），`width/height` 是像素尺寸（编码器用它，会话一开始的帧缓冲就是对的，不再第一帧后重新布局）；`left/top` 是全局坐标里的**点**（CGEvent 用的坐标），`point_scale` = 像素宽 / 点宽（Retina 为 2），分辨率变了就跟着重算。`refresh_hz` 来自 `CGDisplayModeGetRefreshRate`（内建屏报 0 时按 60；ProMotion 报 120）。不支持的像素格式（`vnc_mac.Unsupported`）时永久退回 mss（名义分辨率，也就是点；`point_scale` 跟着它的尺寸，为 1）；显示器没给图（`CGDisplayCreateImage` 返回 NULL：睡眠、重新配置）只算暂时的，mss 先顶上，每 `RETRY_S`（1 秒）再试一次 Quartz，恢复就关掉 mss 回到像素。指针形状（`cursor`，会话每帧之后在采集线程上问）包在 `objc.autorelease_pool()` 里（Python 建的线程没有自动释放池，NSCursor/NSImage/NSData 会一直堆到线程结束），最多每 `CURSOR_EVERY_S`（0.1 秒）看一次；同一个 NSCursor 对象且热点没变就不做 TIFF，只有新对象才编码 TIFF、算键，键变了才生成图片。这是计划的第一阶段；ScreenCaptureKit（能直接告诉“有没有变化”）是下一步。
- **`MacInput`**（Quartz 事件，`CGEventPost(kCGHIDEventTap)`）：查看端坐标 → 会话换算成采集像素 → `left/top + 像素 / point_scale`。移动时按住了键就是对应键的拖动事件；左/右/中键按下抬起带点击计数（0.5 秒内、4 点以内再按算双击，按键分别计）；滚轮 RFB 位 8/16/32/64 → `CGEventCreateScrollWheelEvent2`，每格 3 行（和 Windows 一致）。键盘：特殊键（回车、退格、方向、F1-F20、小键盘等）查 keysym→kVK 表；字符按美式（ANSI）键位找物理键（Shift 由查看端自己发，所以 `!` 是 Shift+1），修饰键按 keysym 记“按住了哪些”（左右分开：按住左 Shift 时按放右 Shift，Shift 仍在），标志由这个集合算出，给每个事件 `CGEventSetFlags`（PC 键盘习惯：Ctrl→Control、Alt→Option、Win 键→Command；Caps Lock 按下切换）；表里没有的字符（é、中文等）用 `CGEventKeyboardSetUnicodeString` 直接输入文字。`AXIsProcessTrusted()` 为 False 时 `MacInput` 抛 `PermissionError`，`make_input` 记日志后会话只读（画面照常），并按上面的规则请求一次（在单独线程里：`make_input` 跑在会话的事件循环上，状态文件读写和弹窗不能卡住它）。会话采集失败重开（`Session._recapture` 换掉 `self.screen`，Track C 的代码，不更新输入）后，`MacInput.point` 发现自己那块屏幕已关闭，就改用当前打开的 `MacScreen`（模块里的弱引用集合；都是主显示器），所以缩放比例跟着新屏幕走。
- **给控制台的状态**：`vnc_mac.permissions()` = `{"screen": bool|None, "accessibility": bool|None, "flat": bool}`（`flat` 见上面的纯色提示）。
  - 设备块（`agent.LocalGateway.device_descriptor`，仅 darwin）多一个 `desktop_permissions`，随目录每 30 秒刷新；网关的设备列表（`devices.console_describe`）把它规范成 `desktop_mac_permissions`（两个布尔值，其余为 None，外加 `flat` 布尔；不是 Mac 为 None）。查看端/设备页据此在连接前就显示“需要屏幕录制权限”/“只能查看”。
  - 本机接口 `GET /api/desktop/permissions` → `{"supported": true, "screen", "accessibility", "desktop_app"}`（非 macOS：`{"supported": false}`）；`POST {"action": "request" | "request_screen" | "request_accessibility" | "open_screen" | "open_accessibility"}` → `{"supported": true, "via": "app"|"core"|"pane"|"none", ...当前状态}`（`none`：没有 App 且要的权限都已授予，无需请求，仍是 200）；缺权限却什么都没能请求时 409。按钮触发的请求不受“每版本一次”限制。
- **桌面 App（`desktop/src-tauri/src/macos.rs`）**：`extern "C"` 声明 CoreGraphics / ApplicationServices / CoreFoundation（不加 crate），FFI 只在 `cfg(target_os = "macos")` 下编译，其余平台每个操作都答 `{"supported": false}`。操作 `status`、`request`（缺哪个请求哪个）、`request_screen`、`request_accessibility`、`open_screen`、`open_accessibility`（`open x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture` / `?Privacy_Accessibility`）。唯一入口：argv 动词 `--mac-permissions=<op>`（verbs.rs，one-shot；第一实例只做这件事就退出）。控制台的「授予权限」按钮走 HTTP：`POST /api/desktop/permissions`（web.py）→ `vnc_mac` → `desktop.run_verb(--mac-permissions=...)`；没有对应的 Tauri 命令，`window.__ANX_DESKTOP__` 也不带 `permissions()`。
- **包与系统权限**：`desktop/src-tauri/Info.plist` 提供 `NSScreenCaptureUsageDescription`。输入用 `CGEventPost`，由辅助功能权限管理，不使用 Apple Events。主 App（`io.github.muxigame.agentnexus`）是 TCC 识别的负责进程。`Contents/Resources/runtime` 内的冻结核心 `core/anx` 和设备服务 `builtins/device/bin/anx-device` 分别使用固定的 `.core`、`.device` 标识。构建时先签运行时的每个 Mach-O，再由 Tauri 签整个 App 并生成 DMG 和更新包；事后重签单独的 App 不会改变已经生成的安装包。
- **为什么更新后可能失去授权**：ad-hoc 构建的指定要求（designated requirement）绑定本次代码哈希（cdhash），新版本会改变它。自签名版本的要求是 `identifier "<各自的标识>" and certificate leaf = H"<证书 SHA-1>"`。同一标识、同一张证书使这条要求跨构建保持不变。它不会自动授予任何新权限，也不能阻止用户或系统撤销授权。自签名不是 Developer ID 公证。
- **已有安装的首次迁移**：从 ad-hoc 升级到固定签名版，旧授权可能仍对应旧版。若“已授权”但录屏或输入仍失败，退出 App，在“系统设置 → 隐私与安全性 → 屏幕录制（或屏幕与系统音频录制）/辅助功能”里，只对失效的项目移除旧条目，重新添加“应用程序”中的 Agent Nexus 并允许，再重新打开 App。正常升级不清除权限、不改 TCC。验证跨更新授权时，在同一台测试机上给第一个固定签名版授权，确认可查看和控制，再从 App 内更新到第二个固定签名版，不再授权并复测。签名一致性测试不能代替这一步。
- **发布签名**：`release.yml` 要求两项 Actions Secrets `MACOS_SELFSIGN_P12` 与 `MACOS_SELFSIGN_PASSWORD`。一次性初始化使用 `scripts/macos_selfsign.py`，不要在每次 CI 中重建或覆盖证书。临时钥匙串由 `scripts/build_desktop.py` 管理，构建后恢复搜索列表、移除钥匙串和解出的文件；自签名不启用加固运行时或联网时间戳。CI 只接受 `scripts/verify_macos_release.py` 中固定的公开叶证书指纹。续期换证或改用 Developer ID 都需显式审核修改校验策略、提前提示可能需要重新授权；仅新增 Apple 签名环境变量不能默默切换。开发者的本地非发布构建仍可使用 Developer ID 或 ad-hoc。
- **产物复验**：在每个架构的 Mac 上执行 `uv run --frozen python scripts/verify_macos_release.py --dist dist --version <版本号> --arch <aarch64 或 x64>`。校验 Tauri 更新签名、签名中的版本、DMG 外层签名、只读挂载的 App 和解开更新包的 App 的签名、版本、架构、主进程和两个辅助程序的指定要求，以及两个包中对应程序的 cdhash 一致。feed 阶段另验两个平台链接与签名字段，任一失败均停止发布。
- 测试：`tests/test_desktop_mac.py`（权限闸门与码、拒绝帧/关闭原因/会话不开始/只请求一次、纯色只是提示不拒绝、`flat` 的置位与清除、每版本一次的状态文件、经 App 的动词与 `none`、像素/点/缩放/去填充/退回 mss、NULL 图像暂用 mss 后恢复、输入跟随重开的屏幕、像素格式检查与单次拷贝、指针在自动释放池里且限频、左右修饰键分开、Retina 会话端到端（帧缓冲是像素尺寸，点击落在点坐标）、鼠标拖动/双击/滚轮、键盘修饰键/美式键位/Unicode、无辅助功能时只读、设备块→设备列表、本机接口）；`tests/test_build_pipeline.py`（ad-hoc 签名覆盖、签名检查、Info.plist；签名方式的优先级与只配一半时报错、临时钥匙串的命令顺序/搜索列表恢复/失败时清理且不泄露密码、自签名构建把 SHA-1 交给 Tauri 而 secrets 不进环境、指定要求核对、`macos_selfsign.py` 生成 10 年代码签名证书且不打印秘密）；Rust `macos.rs`（操作解析与 vnc_mac.py 一致、只请求缺的、窗格、非 macOS 不支持、Info.plist）、`verbs.rs`（`--mac-permissions`）、`window_shell.rs`（桥接里的 `permissions`）。
- 尚未做：ScreenCaptureKit（`SCStream`，帧状态给出 `changed`、`wait_change`，也能按比例缩小采集）与 VideoToolbox（Track E）；Developer ID 签名与公证；自签名证书在 CI 上的首次实跑（secrets 由仓库所有者按上面的步骤添加）和更新后授权是否保留的实机确认；在 macOS 测试机 上实测（授权前看到指引而非黑屏、授权后方差与输入，以及**全像素采集的 CPU/内存带宽**：2x 屏每帧是点分辨率的 4 倍字节，5K iMac 约 59 MB/帧、MacBook Air 约 21 MB/帧，会话的逐字节比较和 BGRA→YUV 也按 4 倍算；若超预算，按比例限制采集或提前做 ScreenCaptureKit）；查看端（Track B）显示 `flat` 提示。（`Session._recapture` 现在也把新的屏幕交给输入后端：`self.input.screen = self.screen`，Windows/X11/macOS 都是。）

### 22.2 主机循环：输入唤醒、保温心跳、帧率与采集流水线（Track C）

`vnc.Session` / `vnc.Flow`。目标：画面静止很久之后，第一下鼠标键盘也立刻有反应；静止时查看端看到“静止”而不是断线；帧率可以由查看端选。

- **输入唤醒采集**：KeyEvent / PointerEvent 注入以后（`_touched`）记下时间，置 `poke` 事件，并把快速轮询延长到 `HOT_SECONDS`（2 秒）之后。静止时两次截屏之间的等待（`_idle_wait`）不再是 `asyncio.sleep`，而是等 `poke`，最多等一个轮询间隔：输入一来就醒，在输入之后 `INPUT_RECHECKS` = 4 / 12 / 25 毫秒各看一次（第一次给应用重绘的时间，后两次接住慢一点的重绘），即使还没看到变化。“看过没有”按最近一次真正开始截屏的时刻（`looked_at`，H.264 和 JPEG 两条路径都记）算，不按节奏用的 `last_capture`（流水线采集记的是它的帧时刻，可能比真正截屏晚一个采集耗时，会跳过 4 / 12 毫秒那两次；JPEG 路径以前根本不记，输入之后静止画面会变成忙循环）。以前静止 2 秒后每 50 毫秒才看一次（Windows 上约 62 毫秒），输入不会叫醒它，第一下要等一整个轮询再加一次截屏。
- **静止轮询** `IDLE_POLL_STILL` 从 50 降到 33 毫秒。后端有 `wait_change(timeout)`（DXGI、ScreenCaptureKit）时完全不轮询：采集线程上等变化（`wait_change` 返回 False 表示超时、没变，这次就不截屏），每 `IDLE_POLL_STILL` 回到事件循环一趟，处理心跳、关键帧请求和指针形状。
- **Windows 1 毫秒计时器**：会话期间 `timeBeginPeriod(1)`（`_timer_resolution`，ctypes winmm），结束时在 `finally` 里 `timeEndPeriod(1)`；不然每个 asyncio 等待至少 15.6 毫秒。代价是有人在看时整机的计时器频率和功耗高一点。
- **采集流水线**（取代 `_prefetch`）：截屏都在会话的采集线程上（mss 的句柄按线程），一次采集（`_capture_job`）在线程里用 `time.sleep` 睡到它的时刻、截屏、再判断“有没有变”——后端给了 `changed` 就用它，否则和上一张**编码过的**画面比一次字节（大画面的 memcmp 不再在事件循环上，也只比一次）。画面在动时，下一张在本帧编码、发送的同时就排进采集线程（时刻 = 本次采集 + 帧间隔 − 采集耗时），一次只排一张，结果就是最新的画面；拿到时已经太旧（> max(50 ms, 2 个帧间隔)）就重截，旧那张的“有变化”带过去不丢。编码在会话自己的编码线程上（按顺序，同一个编码器不会同时被两个线程用；会话结束时编码器也在这个线程上关闭）。指针形状的查询先于下一次采集排进采集线程，和编码同时进行，不挡在帧前面；编码器这一帧没出数据时指针形状单独发，不再丢。
- **补充帧到输出变小为止**：变化之后把同一张画面再编最多 `SETTLE_FRAMES` = 4 帧，有两个用处：压帧的编码器（`encoder.holds`，Track E 的探测给出；没有这个属性按“会压帧”算）要有后续帧才吐出最后的变化；所有编码器在大变化后的几帧里细化画面（码率缓冲按帧收紧时——`ANX_DESKTOP_VBV_FRAMES`，默认 0.5 秒不是——大变化的第一帧明显模糊）。一旦某次输出小于 `SETTLE_SMALL`（2 KB，画面已经细化到头）就停；压帧的编码器还要先有 `SETTLE_OUTPUTS` = 2 帧补充帧出了数据（变化已经吐出来）。不压帧的编码器变化那一帧本身就小（光标、小改动）时一帧都不多发。曾经只给 `holds` 为真的编码器发补充帧：探测说 NVENC、x264、MF 都不压帧，结果它们在大变化后一直停在模糊的第一帧，直到下一次变化。
- **保温**（查看端在 SetEncodings 里带了 `ANX_KEEPALIVE`，且回应 Fence）：画面静止时每 `KEEPALIVE_INTERVAL` = 200 毫秒发一个单独的 ServerFence（约 20 字节，未回应的不超过 4 个），回应是新的往返时间样本（不算投递速率样本：没带字节），让网络统计、Wi-Fi、NAT 和隧道保持热身，查看端也知道主机还在（显示“静止”）。可选的解码器保温：`REPEAT_HZ`（默认 0，关）> 0 时，静止 `REPEAT_AFTER` 秒后按这个频率重编上一张画面，一旦某次重复帧 ≥ `REPEAT_MAX_BYTES`（2 KB，x264 还在细化）就停到下次变化；默认关，因为它会让查看端的帧率不为 0。
- **Flow 不用旧数据**：`rtt_min`、`rtt_recent`、`rate` 取值前先按时间丢掉窗口外的样本（以前只在收到回应时才清，静止很久以后还在用几分钟前的数字）；`_control` 只在最新的往返样本不超过 `FRESH_SAMPLE` = 1 秒时才把码率 ×1.5。
- **帧率**（`ANX_FPS_BASE - fps`）：
  - 选了帧率：帧间隔 = 1 / min(fps, 显示器刷新率 `screen.refresh_hz`)；码率上限 = `H264_BITRATE[画质] × min(2, fps/60)`（每帧的比特数大致不变）；编码器的 `context.framerate` 也是这个值。
  - 自动：和以前一样按码率 60/30/15；显示器 ≥ 90 Hz 且链路干净（有 Fence、最新样本新鲜、目标码率已到上限、没被窗口挡住）时到显示器的刷新率。都不超过刷新率。“干净”带滞回（`_follow_fast`，每个控制步一次）：连续 `FAST_AFTER` = 3 步干净才升到刷新率，连续 `FAST_DROP` = 2 步不干净才回到 60——编码器被告知的帧率（`_encoder_fps`）就是实际的节奏（VBV 按帧算：报 60、实际 144 时缓冲松了约 2.4 倍；报 60、实际 15 时紧了 4 倍），每次改帧率都是一次 `set_fps`（NVENC 上带 IDR）或重开，不能每秒来回翻。
  - 编码器：`H264Encoder(width, height, bitrate, fps=...)`——构造函数接受 `fps`（或 `**kwargs`）时才传，旧的和测试的假编码器照旧三个参数。编码器有 `fps` 属性且和会话要的不同时：有 `set_fps(fps) -> bool` 就用，否则重开（带关键帧）。握手时预热的编码器（按自动的 60 打开）也先试 `set_fps`，查看端选了固定帧率时不必再开一次硬件编码器（几百毫秒）；要关的编码器都在编码线程上关。
  - 新的帧率和码率上限在下一次采集前生效（不会在编码中途改编码器）；日志记一行所选帧率和显示器刷新率（超过刷新率时说明按刷新率封顶）。
- **帧间隔要等满**（`_pace`）：3.13 以前的 Python 在 Windows 上，asyncio 的时钟每 15.6 ms 才走一格，一格以内到期的定时器会随下一条消息一起提前触发。拖动时鼠标消息不断，等于没有限速：走显卡直接编码时，60 fps 上限实际发出 117～163 张，多出来的是同一张画面的补充帧，原画因此从 23 变成 62 Mbit/s（RTX 4060 实测），超过发送上限后积压、丢弃、补关键帧。现在醒来后没到时间就接着等，任何消息频率下都是 58～60 张。
- 测试（`tests/test_desktop_video.py`）：静止 1.5 秒后（静止轮询改成 1 秒）的鼠标事件在 150 毫秒内出帧，包括 10 毫秒后才重绘的情况；轮询间隔与输入后的复查时刻（假时钟）；`poke` 立即结束等待；心跳只在提供了 `ANX_KEEPALIVE` 时发、频率对；保温重复帧变贵后停止；帧率改变帧间隔、码率上限、编码器的帧率，并按刷新率封顶；不压帧的编码器变化帧小时没有补充帧、会压帧的最多到第 2 次输出、输出逐帧变小的编码器补到第一个小输出为止；JPEG 路径输入之后静止画面的截屏频率回到约 1/`IDLE_POLL_STILL`（不是忙循环）；流水线的帧时刻不算“看过”；自动帧率升降的滞回，编码器帧率跟着节奏；预热编码器用 `set_fps` 接受查看端的帧率、不重开；每次采集最多比一次字节且在采集线程上；有 `wait_change` 的后端静止时不截屏、变化后立即出帧；旧的往返样本不提高码率、过期样本被清掉；心跳的回应不算速率样本；Windows 计时器（假 winmm）。原有的节奏、画质、压帧编码器测试不变。
- **重开采集带上输入**：`_recapture`（锁屏/UAC、采集出错）换了屏幕对象后把它交给输入后端（`input.screen`），坐标原点和 Retina 比例跟着新的采集走。
- **回环实测（集成后，Linux，Xvfb 1920x1080，libx264，真实 `Session` + 回应 Fence 的假查看端，提供 H.264、连续更新、`ANX_KEEPALIVE`；一个 X 客户端在指针处重绘方块，代表“悬停时重绘”的程序）**：
  - 空闲 0.5 / 3 / 6 / 30 秒后发一个 PointerEvent → 第一帧到达：中位数 16.4 / 17.9 / 17.5 / 19.6 毫秒（最大 21 / 31 / 18 / 25；n = 15 / 8 / 6 / 3）。目标是“不论空闲多久，中位数 < 25 毫秒”：达到，且不再随空闲时间变长（以前 2 秒后要多等一个 50 毫秒的轮询）。
  - 静止时：每秒约 4.4 个心跳 Fence，约 0.6 kbit/s（目标 < 10 kbit/s），0 帧。
  - 持续动画时实际帧率：自动 / 60 / 120 / 144 都是 60.0（Xvfb 没有刷新率，按 60 封顶，符合设计）；假装显示器是 144 Hz（`refresh_hz = 144`）时，60 → 60.0，120 → 118.2，144 → 126.7（单核上 1080p 的 XGetImage + x264 每帧约 7 毫秒，加上测试里的重绘程序，跟不上 144）；自动仍是 60（4 秒内链路还没“干净”到上限，`FAST_AFTER`）。
  - Windows（Windows 测试机）没有做回环测：显示器处于休眠，测试不包括唤醒显示器或注入指针。按各部分的实测推算 GDI 路径：输入后 4 毫秒复查 + GDI 一张 28-33 毫秒 + NVENC 约 7-9 毫秒 ≈ 40-50 毫秒，在“< 45 毫秒”目标边上；DXGI 路径要等显示器亮着时实测。
- 尚未做：在 Windows 测试机 上用回环查看端测“空闲后输入 → 第一帧”的延迟（需要显示器亮着、可观测指针移动的授权测试条件）。

### 22.3 Windows：DXGI 桌面复制采集（Track D）

`agent_nexus/vnc_dxgi.py` 的 `DxgiScreen`，实现 `vnc.Screen` 的采集接口，由 `vnc.open_screen` 在 Windows 上选用。纯 ctypes（按序号调用 COM 虚表，序号对照 SDK 的 C 虚表；不依赖 comtypes / pywin32），只在 Windows 会话打开屏幕时导入，全部调用都在会话的采集线程上（D3D11 立即上下文不是线程安全的，执行状态也按线程算）。

- **为什么**：GDI（mss 的 BitBlt + GetDIBits）在 CPU 上拷一张 2560x1440 要 30-110 毫秒，最多约 26 帧/秒，而且静止时每看一眼都花这么多。桌面复制直接拿合成器的画面：`AcquireNextFrame` 一直等到桌面出新的一帧，所以它既是“有没有变化”的答案，也是帧时钟（不用比较字节，也不用轮询）；拷到 CPU 可读的暂存纹理再 `Map` 只要几毫秒。
- **选哪个输出**：主显示器（桌面坐标 0,0，和输入坐标一致），在真显卡上：跳过软件适配器（Microsoft Basic Render，VendorId 0x1414 或 `DXGI_ADAPTER_FLAG_SOFTWARE`）；虚拟显示适配器（UU / GameViewer、间接显示驱动）镜像主显示器时，已知显卡厂商（NVIDIA/AMD/Intel）优先（`pick_output`）。D3D11 设备建在这个输出所属的适配器上。GDI 退路（`_gdi_screen`）用 mss 里和这个输出矩形一致的显示器（`pick_monitor`：先按矩形，再按左上角，再找 0,0），不是简单的 `monitors[1]`——Windows 不保证 EnumDisplayMonitors 先列主显示器，否则 DXGI 和 GDI 来回切时会换成另一块屏、输入偏移也跟着错。`vendor_id` 留给编码器按厂商排序（Track E）。
- **接口**：`wait_change(timeout)` 就是 `AcquireNextFrame`，只移动了指针的帧不算（指针不在画面里），立即归还；拿到的新帧留到紧接着的 `grab_raw()` 读。`grab_raw()` 读那一帧，或者取上次以来累计的（`AcquireNextFrame(0)`）；`changed` 来自帧信息（`LastPresentTime` / `AccumulatedFrames`），什么都没有就返回上一张画面和 False。每行按 `RowPitch` 拷成紧凑的 BGRA（`tight_rows`）；`DesktopImageInSystemMemory` 时用 `MapDesktopSurface` 直接读。`refresh_hz` 取复制的模式（`ModeDesc.RefreshRate`）。`point_scale = 1`。打开（连接时和每次重建）时第一张画面必须来自“出了新画面”的帧：只动了指针的帧（`LastPresentTime` 和 `AccumulatedFrames` 都是 0）立即归还、继续等到期限——新建复制的表面在第一次出画面前可能是黑的，拿它当画面的话，静止屏幕会一直黑到下次重绘。`left/top/width/height` 跟着实际采集的东西变（改分辨率、DXGI 与 GDI 互切）；会话在 `run()` 里记下已布局的尺寸（`_known_screen`），H.264 路径拿到的画面尺寸和它不同就先重新布局、不把新尺寸的帧塞进旧编码器。
- **出错**：`DXGI_ERROR_ACCESS_LOST`（改分辨率、全屏程序、切换桌面）立即重建复制——在同一个 D3D11 设备和输出上重新 `DuplicateOutput`（`Duplication.duplicate()`，Windows 测试机 实测 0.36-0.44 毫秒；整套工厂/适配器枚举/建设备要 195 毫秒）。只有 `DEVICE_REMOVED` / `DEVICE_RESET` / `INVALID_CALL`、不是“会过去”的错误，或者同一个设备连续被拒超过 `DEVICE_REUSE_SECONDS`（60 秒，防止输出已经永久消失）时才整套重建。重建被拒（UAC、锁屏这类安全桌面，`E_ACCESSDENIED`）就先用 GDI，每 `RETRY_SECONDS`（2 秒）在留着的设备上再试一次（不到 1 毫秒，采集线程不再每 2 秒卡 0.35 秒），成功就切回 DXGI 并关掉 GDI。GDI 期间 `wait_change` 属性不存在（`hasattr` 为假），会话照常轮询 GDI、输入可以提前叫醒。GDI 在安全桌面上也读不到（用户进程的 BitBlt 读不了 Winlogon）：这时不抛异常（否则会话的 `_recapture` 每 0.5 秒关掉整个后端再开一个，每次建设备、发唤醒输入），而是返回最后一张画面、`changed=False`，每 `GDI_RETRY_SECONDS`（0.5 秒）重开一次 GDI，同时照常每 2 秒试 DXGI；一张画面都没有时才抛出。读帧失败（设备移除等）同样重建。旋转的输出（90/180/270）、不能复制的系统（远程桌面会话、没有 D3D11、`DXGI_ERROR_UNSUPPORTED`、找不到输出）：整个会话用 GDI。“是否永久”只有一个判断（`is_permanent`）：没有 `transient` 标记的异常（`WinDLL` 的 OSError、ctypes 参数错误、GDI 工厂抛的）在连接时、重建时和定时重试时都算永久，会话固定 GDI，不会每 2 秒整套重建一次。
- **显示器保持唤醒（必须）**：会话期间在采集线程上 `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)`，`close()` 时恢复（`Power`）。连接时发一次零位移的 `SendInput` 鼠标移动（指针不动），叫醒已经关掉的显示器：每个会话（按采集线程记，`threading.local`）只发一次，锁屏时会话反复重开屏幕也不会再注入；同一进程 30 秒内最多一次（多个观看者）。进程设为按显示器 DPI 感知（和 mss 一样），DXGI 的输出矩形和输入的虚拟屏幕度量都是物理像素。**隐私与安全的取舍**：一直持有 `ES_DISPLAY_REQUIRED` 会挡住屏幕保护程序和挂在它后面的“无操作自动锁定”，无人值守的被控端只要有人连着就一直亮屏、不锁。所以采集线程每 `POWER_TICK`（5 秒）看一次系统最后输入时间（`GetLastInputInfo`，观看者注入的输入和本地用户的都算），超过 `DISPLAY_IDLE_SECONDS`（15 分钟）没有任何输入就只保留 `ES_SYSTEM_REQUIRED`：机器不睡，但显示器超时、屏保和自动锁定照常发生；下一次输入再要回显示器。显示器睡了以后 DXGI 没有新帧（之前已经出过画面的会话里，“没有帧”算会过去的情况，不固定 GDI），GDI 照常顶上，输入把显示器叫醒后 2 秒内回到 DXGI。
- **没有第一帧**：打开后 `FIRST_FRAME_TIMEOUT`（500 毫秒）内没有任何帧，就先用 GDI，再试 `NO_FRAME_RETRIES`（2）次、间隔 2 秒，还没有就整个会话用 GDI。计划里写的是“没有帧就整个会话 GDI”；多试两次是因为唤醒输入之后显示器要一到三秒才亮，亮了就该换回 DXGI。重试用留着的设备，只花 `DuplicateOutput` 和最多 150 毫秒等帧。只有会话里 DXGI 从没出过画面时才计这两次；出过画面以后（显示器中途睡了）“没有帧”一直算会过去。
- **默认开启（§22.8）**：`DEFAULT = True`；`ANX_DESKTOP_CAPTURE=gdi` 强制 GDI，`dxgi` 强制 DXGI。以下是当初默认关闭时的记录：在 Windows 测试机 上实测（只看统计，不保存画面，不唤醒显示器）：COM 层工作正常（打开 198 毫秒，选中 RTX 3080 上的 `\\.\DISPLAY1`，2560x1440、60 Hz、未旋转，跳过了 Basic Render；同一块 RTX 3080 被枚举了两次，第二个没有输出），但测试时显示器处于休眠，复制 1 秒内没有任何帧，5 秒内 0 帧——正是计划里说的“显示器关着 DXGI 超时”；`DxgiScreen` 按设计在 500 毫秒后退到 GDI（打开共 738 毫秒），GDI 每张 32.6 毫秒（最快 29.1）、CPU 15.6 毫秒。显示器亮着时的帧率、每次 acquire/读帧耗时和 CPU 还没测到，所以默认仍关闭；需在显示器亮着的授权测试条件下测一次（目标：60 Hz 下 60 帧、每次读帧 ≤ 3 毫秒），达标后把 `DEFAULT` 改成 True。 2026-12-01 复测（同样只看统计，显示器处于休眠，未唤醒）：整套建设备 194.6 毫秒，`DuplicateOutput` 0.44 毫秒，在留着的设备上重新复制 0.36 毫秒；5 秒 0 帧（读帧、Map、行距这条数据通路在真机上仍未跑过）；GDI 每张 32.1 毫秒（最快 28.0）、CPU 5.1 毫秒。所以仍是 `DEFAULT = False`。
- 测试（`tests/test_desktop_dxgi.py`，假的复制 / GDI / 电源，任何平台都能跑）：帧来自 acquire、`changed` 来自帧信息、只动指针的帧不算并被归还；`wait_change` 留住帧、`grab_raw` 不再 acquire；ACCESS_LOST 和读帧失败重建；安全桌面退到 GDI（此时没有 `wait_change`），到时间重试、回到 DXGI；没有第一帧时重试两次后固定 GDI、显示器亮了就切回；不支持 / 旋转的输出固定 GDI；保持唤醒、关闭时释放、`wake=False` 不注入；GDI 也打不开时抛出并释放；`Power` 的执行状态标志、零位移输入（`INPUT` 40 字节）和 30 秒限频；`pick_output`；`tight_rows` 去掉行尾填充；HRESULT；`open_screen` 在 `ANX_DESKTOP_CAPTURE=dxgi` 时用它；会话的 `_capture_job` 用它的 `changed`、静止时不截屏。另外：打开时第一帧只动指针不算画面；ACCESS_LOST 在同一设备上重新复制（不重建工厂/设备）；安全桌面上在留着的设备上重试，被拒超过 60 秒整套重建一次；设备移除时整套重建；GDI 也失败时返回最后一张画面、不抛、按 0.5 秒重开 GDI；GDI 退路用 DXGI 那块显示器（`pick_monitor`）；没有 `transient` 的异常在重试时也固定 GDI；DXGI 出过画面后“没有帧”不固定 GDI；唤醒输入每个会话（线程）一次；无输入 15 分钟放开显示器、有输入再要回（含 `GetTickCount` 回绕）；采集线程按 `POWER_TICK` 调 `tick`；COM 层在假虚表上跑通（Python 回调搭的 vtable）：`duplicate` / `AcquireNextFrame` / 查询纹理 / 建暂存纹理（只建一次）/ `CopyResource` / `Map` 按 `RowPitch` 去填充 / `Unmap` / 释放顺序、`WAIT_TIMEOUT` 返回 None、`ACCESS_LOST` 抛可恢复错误、重新复制只释放复制和暂存纹理、`close` 释放其余。
- 尚未做：显示器亮着时的实测与默认开启；脏矩形（现在“有变化”按帧算，整帧拷贝）；画面留在 GPU 上直接喂 NVENC 的 D3D11 帧（不下载）；HDR（`DuplicateOutput1`）；锁屏/UAC 期间的画面（要 SYSTEM 和切换线程桌面，现在是保留最后一张画面，桌面回来后自动切回）。

### 22.4 编码器：码率缓冲、帧率、`holds`、按显卡排序与 macOS（Track E）

`agent_nexus/vnc_h264.py`。

- **构造**：`H264Encoder(width, height, bitrate, fps=60)`。`fps` 是会话的帧率（Track C 的 `_encoder_fps()`），用于打开时的 `context.framerate`（缓冲按帧设时也用于缓冲）。`set_fps(fps) -> bool`：x264、NVENC 原地处理、返回 True（PyAV 不许在打开后改 `framerate`，但时间戳本来就是实时的，要紧的只是缓冲；缓冲按秒时不变，不重配）；其余返回 False，由会话重开。
- **码率缓冲（VBV）** = 码率 × `VBV_SECONDS`（0.5 秒），x264 和 NVENC（CBR）都设 `rc_buffer_size`（同时 `max_bit_rate`）。x264 和以前一样；NVENC 以前用 FFmpeg 默认的 2 秒。**计划里的 1.5 帧没有作为默认**：实测（Windows 测试机，NVENC，2560x1440 满屏小字合成画面，8 Mbit/s，60 fps，解码后与原图比 PSNR）大变化后第一帧 1.5 帧缓冲 19 dB（0.25 秒 26、0.5 秒 33、2 秒 34）；更要紧的是静止后画面**停在约 25 dB 不再细化**（编码器输出掉到 ~120 字节一帧，会话的补充帧也因此停下），文字静止时一直糊（0.5 秒 35 dB，2 秒 35.5）。x264 本地同样（静止时约 22 对 28 dB）。紧缓冲换来的只是关键帧小（NVENC 80 KB 对 0.5 秒的 310 KB）——同样的比特摊到后面几帧上。0.5 秒保住 x264 原来的缓冲和 NVENC 的画质，NVENC 最大的一帧有了上限（310 对 335 KB）。
  - **`ANX_DESKTOP_VBV_FRAMES=1.5`**（等）：改为按会话帧率的帧数设缓冲（随 `set_fps` 变），大变化延迟低、画质如上，适合延迟比清晰更要紧的链路。
  - **x264 的第一帧**（查看端起步的那张画面）至少用 `FIRST_VBV_SECONDS` = 0.5 秒，编完换成配置的缓冲（默认相同，不变；按帧时收紧——真实 x264 测试验证收紧后下一帧确实受限，不只是属性变了）。只限第一帧。
  - **NVENC 不做“先松后紧”，缓冲没变时也不重写**（`_set_vbv`）：实测 FFmpeg 对 NVENC 的任何码率控制改动（缓冲、码率）都带一次强制 IDR。**会话每次调整 NVENC 的码率仍会出一张 IDR**（以前就是这样）；`vnc.py` 的 15% 迟滞因此对 NVENC 尤其重要。
- **intra-refresh**：x264 和 NVENC 都开（`intra-refresh=1`）；打不开时第二次尝试去掉它（`OPTIONAL`）。GOP 是无限长，所以实际几乎不变（实测帧大小相同），起始 IDR 和查看端要求的关键帧照旧是 IDR（x264 本地、NVENC 在 Windows 测试机 上都验证过：NAL 类型 5）。
- **`holds`**：探测时编两张空白帧，任何一张没有输出就是“会压帧”，会话据此决定补充帧（22.2）。异步的硬件编码器（Media Foundation、Quick Sync、AMF）和 VideoToolbox 固定算会压帧（`FORCED_HOLDS`）：空白帧编得快、当次就出，真实的 1440p 帧在负载下可能还没好（MF 实测两种都出现过），误判成“不压帧”会让最后的变化卡在编码器里。另外**自我纠正**：探测说不压帧的编码器之后任何一帧没有输出，`holds` 就变成 True 并记进进程的记忆（会话每帧读 `holds`，补充帧把这一帧推出来）。结果和打开成功的变体（像素格式、去掉的选项）一起按进程记住，下次打开不再探测。实测 Windows 测试机：NVENC、x264 不压帧。
- **编码中途失败**：`encode()` 抛错时 `H264Encoder.forget(name, pix_fmt)` 清掉记住的编码器和变体，并记下失败的 RGB 输入格式（如 `bgr0`），本进程不再先试它（否则每个新编码器又选回 `bgr0`，直到会话三次失败退回 JPEG）。
- **NVENC 直接吃 BGRA（`bgr0`）：默认关**，`ANX_DESKTOP_RGB_INPUT=1` 才开。计划以为能省 8-24 ms CPU，实测（RTX 3080，2560x1440，PyAV 19 自带的 FFmpeg）BGRA→NV12 那一步只要 1.8 ms（CPU 1.0 ms），而 `bgr0` 输入让 NVENC 每帧从 6.8 ms 变成 13.7 ms（上传 4 字节/像素而不是 1.5）：合计 13.7 对 8.6 ms，缩放时更差（5.0+7.8 对 1.5+3.9 ms）。代码保留（同尺寸时直接把复用的帧交给编码器，不经 swscale；缩放时在 `bgr0` 里缩放；打不开时退回 NV12），等画面本来就在显卡上（DXGI → D3D11 帧，Track D 的后续阶段）再用。
- **按显卡筛选**（`gpu_vendors()`，每进程一次；`order_candidates()`）：Windows 用 DXGI `EnumAdapters1` 的 `VendorId`（列出所有硬件适配器，包括没有显示输出的独显：Optimus/MSHybrid 笔记本的 NVIDIA/AMD；跳过软件适配器 Basic Render Driver），Linux 扫 `/sys/bus/pci/devices/*` 里 class 为 0x03xxxx 的显示控制器（不依赖 DRM 驱动：没加载 nvidia-drm 的无头服务器、只有 ASPEED BMC 一张 DRM 卡时也能看到 NVIDIA），macOS 不查。只去掉本机没有对应显卡的厂商编码器（NVENC→NVIDIA，Quick Sync→Intel，AMF→AMD，VAAPI→Intel/AMD），**其余保持原顺序**（NVENC 在前：能原地改码率；Optimus 笔记本不会因为 Intel 驱动显示器就换成 Quick Sync）；查不到就是原来的全部候选。曾用 `EnumDisplayDevicesW` 和 `/sys/class/drm`，都会漏掉没有显示输出的 GPU，把“排序”变成“删掉”。Windows 测试机：DXGI 查询 4.3 ms，适配器 NVIDIA×2 + Basic Render → `h264_nvenc, h264_mf, libx264`。`ANX_DESKTOP_ENCODER` 照旧直接指定。
- **macOS**：候选 `h264_videotoolbox, libx264`。VideoToolbox 选项 `realtime=1, prio_speed=1, allow_sw=0, profile=high`，无 B 帧；`prio_speed` 在旧 FFmpeg 上不认时第二次去掉。FFmpeg 的 `h264_metadata` 位流过滤器没有 `max_num_reorder_frames` 选项（PyAV 里 “Option not found”），所以 SPS 不声明“不重排”，浏览器可能多留一两帧：VideoToolbox 固定算“会压帧”（`FORCED_HOLDS`），由补充帧把最后的变化推出来。FFmpeg 对 VideoToolbox 没有运行中改码率，改码率时重开。
- **颜色**：BGRA 按 BT.709 换算，并写进流里（`BT709`）。查看端把高清画面当成 BT.709；以前用 swscale 默认的 BT.601，绿色 255 显示成 216（Mac、均衡 / 省流、CPU 通道都这样；显卡直编一直是对的）。
- **AV1 和 HEVC**（`BETTER`，`Av1Encoder`、`HevcEncoder` 是 `H264Encoder` 的子类，各自记住可用的变体）：只用实测过的显卡编码器，NVIDIA（`av1_nvenc` 从 RTX 40 系起、`hevc_nvenc`，预设 p4）和 Mac（`hevc_videotoolbox`，低码率时和 H.264 一样换普通模式）。
  - **探测在连接之前**：被控端在共享屏幕的进程启动时试开一次（`warm()`），放在用完就退出的子进程 `anx __encoders` 里（编码库留在常驻进程要多占 30~40 MB），没试出来就下次会话再试；没有对应显卡的机器不起这个进程。查看端打开页面时问浏览器每种能不能解、是不是硬件（`desktop-codecs.js` 的 `decoding`，约 50 ms），和连接同时进行。
  - **协商在握手里**：查看端在 SetEncodings 里按顺序列出想要的（`ANX_CODECS`，自动时是能硬解的 AV1 → HEVC），被控端用其中第一种自己能编的，所以第一张画面就是它；都没有就是 H.264。被控端还没试完时先用 H.264，试完自动换。hello 之后被控端发 `{"t":"codecs","encodes":["av1","hevc"]}`，只用来列控制中心“编码”的选项；手动选的排在最前，只能软解的也能选（标“（软解）”）。旧版任何一边不认识这些，就一直是 H.264。
  - **不另外通知实际编码**：查看端看每张画面的头几个字节（`pictureKind`），所以切换时不会错配；关键帧之前的别种画面不送解码器。
  - **退回**：编码器打不开或中途失败，这场会话不再用这种，换下一种；查看端 30 秒内解码失败两次，这个页面不再用它（`unfit`），换下一种。4:4:4 只有 H.264 有，开着时不用别的。
  - **码率**：自动和原画的上限乘 `BETTER_BITS`（0.6），画面一样；均衡和省流码率不变，画面更好。
  - **实测**（1080p60，拖窗口加滚动文字，PSNR 平均 / 最差）：RTX 4060 上 H.264 27 Mbit/s 43.2 / 38.0，AV1 15 Mbit/s 43.4 / 36.1，HEVC 15 Mbit/s 42.4 / 35.7；Mac（M6）上 H.264 27 Mbit/s 42.3 / 37.3，HEVC 15 Mbit/s 44.7 / 44.0，编码时间相同。AV1 硬解 0.5 ms 一张；软解 1080p 约 10 ms（P95 23 ms）、CPU 是 H.264 软解的 3 倍，1440p 23 ms（最差 155 ms），所以不自动用软解。
  - **浏览器**：Windows 的 WebView2 / Edge 解 HEVC 要装微软的“HEVC 视频扩展”，Chrome 不用；Mac 应用的 WebKit 刚打开页面时对 AV1、HEVC 先回答“不支持”（约 50 ms），`decoding` 会再问。
  - 测试：`tests/test_desktop_codecs.py`、`tests/test_desktop_viewer.cjs`、`tests/test_vnc_nvenc_native.py`。Intel、AMD 的 AV1 / HEVC 没有机器可测，没有放进来。VVC（H.266）没做：2027-01 实测 Edge / Chrome 159 和 Mac 的 WebKit 都不解，NVENC 也不编。
- 测试：`tests/test_desktop_encoder.py`（硬件编码器用假的 CodecContext，x264 真跑）——NVENC 默认 NV12、开了以后 `bgr0` 不转换/缩放时在 `bgr0` 里缩放/打不开退回 NV12 且去掉 intra-refresh、记住的变体不再探测；探测得出 `holds` 并被记住、MF/QSV/AMF 固定压帧、之后没输出的帧把 `holds` 改成 True；中途失败清掉变体且不再先试 `bgr0`；VBV 默认 0.5 秒不随帧率变、随码率变，按帧时随帧率变且 x264 第一帧宽松，真实 x264 收紧后第二帧确实受限；NVENC 的缓冲不会自己变（没有多余的 IDR）；固定码率的编码器 `set_fps` 返回 False；x264 开 intra-refresh 后起始和要求的关键帧仍是 IDR；macOS 候选与选项、`holds`；按显卡筛选（Optimus 笔记本保留 NVENC 且在前、只有 ASPEED+NVIDIA 的服务器保留 NVENC）、DXGI 适配器（跳过软件适配器）、PCI sysfs、出错时为空。`tests/test_desktop_video.py` 原有的 x264 码率测试照旧通过。
- 尚未做：按帧的紧缓冲要配合更长的细化（补充帧到画面真正清楚，而不是到输出变小——紧缓冲下 NVENC 静止时输出也很小但画面停在 ~25 dB），之后才能考虑把它设为默认；在 macOS 测试机 上实测 VideoToolbox（每帧都有输出、SPS 的重排、运行中改码率）；如果 SPS 的 `max_num_reorder_frames=0` 证明必要，需要自己改写 SPS 的 VUI（`h264_metadata` 做不到）。

### 22.5 卡顿与卡死：输入不挡画面、卡住的线程与链路、每个会话的统计（0.8.41）

主人反馈（0.8.40）：拖着窗口一直转时时不时卡一下；长时间远程会卡死，什么都点不了。两台 Windows 主机（桌面机、工作机）诊断时都离线，没能读到它们的日志；下面“已复现”的都是在 Linux 上用真实 `Session`（真实 x264，1280x720 移动的测试图，回应 Fence、每 16 ms 发一次拖动的假查看端）复现并修掉的，“怀疑”的是代码审查得出、还没有主机上的数据的。

- **机制已在 Linux 上复现，尚未在实体测试机上观察到：输入注入挡住了 Fence 的回应**。以前 `_messages` 读到 KeyEvent / PointerEvent 就 `await asyncio.to_thread(input.pointer, …)`，注入完才读下一条消息——后面的 Fence 回应也一起等。注入一次比查看端发鼠标的间隔（17 ms）慢（SendInput 后面挂着慢的低级钩子：输入法、安全软件），或者进程共用的默认线程池被别的活占着，回应就越积越晚，`Flow` 的窗口满了，画面停：复现里每次注入 20 ms 时 60 fps 掉到 10 fps、最长一帧间隔 1.6 秒；默认线程池忙时最长 7.3 秒；注入卡住一次（复现里人为让注入卡 30 秒）画面就完全停住，20 秒后 `Flow` 判定“查看端不回应”把会话断掉——这段时间里什么都点不了。这些延迟都是人为加的：还没有数据说明 Windows 测试机上 SendInput 真的慢或会卡住（看新统计行里的 input p95 / max）；真的安全桌面（锁屏、UAC）上 GDI 采集也会失败（见下面 `_recapture` 的心跳），不只是注入卡住。现在：
  - 输入进队列（`_queue_input`），由会话自己的输入线程（`anx-vnc-input`）按顺序注入（`_inject`），读消息的循环从不等注入；注入完照旧 `_touched()`（输入唤醒采集不变）。
  - 队列里的指针移动合并：按钮状态不变的移动（`input_mask` 判断）排在另一个移动后面时取代它（只有最新位置有用）；按下、松开、按键永远各占一个位置、顺序不变，也不跨按键合并。最多 `INPUT_QUEUE_MAX` = 512 个等着；满了以后，新来的移动或按键自动重复（已按下的键又一次按下）直接丢，别的事件先挤掉队列里最旧的移动 / 自动重复；没得挤时新的按下丢掉，**松开永远不丢**（丢了键或鼠标按钮就一直按在那台机器上；以前满了就丢最新的，按住一个键时注入卡住约 17 秒，自动重复就把队列填满、松开被丢），最多到 `INPUT_QUEUE_HARD` = 1024。丢弃计数、第一次记日志。输入线程取出事件时记下按着的键和按钮（`_held`），会话结束时还按着的（松开还在队列里、或查看端在按下和松开之间断了）由输入线程补发松开（`_release_held`，排在正在进行的注入后面）。一次注入超过 `INPUT_SLOW` = 250 ms 记日志（最多 10 秒一条）。
  - 同样的复现修好以后：注入 20 ms / 默认线程池忙 / 注入卡住 30 秒，三种情况都是 60 fps，帧间隔 p95 19-20 ms、最长 38-47 ms，卡住的 30 秒里画面照常（复现里采集一直正常；真的安全桌面上采集也失败，画面会停在锁屏前，但会话不断），注入恢复后补上最新位置。
- **机制已复现（构造的卡住，主机上还没看到）：卡住的线程或链路让会话永远停在一张画面上**。以前采集、编码、指针形状查询的结果和 `writer.drain()` 都没有时限：采集线程（驱动、桌面切换）或编码线程（硬件编码器）不回来、隧道的流不再收数据时，发送端永远等着，查看端的 socket 还开着，只是画面不动、点了也看不到反应。现在：
  - 采集、编码、指针形状查询都要在 `WORK_TIMEOUT` = 15 秒内回来（`_bounded`），否则记日志、结束会话（`_Stuck`，是一种 `ConnectionError`；不再在卡住的采集线程上排一次重开，关闭屏幕也不等它），查看端重连，新会话用新的线程。
  - 每次写都最多等 `STALL_TIMEOUT` = 20 秒让链路收走（`_drain`），否则结束会话。
  - 查看端：desktop/3 的主机静止时每 200 ms 也有心跳，页面可见时 `STUCK_MS` = 10 秒一个字节都没收到，就断开这个会话（`dropStuck`，先摘掉它的 disconnect 处理）并按 `RECONNECT_DELAYS` 退避重连（`desktop-protocol.js` 的 `linkStuck`），连续 5 次不成就停在“连接中断”和“重新连接”按钮，不再等 socket 关闭，也不会每 10 秒无限重连。
  - 采集失败时（锁屏、UAC、桌面切换）`_grab` 在 `_recapture` 里每 0.5 秒重开一次采集，这期间以前什么都不发——查看端会把锁屏当成卡死、每 10 秒重连一次。现在 `_recapture` 在等待前后都发心跳（`_heartbeat`，只对提供 `ANX_KEEPALIVE` 的查看端），查看端显示“静止”，会话不断。
- **已排除（Linux 回环）**：10 分钟连续拖动（36000 帧）没有变慢、没有长卡顿（p95 18.8 ms，最长 58 ms，没有 > 100 ms 的间隔），进程内存 99 → 101 MB；查看端 noVNC 画完每个 `VideoFrame` 都 `close()`，解码器丢的、失败的图都会落定（`desktop-h264.js`），没有找到会无限增长的东西。
- **怀疑、还没有数据**（下次反馈时看新的统计行）：GDI 截屏偶尔 50-110 ms 的尖峰（统计里的 capture max）；硬件编码器个别帧特别慢（encode max）；经中转（日志里 `(end-to-end, relayed)`）的链路抖动（fence RTT recent 比 min 高很多、window full 秒数）；核心进程里别的工作或 GC 让事件循环停顿（loop lag max）；SendInput 本身慢（input p95 / max，merged）。
- **每个会话的统计**（`SessionStats`）：有帧的每 `STATS_INTERVAL` = 60 秒一行 `remote desktop stats: …`，会话结束时一行 `remote desktop session ended (<原因>): <时长>, <帧数>, <MB>, <卡顿次数>, longest gap while moving …; last …`。内容：帧数和动的时候的帧率；帧间隔 p50 / p95 / max（超过 `MOTION_GAP` = 1 秒的间隔算静止，不算）和卡顿次数（动的时候超过 max(`HITCH` = 100 ms, 3 个帧间隔)）；采集、编码耗时 p95 / max；Fence 往返 min / recent；在途的更新数和字节最大值、字节窗口满的秒数；发出的码率和编码器码率；输入事件数、注入耗时 p95 / max、队列最长、合并、丢弃；事件循环最长迟到（每 0.1 秒量一次）。结束原因：`the viewer left`、`the viewer stopped answering`、`the link took nothing for 20 s`、`the screen capture is stuck` 等。
- 测试：`tests/test_desktop_stall.py`——每次注入 30 ms、或第一次注入卡 2 秒，拖动时画面仍约 30 fps、最长间隔 < 300 ms，卡住时的移动被合并；队列合并规则（按下的位置不被后面的移动改掉、不跨按键、满了丢移动并计数、松开挤掉最旧的移动）；队列满了也不丢松开（按住的键自动重复填满队列，松开仍进队列；注入卡 1 秒期间按住 100 次自动重复，恢复后最后注入的是松开）；会话结束时还按着的键和按钮被松开；采集一直失败时查看端照样收到心跳 Fence；采集线程卡住时会话在 `WORK_TIMEOUT` 后结束，不等采集回来；链路不收数据时 `_send` 在 `STALL_TIMEOUT` 后报错；统计行的数字和窗口重置；会话定时和结束时写统计。`tests/test_desktop_viewer.cjs`——解码队列、动的时候最长间隔、丢帧；`linkStuck` 只对有心跳的主机、页面可见时、10 秒后为真；desktop.js 静默时走 `dropStuck` → `scheduleRetry`（源码检查，不是立刻 `connect()`），`_recapture` 里有心跳。
- 尚未做：在两台 Windows 主机上看新的统计行（这次它们都离线）；如果 capture max 证实 GDI 尖峰，考虑把 DXGI 设为默认（§22.3）；核心进程的停顿已经证实（插件目录每 30 秒刷新一次，停 0.05–0.22 秒），远程桌面因此有了自己的进程（§4.6）。

### 22.6 扩展通道：多屏幕与剪贴板（文本、图片、文件）

主人要求：远控支持多屏幕（一个屏幕一个标签页），各端之间能复制粘贴文本、图片和文件（比如本机复制一张图，粘贴到远控里的聊天框）。主机一侧在 `vnc.py`（协商、帧、切换屏幕）和新模块 `agent_nexus/desktop_clipboard.py`（各系统的剪贴板、粘贴文件夹），查看端在 `static/local/desktop*.js`。

- **协商**：查看端在 SetEncodings 里带伪编码 `vnc.ANX_EXT` = -1095976960，主机才会发扩展消息；`ANX_EXT_ALT`（0xBEAD0000 的有符号值 -1095958528）同样认。旧主机只做成员判断，收到也无害；旧查看端不带它，主机就一条扩展消息都不发。
- **帧**（两个方向一样）：RFB 消息类型 `EXT_TYPE` = 251：1 字节类型、3 字节填充、4 字节大端长度，后面是这么多字节的 UTF-8 JSON。长度上限 `EXT_MAX` = 24 MiB，超过算协议错误（会话结束）；查看端没带 `ANX_EXT` 就发 251 也是协议错误。每条消息一次 `write`，不会夹在帧更新中间。不是 JSON 的扩展消息、不认识的 `t` 都忽略。
- **hello**：看到 `ANX_EXT` 后马上发 `{"t":"hello","v":1,"features":[...],"clip_dir":"...","host_os":"windows|darwin|linux"}`。`features` 总有 `screens`，有剪贴板时加 `clip-text`、`clip-image`、`clip-files`（Linux 既连不上 X11 / XWayland 又没有 wl-copy、wl-paste 时都不带）；`clip-files` 只在粘贴文件夹建好时带，`clip_dir` 也只在那时有。
- **屏幕**：hello 之后发 `{"t":"screens","screens":[{"index","name":"显示器 N","width","height","left","top","primary","scale"}],"current":n}`，之后每 `SCREENS_POLL` = 2 秒看一次显示器布局，变了（插拔、重新排列、当前屏幕变了）就再发一次；正在采集的屏幕按原点（`left`/`top`）认，不按序号：原点上没有屏幕了（拔掉了）就切回主屏幕；还在、只是序号变了（前面的屏幕拔掉了）就把会话记的序号改成新的，之后按序号重开采集仍是同一块。`vnc.list_screens()`：macOS 是 `CGGetActiveDisplayList` 的顺序（`vnc_mac.list_displays`；`left`/`top` 是点，也就是输入用的全局坐标，`width`/`height` 是像素，`scale` = 像素/点），其余是 mss 的 `monitors[1:]`（Windows EnumDisplayMonitors、X11 XRandR；`primary` 是在 0,0 的那块，Windows 的 `scale` 来自 `GetDpiForMonitor`，函数原型只设一次，句柄按指针宽度传）。序号在三个采集后端里指同一块屏幕：mss 用 `monitors[index+1]`，DXGI 选矩形和它一样的输出（`vnc_dxgi.pick_output(outputs, rect)`；那块屏幕不能复制就用 GDI 采它，`DxgiScreen(rect=...)` 的 `output_rect` 一开始就是它），macOS 采那块显示器（`MacScreen(index=...)`，它的 mss 替补也对准那块；`MacInput` 在采集重开后找同一块显示器的 `MacScreen`）。
- **选屏幕**：控制台的 WebSocket `/api/remote/devices/{id}/desktop/ws?screen=<n>` 把 `screen` 放进到主机的流的 hello（`remote.p2p_desktop` → `HubPath.open("desktop", ticket, screen=n)`；直连、中继都带，经中继时在端到端加密的 hello2 里；服务模式下会话助手原样转交），`DesktopService.serve` 用 `vnc.screen_index()` 取出（只认 ASCII 数字 0..63，否则当没给；控制台的路由同样检查，上标数字之类不会让连接出错）。会话开始就采那块；没给就和以前一样采主屏幕（后端照旧无参构造）。查看端任何时候都可以发 `{"t":"screen","index":n}`：会话在下一次采集前（`_pace`）换采集——先在采集线程上打开新屏幕，开成了才关旧的（开不了就留在原屏幕，照样回一条 screens），输入后端改用新屏幕（左/上为负、DPI、Retina 都按新屏幕的原点和 `point_scale` 映射），尺寸不同就先发 DesktopSize，再发 `current=n` 的 screens，然后是新屏幕的关键帧。
- **剪贴板，查看端 → 主机**：`{"t":"clip","id":n,"kind":"text","text":...}`、`{"t":"clip","id":n,"kind":"image","mime":"image/png|image/jpeg","data":"<base64>"}`（解码后最多 16 MiB，JPEG 转成 PNG 再放）、`{"t":"clip","id":n,"kind":"files","paths":[...]}`（只在走不了下面“文件”那条路时用：查看端先把文件上传进 `clip_dir`）。主机回 `{"t":"clip-ok","id":n}` 或 `{"t":"clip-error","id":n,"error":"<简短中文原因>"}`；几条一起发时按 `id` 对应，不保证顺序。文件路径必须在这次会话的 `clip_dir` 里面、已经存在、路上没有符号链接或联接点，否则拒绝。之后由查看端发粘贴快捷键（macOS 主机 Cmd+V，其余 Ctrl+V）。
- **剪贴板，主机 → 查看端**：主机上复制了东西（而且不是这次会话自己刚放的）就发 `{"t":"clip","kind":"text","text":...}`、`{"t":"clip","kind":"image","mime":"image/png","data":...}`（超过 16 MiB 发 `{"kind":"image","omitted":true,"bytes":N}`；文本超过 8 MiB 同样发 `{"kind":"text","omitted":true,"bytes":N}`）或 `{"t":"clip","kind":"files","files":[{"path","name","size","dir"}]}`（查看端怎么取见“文件”）。同时有多种格式时：文件列表优先，其次文本，最后图片（Office 复制文字时也带图片格式）。
- **防回声**：剪贴板线程写完后立刻记下变化计数（Windows `GetClipboardSequenceNumber`、macOS `changeCount`、X11 的 XFixes 通知；wl-paste 没有计数，用剪贴板类型和内容的指纹），轮询看到的就是这个计数就跳过；还记着写进去的内容的指纹，读到一样的也跳过（wl-copy 在后台接管选区，会晚一拍出现）。会话开始时已有的剪贴板内容不发。
- **线程**：剪贴板的一切（打开后端、读写、每 `POLL_S` = 0.5 秒看一次计数；没有计数的 wl-paste 每秒一次）都在会话自己的剪贴板线程（`anx-vnc-clip`）上，读 RFB 消息的循环只把消息交给任务，慢的剪贴板 API 不会挡画面和 Fence 回应。
- **各系统**：Windows 用 ctypes：`CF_UNICODETEXT`（`\n` 换成 `\r\n`），图片放注册格式 `PNG` 加 `CF_DIB`（读时 `PNG` 优先，截掉 `IEND` 之后的填充；否则 `CF_DIB` 优先于 `CF_DIBV5` 转 PNG，32 位位图的 alpha 全是 0 时当不透明），文件放 `CF_HDROP`（`DROPFILES`：20 字节头、`fWide`=1、UTF-16 路径各以 NUL 结尾、最后再一个 NUL）加 `Preferred DropEffect` = 复制；写剪贴板时临时建一个 message-only 窗口当所有者，`CloseClipboard` 后马上销毁（剪贴板线程不处理消息，留着它会让之后清空剪贴板的程序等 `WM_DESTROYCLIPBOARD`）；读用不带窗口的 `OpenClipboard`。`OpenClipboard` 被别的程序占着时重试 20 次、每次 25 ms；读失败（复制的程序还占着）时这次变化不算看过，下次轮询再读，最多 5 次。服务模式下桌面会话在会话助手进程里（用户的桌面会话），剪贴板 API 可用。macOS 用 pyobjc 的 `NSPasteboard`（PNG 加 TIFF、文件写 `NSURL`）；没有 pyobjc 时 pbcopy/pbpaste 和 osascript（«class PNGf»、POSIX file），只能读回文本。Linux：有 `DISPLAY` 时直接说 X11 协议（`clip_x11.py`，python-xlib，不需要 xclip；Wayland 下经 XWayland：GNOME 这类没有 data-control 协议的合成器上 wl-paste 每次都要焦点，轮询会让主机上的窗口闪），一次提供所有格式（文件同时有 `x-special/gnome-copied-files`、`text/uri-list` 和文字），超过 200 KB 分段传（INCR）。X11 上是复制的那个程序来应答粘贴，所以整个进程共用一个连接，会话结束后还能粘贴；连接被 X 服务器断开后，下次用到时重连。没有 X11 才用 wl-copy / wl-paste。
- **文件：复制时只记下是哪些，粘贴时才传**（`clip_share.py`，特性 `clip/1`）。规则是几台电脑共用一个剪贴板，由正在看的那个远程窗口搬：
  - 别的电脑复制的文件在这台电脑上是**真实路径**：核心提供一个只读的文件夹 `<数据目录>/clip/<编号>/…`（`clip_shelf.py`），系统剪贴板里放的就是普通的文件列表，资源管理器、访达、聊天软件怎么粘贴本地文件，就怎么粘贴它们。内容在被读到时才从那台电脑取；一个文件里提前取后面的 1 MB 块，一个文件夹里提前取后面的小文件。文件和文件夹都不限大小。
  - 三种提供办法，都只用系统自带的东西：Windows 是 Cloud Files 占位文件（`clip_cloud.py`，Windows 10 1709 起），Linux 是自己的 FUSE（`clip_fuse.py`，经 `fusermount3`，root 服务直接 `mount`），macOS 是只听本机回环的 NFSv3 服务加 `mount_nfs`（`clip_nfs.py`，不要管理员）。系统服务里只有登录这台电脑屏幕的人能读。
  - 接口 `POST /api/remote/clipboard`，`{"do","device",…}`：`take`（`device` 上复制了 `paths` → 放到本机剪贴板）、`give`（本机剪贴板的文件 → 放到 `device` 的剪贴板，`again`：那边后来又复制过别的）、`now`（本机剪贴板里是什么、是哪台设备的、第几次复制）。
  - 流：远控入口 `files` 服务的两个 op，读的一方是谁都用同一套块协议（`clip_source.py`）。`clip-read`：查看的电脑读对方的文件；`clip-lend`：查看的电脑打开流，让对方经这条流读自己的文件（对方不用能连回来）。流断了会重连，正在粘贴的接着读。没有直连也没有中转设备、或对方是旧版本时，取文件经网关；给文件则退回旧办法（页面上传进 `clip_dir`）。
  - 从第三台电脑复制来的可以再给下一台，读的时候经过这台电脑。把对方自己的文件给回去时只告诉它原来的路径，不传。
  - 又复制了别的以后，前一次的文件还能读，直到 60 秒没人读；当前的 30 分钟没人读就断开。
  - 会话助手（系统服务）：核心用 `clip` 消息问登录用户的剪贴板，只有 `login`、`look`（类型、第几次、文件路径，**不带文字和图片的内容**）、`files` 三件事（`desktop_clipboard.LoginClipboard`）。
  - 实测（来源每次应答延迟 30 毫秒，300 MB / 400 个小文件）：macOS 1.1 秒 / 0.8 秒，Linux 1.2 秒 / 0.6 秒，Windows 1.3 秒 / 1.9 秒；Windows 11 资源管理器真实粘贴 125 项共 150 MB 用了 4.8 秒（含开窗口），GNOME 的“文件”粘贴 40 MB 用了 0.2 秒。远控有画面时文件限速 2 MB/s（`bulk_pacer`），这条同样适用。
- **不做的**：嵌套的远程之间不接力剪贴板，由 §22.11 让发起的人直接打开里面那台；也不为别的远程软件做兼容。
- **粘贴文件夹** `ClipDir`：`<系统临时目录>/agent-nexus-clip[-<uid>]/<pid>-<随机>`（Windows 是 `%LOCALAPPDATA%\Temp\agent-nexus-clip`；落在所有用户都能建文件夹的 `<Windows 目录>\Temp`（以 LocalSystem 运行、没有用户配置）时不建，不提供 `clip-files`），每个会话一个，会话结束删掉；新会话建自己的之前先删掉旧会话留下的（进程已经不在了，或者是本进程已经不用的；判断和删除都在锁里，本进程别的会话的文件夹建之前就登记，不会被当成旧的删掉）。基础目录是符号链接、或者属于别的用户就不建（这时不提供 `clip-files`）。删除时链接只删链接本身，不跟随。Linux 服务模式下核心（root）上传的文件夹里可能有删不掉的子目录，下次再清。
  会话助手以 LocalSystem 运行时建的文件夹默认只有系统和管理员能读，资源管理器就粘贴不出来，所以再给登录用户加上读权限（`_let_login_read`）。
- **旧查看端**：没带 `ANX_EXT` 的查看端发的 ClientCutText（RFB 规定 Latin-1）照样放进主机剪贴板（以前读了就丢）；带了 `ANX_EXT` 的查看端的 ClientCutText 忽略，剪贴板走 clip 消息。
- 测试：文件共享 `tests/test_clip_share.py`（几台进程内的电脑来回、第三台、断线续读、旧的还能读、真实挂载的文件夹由另一个程序读）、`tests/test_clip_x11.py`；其余 `tests/test_desktop_ext.py`——端到端会话（hello、screens、粘贴后回 clip-ok 且不回声、clip_dir 外的路径被拒、主机复制送到查看端、切到左上为负的第二块屏幕：DesktopSize、`current=1`、输入落在那块屏幕上、会话结束删掉 clip_dir）；没带 `ANX_EXT` 发 251、超过上限都是协议错误；`ANX_EXT_ALT`；旧 ClientCutText；`DROPFILES`、DIB 的构造和解析；路径检查（`..`、链接、别的会话的文件夹）；有计数和只有指纹两种后端的防回声；读失败的复制下次再读；alpha 全 0 的 DIB 当不透明、PNG 截掉填充；太长的文字 `omitted`；屏幕监视按原点认采集的屏幕；`screen_index`、hello 带 `screen`；`pick_output` 按矩形选；`open_screen` 把屏幕交给每个后端；`MacScreen(index=...)` 与 `list_displays`。

### 22.7 查看端：控制中心、屏幕标签页与剪贴板

主人要求：原来一整排控件单独做成“控制中心”，点开再操作；连接状态不要那么长，几个字就够；一个屏幕一个标签页；本机复制的文本、图片、文件能粘贴到远程（`static/local/desktop.js`，纯函数在 `desktop-ext.js`，noVNC 子类在 `desktop-rfb.js`）。

- **栏**是远程窗口的标签栏（§22.10）：右边是 Mac 缺权限的标签、状态、控制中心按钮。状态是一个圆点加几个字（`shortStatus`）：“连接中…”“重连中…”“直连 · 60fps · 32ms”“中转 · 静止 · 80ms”“连接中断”“需要授权”等，没有悬停说明。显示哪几项在控制中心的“显示”里选（默认线路、帧率、延迟）。延迟是到主机的往返：hello 的 `video` 有 `ping` 的主机，查看端每 2 秒发一次 `{"t":"ping","id"}`，主机回 `{"t":"pong","id"}`；走的是会话自己的那条流，所以中转时也是全程的延迟。旧主机没有这一项。状态不是 live region（帧率每秒都变）：连接状态变了才由一个只给读屏的节点念一次。
- **控制中心**（滑块图标，`role="dialog"`）：画面（画质、帧率、编码、视图：适应窗口 / 原始大小、全屏、文字锐利）、外设、显示、连接（各项数据；“重新连接”“断开”固定在面板底部）。连接的数据排成两列，只有名称和值，不加说明（`connectionFacts`）：状态、线路、`隧道 <本机 ip:端口> → <对方 ip:端口>`、延迟、屏幕、`编码 AV1`（或 HEVC、H.264、JPEG）、帧率、码率、`解码方式 硬件解码`、视频通道、解码延迟（送解到出帧的 P95）、解码队列、最长间隔、丢帧，后五项每秒取一次（`takeWindow`），还没有值时是“—”；没连上时只有状态。每秒只改变了的值，选中的地址不会丢。隧道的两端由 muxi-p2p 的 `ready` 事件给出（`local`、`peer`），中转时是到中转的那条。剪贴板同步一直开着，没有开关，也没有“发送按键”。打开时焦点进面板，Esc 或点面板外关闭，Esc 关闭后焦点回到按钮。
  - **外设**（`desktop-input.js`、`desktop-controls.js`；除了仅观看都按设备记住）：按键“原样 / Ctrl 与 ⌘、Win 互换”；滚轮的速度（慢、标准、快、很快）和方向；音量（对方的声音在这里多响）、外放（对方电脑自己的音量）和手柄，见 §22.13；仅观看（不发键鼠和手柄，关掉页面就恢复）。noVNC 在 Mac 上把 ⌘ 当 Alt、⌥ 当 AltGr 发，`HostKeys` 改回来，所以 Mac 控制 Mac 时 ⌘C 就是 ⌘C。互换时松开的键和按下时发出去的一样。
  - **外放**（`volume.py`）：hello 的 `features` 有 `volume` 的主机，查看端发 `{"t":"volume"[,"level":0–100][,"muted"]}`，主机回 `{"t":"volume","level","muted"}`，没有能调的输出设备时 `level` 是 null，页面不显示这一行。macOS 用 osascript，Windows 用 IAudioEndpointVolume，Linux 用 wpctl 或 pactl。调的是对方电脑自己的音量，和传过来的声音（§22.13）无关：Windows 上对方静音了这边照样听得到。
  - **显示**：状态里显示哪几项（线路、帧率、延迟、码率、丢帧、解码），以及要不要在画面右上角也显示一份，全屏时也看得到。
- **屏幕标签页**：hello 的 `features` 有 `screens` 且 `screens` 消息里多于一块时，每块一个标签页“设备名 屏幕 N”（按系统顺序）。一个窗口里同一台设备只有一条连接：点标签页在同一条连接上发 `{"t":"screen","index":n}`（不再打一次洞，比每个标签页一条连接省得多），标签页先高亮，主机的 `screens` 到了以它为准（8 秒没到就恢复）。选的屏幕按设备存在 `screen`，重连时用 `?screen=n` 直接打开那块；主机从别的屏幕开始（转发不了查询参数的旧核心）时查看端补发一次 `screen` 消息。拖出去的屏幕在新窗口里有自己的一条连接，拖回来就并回原来那条。
- **拖出、合并、新窗口**：见 §22.10。
- **粘贴（本机 → 远程）**：对方支持时，远程画面上的 Ctrl/Cmd+V（`isPasteKey`）在捕获阶段被拦下（不给 noVNC，也不阻止默认动作），等浏览器的 `paste` 事件读 `clipboardData`（`classifyPaste`）：本机剪贴板里是文件时先由核心放到对方剪贴板（按下 Ctrl/Cmd+V 就开始，窗口得到焦点时也会提前做一次，方便在远程里用鼠标粘贴），好了就按键；走不了这条路才上传：有非图片文件或多个文件 → 逐个 `POST /api/remote/devices/{id}/files/upload?dir=<clip_dir>&name=<名字>&size=<字节>`（请求头 `X-ANX: 1`、`Content-Type: application/octet-stream`，回答里的 `path` 就是主机上的路径，否则 `clip_dir` + 名字）后发 `{"t":"clip","kind":"files","paths":[...]}`；有文本 → `kind:"text"`（从文档复制时文本优先）；只有一张 PNG/JPEG 且不超过 16 MiB → `kind:"image"`（base64），超过就当文件。等 `clip-ok`（20 秒，`PendingClips`）后再按主机发粘贴键：Mac 主机 Cmd+V，其他 Ctrl+V。`clip-error` 或超时提示“粘贴失败：…”，不按键；连接断了等待中的粘贴都算失败。300 ms 内没有 `paste` 事件（Safari 之类）就只发按键。刚从主机同步来的文本再粘贴回去不发 clip，只按键；本窗口往主机粘贴过之后（文字、图片、文件）这个记录换成刚粘贴成功的文字或清空，不会拿旧文字少发一次 clip。
- **复制（远程 → 本机）**：主机的 `clip` 到了：文本 `navigator.clipboard.writeText`，图片 `navigator.clipboard.write(ClipboardItem)`；页面没有焦点时等下一次获得焦点再写；浏览器拒绝时画面右上角出现“远程复制了文字/图片 · 复制到本机”（点一下是用户手势，剪贴板就肯了）。文件由核心放到本机剪贴板（`take`），不提示；窗口刚失去焦点 3 秒内到的也放。窗口在后面时远程复制的，等回到窗口再放，而且本机剪贴板在这期间没变过才放。核心放不了（独立设备、没有剪贴板）时才显示“远程复制了 N 个文件 · 下载”，走 `GET /api/remote/devices/{id}/files/download?path=<路径>`，文件夹提示去“文件”里下载。文字或图片太大（`omitted`）提示“远程复制的文字/图片太大（N MB），没有同步”。
- **协议这一侧**：`desktop-rfb.js` 在 SetEncodings 末尾加 `ANX_EXT`（`anxExt = false` 不加），覆盖 `_normalMsg`：不在帧更新中间、第一个字节是 251 时由 `readExt` 读整条（不完整就等，一个字节都不取；超过 24 MiB 是协议错误），交给 `anxEvents.ext`；`anxSendExt` 用 `encodeExt` 写进 noVNC 的发送队列，只在已连接且带了 `ANX_EXT` 时发。`ExtState.receive` 把 hello、screens、clip-ok / clip-error、clip 变成页面的动作。
- 测试：`tests/test_desktop_ext.cjs`（用 noVNC 自己的 Websock 做帧的往返、半条消息、超长；子类取走 251 而把别的留给 noVNC、帧更新中间的 251 是画面数据；`ExtState`、状态长度、粘贴分类与路径、按键、`PendingClips` 超时；常量与 `vnc.py` 一致）；`tests/test_desktop_viewer.cjs`（SetEncodings 带 `ANX_EXT`）。
- **没在真机上试过**：WKWebView / Safari 对不可编辑元素上的 `paste` 事件、WebView2 的 `navigator.clipboard.write` 图片需要实测。

### 22.8 画质与码率控制：DXGI 默认、自动原生分辨率、查看端反馈、4:4:4（快速改进）

传输和中转（UDP、云中转复用、直连升级）是另一项工作，这里不动；这一节只动采集、编码、码率控制和查看端。

- **DXGI 默认开**（`vnc_dxgi.DEFAULT = True`，`ANX_DESKTOP_CAPTURE=gdi|dxgi` 照旧覆盖）。退路都在 `DxgiScreen` 里：远程桌面会话（`GetSystemMetrics(SM_REMOTESESSION)`，`remote_session()`）不尝试复制，直接整个会话 GDI；打不开 / 不支持 / 旋转 / 没有第一帧（重试两次）→ GDI；安全桌面（UAC、锁屏，`E_ACCESSDENIED`）、ACCESS_LOST（改分辨率、全屏程序）→ 临时 GDI 或立即重新复制（§22.3）。选屏：按矩形找输出，找不到再按左上角（另一个 DPI 感知下列出的同一块屏幕尺寸不同），都没有就用 GDI 采那块。
- **脏矩形**：每次 acquire 到出了新画面的帧，若 `TotalMetadataBufferSize > 0`，读 `GetFrameMoveRects`（取目标矩形）和 `GetFrameDirtyRects`（虚表 10、9），`merge_rects` 裁剪、去掉空的和被包含的；超过 `MAX_REGIONS`（32）个或面积超过 `MERGE_AREA`（60%）就当整张。全部为空 → 这一帧算“没变”（像只动了指针的帧一样立即归还，H.264 不编、JPEG 不比较）。读帧时，有保留的上一张画面且尺寸相同，就只把这些区域 `CopySubresourceRegion`（上下文虚表 46）到暂存纹理，`Map` 后只拷这些行段到保留的画面（`copy_regions`），再交出一份拷贝（编码线程拿着它时下一帧可能已经在读）；没有元数据、第一帧、新的暂存纹理、重新复制之后都是整张 `CopyResource`。`DxgiScreen.dirty_box`（每次 `grab_raw` 后）是这些区域的外框：`()` 没变、None 未知；JPEG 路径（`Session._grab`）把它缩放到帧缓冲坐标，只在这块里做 `ImageChops.difference`（`_changed_box`）。元数据为 0 的“出了画面”的帧按未知处理（保守：整张），不当成没变。
- **自动画质 = 原生分辨率**：`encoded_size(w, h, 8)` 在 `MAX_AUTO_PIXELS`（2560x1600）以内不缩放，更大（4K、5K）才按像素数缩到约这么多；原画（9）一律原尺寸；均衡及以下照旧约 1920x1200。缩放（swscale）用 `SCALE_FILTER = "AREA"`（面积平均，细字不再被双线性的 4 个采样点打散）；JPEG 路径的缩放改为 Lanczos。握手时预热的编码器按自动（`WARM_QUALITY = 8`）的尺寸和起始码率打开，本版查看端的默认画质不再丢掉它。
- **起始码率与上限**：自动 / 原画从 `AUTO_START_BITRATE`（6 Mbps，1920x1080）起步，按像素数缩放（0.5-2 倍；1440p 约 10.7 Mbps），其他画质 3 Mbps（`start_bitrate()`）。上限 `H264_BITRATE[8]` 30 Mbps、`[9]` 50 Mbps（以前 14 / 20）。
- **码率控制（`Session._control`，每帧调用）**：
  - 每 `CONTROL_PERIOD`（0.5 秒，以前 1 秒）一步：拥塞（字节窗口满、往返变长）→ 降到实际送达的 85%（送达速率优先用查看端报告的 `rx`，否则用 Fence 回答算的）；畅通且查看端跟得上 → 乘性增加 `RAMP_PER_SECOND`（1.5）的“按时间开方”（每 0.5 秒约 ×1.22，以前每 2 秒 ×1.5），6 → 30 Mbps 约 4 秒。
  - 两步之间（每帧）：查看端的报告说跟不上（`Feedback.behind`：解码队列或渲染队列 ≥ `BACKLOG_FRAMES`（3），或平均解码时间超过两个帧间隔且 > 50 ms），或刚测到的往返比最小值高出 `QUEUE_DELAY`（0.15 秒）且两倍以上 → 立即降到送达速率的 85%（不知道时 ×0.7），最多每 `FAST_LOWER_GAP`（0.25 秒）一次（往返引起的每 0.5 秒一次：排队要几个往返才排空）；降完这一步不升。
  - 编码器跟随（`_retune`）：x264 原地、每步都跟；NVENC 原地但 FFmpeg 每次改都强制一张 IDR（`H264Encoder.RECONFIG_IDR`），所以升最多每 `IDR_RAISE_GAP`（2 秒）、降最多每 `IDR_LOWER_GAP`（0.5 秒）一次；要重开的编码器（MF、QSV、AMF、VAAPI、VideoToolbox）降最多每 `REOPEN_LOWER_GAP`（5 秒）且变化 ≥ 1.5 倍，升最多每 `REOPEN_RAISE_GAP`（15 秒），不会连续出关键帧。15% 迟滞照旧。QSV 的 FFmpeg 也许支持运行时改码率（`MFXVideoENCODE_Reset`），没有设备验证，仍按重开处理。
- **查看端反馈**（扩展通道，`{"t":"fb","rx","q","rq","dec","drop","skip","fps"}`，每 `FEEDBACK_MS` = 250 毫秒）：`rx` 是这 250 毫秒收到的字节/秒（socket 计数），`q` 解码器里还没出来的画面，`rq` noVNC 渲染队列长度，`dec` 平均解码耗时（送入到输出，毫秒），`drop` / `skip` 这段时间丢掉 / 没画的画面，`fps` 解码帧率。主机 `Feedback.update` 只收非负数（布尔、字符串、缺字段以外的坏值整条丢掉），报告 `FEEDBACK_FRESH`（1 秒）内有效。
- **只画最新的画面**：`desktop-rfb.js` 给 noVNC 的 `Display._scanRenderQ` 套一层（实例属性遮住原型方法，队列自己的调用都经 `this.`），每次扫描前 `pruneRenderQueue`：队首一串已解码好的 `frame`（中间没有别的绘制操作）里，同一矩形只留最后一张，其余关闭（VideoFrame 占解码器内存），计入 `skipped`。还在解码的那张挡住后面的，和以前一样等它。解码本身不跳（H.264 要参考帧）。
- **4:4:4（可选，默认 4:2:0）**：控制中心“画面”里的开关“文字锐利（4:4:4）”（按设备记在 `prefs.yuv444`）。打开且浏览器 `VideoDecoder.isConfigSupported({codec: "avc1.f40033"})`（High 4:4:4 Predictive，level 5.1，2560x1600）且主机 hello 的 `video` 有 `yuv444` 时发 `{"t":"chroma","mode":"444"}`；主机在下一帧前换编码器（`chroma_reopen` → `_apply_rate`；预热的 4:2:0 编码器不用），`H264Encoder(..., chroma="444")` 对 `CHROMA444` 里的编码器（libx264 `profile=high444`，NVENC `profile=high444p`）先试 `yuv444p`，打不开记进失败格式、退回 4:2:0；其他编码器（QSV、AMF、MF、VAAPI、VideoToolbox）一律 4:2:0。不记成 `working` 的变体，下一个 4:2:0 会话照旧。主机回 `{"t":"chroma","mode":实际}`，开关下的说明显示结果。关掉时发 `mode: "420"`。
- **协商与兼容**：hello 新增 `video: ["feedback", "yuv444"]`，`features` 列表不变（老查看端只看它）；查看端只认 `video` 里的这两个（`VIDEO_FEATURES`），老主机没有 `video` → 不发 `fb`、不发 `chroma`。老查看端不发这两种消息，主机照旧按 Fence 控制；老主机收到未知的 `t` 本来就忽略。
- **WebSocket 不压缩**：本地控制台的 uvicorn 配置（`cli.server_config`）设 `ws_per_message_deflate=False`。浏览器默认请求 permessage-deflate、uvicorn 默认同意：桌面 socket 上的 H.264 / JPEG 压不小，只是两端多花 CPU、多拷一遍，每条消息还要等压缩完。终端、聊天的小文本走回环 / 局域网，影响可以忽略。
- 测试：`tests/test_desktop_quality.py`（尺寸与起始码率、上限；`Feedback` 的校验和 `behind`；每 0.5 秒复利增长到上限；查看端积压时两步之间立即降、限频、追上后再升；往返变长立即降；NVENC 的原地改码率按间隔、x264 每步都跟；要重开的编码器在持续积压的 2 秒里只重开一次；真实 libx264 的 4:4:4（SPS 的 profile_idc 244）与 4:2:0、不支持的编码器留在 4:2:0；会话按要求的色度重开编码器并告诉查看端；JPEG 按脏矩形比较；真实 uvicorn + websockets 客户端握手不带 permessage-deflate）。`tests/test_desktop_dxgi.py` 新增：默认用 DXGI；远程桌面会话不复制直接 GDI；`remote_session`；`merge_rects` / `bounding_box` / `copy_regions`；脏矩形全空的帧算没变、`dirty_box`；假虚表上读移动 / 脏矩形、第二帧只 `CopySubresourceRegion` 那两块、保留画面只改那两块；`pick_output` 按左上角兜底。`tests/test_desktop_ext.py`：hello 的 `video`、`fb` 和 `chroma` 消息。`tests/test_desktop_feedback.cjs`：`pruneRenderQueue`、`withH264` 套住扫描并计数、解码器的反馈窗口、`feedbackMessage`、`video` 门控与 `chroma` 回答。
- **没在真机上验证**：这里是 Linux，DXGI 的脏矩形 / `CopySubresourceRegion` / RDP 检测只在假虚表上跑过；NVENC 的 4:4:4、浏览器对 High 4:4:4 的解码支持、反馈驱动的码率在真实链路上的表现都要在 Windows 主机和真浏览器上测。

### 22.9 远程桌面传输 v4：复用云中转、中转换直连、UDP 媒体通道、分步上线

§22.8 只动了采集和编码；这一节是传输层。目标三条：经中转时复用已有的常驻连接、打洞成功后会话从中转换到直连而浏览器不断线、画面在丢包的链路上不再整条卡住。协议细节写在 `docs/relay-mesh.md`（"云中转与家中转""可续接的会话""UDP 媒体通道""经云中转的 UDP 转发""上线步骤与指标"），这里是总览。

- **特性**（`features.py`，每一项都只在两端都宣告时才起作用，任意一端是旧版本时行为和以前完全一样）：

  | 特性 | 谁宣告 | 含义 |
  |---|---|---|
  | `relay-tier/1` | 网关 | 设备列表给每个中转标 `relay_tier`（cloud / home）；成员先常驻云中转 |
  | `resume/1` | 设备 | 直连的流也走端到端 hello；远程桌面会话可续接、可搬家，终端会话可续接（`resume.py`） |
  | `system/1` | 设备 | 服务器桌面：远控入口的 `system` 服务和反向 RPC `sys_call`（§4.8） |
  | `clip/1` | 设备 | `files` 服务的 `clip-read`、`clip-lend`：别的电脑复制的文件粘贴时才取（§22.6） |
  | `desktop/4` | 设备 | VNC 接受 `kf`、`stats` 和 `lane-*` 扩展消息 |
  | `lane/1` | 设备 | 核心运行 UDP 媒体通道（`remote.udp_lane` 为 lan / on / auto） |
  | `relay-udp/1` | 网关、设备 | 网关可在云中转的 UDP 转发器上分配；中转运行转发器并报 UDP 地址 |
  | `lane-metrics/1` | 网关 | `links_report` 收 `lanes` / `lane_totals`，回复里给 `lane_rollout.mode` |

- **复用云中转**（`relay_policy.relay_tier`、`mesh.py`）：公网地址算 NAT 类 0；被配置了中转（`mode=on`）、服务器形态或 NAT 类 0 的中转是云中转。成员的两条常驻隧道先给 RTT 最低的云中转，家中转只在云中转不足两个、或 RTT 不到保留的最差云中转一半时才进来。`relay_path` 本来就复用 `tunnel_port(relay)` 的常驻隧道，现在常驻的就是该走的那个；悬停"远程桌面"按钮（`remote_warm`）预取排第一的云中转的票据。排第一的是有常驻隧道的云中转时，可续接的桌面流只等直连 0.3 秒（`remote.fast_relay`）。
- **中转换直连**（`resume.py`、`remote.DesktopSession.migrate`）：会话字节走 `ResumableStream`（数据 / 确认 / 结束帧，最多 4 MiB 未确认的回放缓冲）。打洞成功时取一张**新**的一次性票据，在直连上发 `resume {tid, sid, rx, proof}`，`proof` 用旧会话的 c2t 密钥做 HMAC；主机验票据、sid、proof 后两边从对方的 rx 起重放、换传输。新传输的密钥来自新票据，nonce 不会重复。传输掉线时主机等 15 秒，观看端经直连或下一个中转重拨。
- **UDP 媒体通道**（`lane_wire.py` 纯包层、`lane_punch.py` 候选与检查、`lane.py` 端点 / 发送 / 接收 / 码率、`rfb_splice.py` 观看端核心的 RFB 拼接、`desktop_video.py` 浏览器的视频连接）：两个 Python 核心之间的自研 UDP，不引入 aiortc 等原生依赖，冻结包不变。信令走端到端 RFB 流里的 `lane-hello / lane-offer / lane-use / lane-close`（带 gen），X25519 + HKDF（salt = 票据摘要），ChaCha20-Poly1305 封包、1024 位重放窗口。候选：本机网卡、网关反射器看到的映射（不需要公共 STUN）、云中转的 UDP 转发器（优先级最低）。两台设备间已有 muxi-p2p 隧道时，画面和 QUIC 共用那一个洞、同一个滑动窗口纠错码和同一处限速（洞把"还能给视频多少"告诉通道），不另外打洞，也不因为慢在两条路之间切换；没有洞时通道自己打洞，丢包靠帧期限内的 NACK / RTX 和 FEC，码率按排队时延和超出平时的丢包调。错过期限丢到关键帧并发 PLI，解码慢时不升码率、降帧率。3 秒没有可用的候选对或 2 秒静默就回到 RFB 流（带关键帧），30 秒后再试。
- **经云中转的 UDP 转发**（`udp_relay.py`）：只在有公网 UDP 地址的云中转上运行。观看端核心经网关 `relay_udp_alloc`，网关按中转策略检查并把分配限定在两端已知的地址，再经中转**现有**的连接分配，不新建隧道。转发器只按 sid 转发、不解密，未认证的包不回。通道先走中转那对，直连那对一通就 `lane-use` 换过去（包序号连续），5 秒后停止 BIND。
- **分步上线与指标（`lane-metrics/1`，`lane_metrics.py`、`lane_rollout.py`）**：
  - 观看端核心给每个桌面会话一份 `SessionTelemetry`：通道状态、候选类型、往返、丢包；冻结次数和时长（通道里一帧错过期限、后面的差分帧丢到关键帧为一次；通道在承载画面时静默回退也算一次）；按来源（通道 / RFB 内嵌）统计的卡顿（忙碌的一秒后画面停 0.3–3 秒，两种来源同一规则，所以能比）；帧龄 p95（采集到上屏：核心按通道帧的 `cap_ts` 对齐主机时钟——10 秒窗口内最小时延加半个往返——再加浏览器视频连接回报的"收到到画出"，`{"t":"drawn","f":[[帧号, 毫秒], ...]}`）；回退原因计数。
  - 每 30 秒的 `links_report` 带上 `lanes`（每个主机一条，会话结束后保留 10 分钟）和 `lane_totals`（进程启动以来的累计和随机 `boot`）。只有网关宣告了 `lane-metrics/1` 且本机 `remote.udp_lane` 不是 off 时才发。网关清洗后把 `lanes` 放进拓扑（`device_admin topology` 的 `lanes`），把累计值的差（按 `boot` 判断重启）加进按天的桶，存在网关库里（保留 14 天，最多每分钟写一次）。
  - 阶段：网关设置 `lane_rollout`（`device_admin lane_rollout` 读、`set_lane_rollout` 改）有一个默认阶段 off / lan / on 和按设备的覆盖。`remote.udp_lane` 设为 `auto` 的设备跑网关在 `links_report` 回复里给的阶段（只回给宣告 `lane/1` 的设备；旧网关不给，就是 off）；设成 off / lan / on 的设备照旧用自己的。`auto` 且阶段为 off 时核心仍运行 RFB 拼接只做测量（不要通道、不给浏览器 `lane_ws`），得到 RFB 内嵌画面的基线。
  - 上线步骤：① 自己的设备设 `auto`，网关对测试设备覆盖为 `lan`；② `device_admin lane_rollout` 的结论为 `ready` 时改为 `on`：最近 7 天里至少 5 天用过通道、合计不少于 60 分钟，通道的卡顿率不高于 RFB 内嵌（内嵌不足 30 分钟时不高于每分钟 0.2 次），冻结不超过每分钟 0.1 次，每个通道会话的回退不超过 0.25 次；③ 指标继续成立后，把设备端 `remote.udp_lane` 的默认值从 off 改为 auto、网关默认阶段改为 on（desktop/4 的设备对）。结论只给建议，阶段由 owner 改。
  - 加固：某个主机的通道连续 3 个会话失败（一直没承载画面，或承载时静默回退）后，1 小时内对它不再要通道，会话直接走 RFB 内嵌，不再每次探测几秒、来回切换；有一次承载画面就清零（`LaneTelemetry.suppressed`）。网关上一切上报都限长、限数、限类型，坏字段丢掉。
- **安全边界**（文档不能说过头）：通道公钥只在端到端的流里传，中转既读不到也改不了。票据由网关签发，主动作恶的网关仍可替换端到端流里的公钥；"网关看不到画面"只对被动或日志泄露的网关成立。补上这一点需要设备密钥对 `lane-hello` / `lane-offer` 签名（可选的后续工作）。
- **冻结包**：新模块都在 `agent_nexus` 包里，`packaging/pyinstaller/anx.spec` 用 `collect_submodules("agent_nexus")` 全部收进去，没有手写列表要维护（`tests/test_freeze_manifest.py` 检查）。
- **测试**：`tests/test_relay_tier.py`、`tests/test_resume.py`、`tests/test_lane_wire.py`、`tests/test_lane_punch.py`、`tests/test_rate_controller.py`、`tests/test_lane.py`（模拟丢包 / 突发 / 乱序、真实回环 UDP 的回退与恢复、端到端、特性门控）、`tests/test_desktop_video.py` 与 `tests/desktop_video.test.cjs`、`tests/test_udp_relay.py`、`tests/test_lane_metrics.py`（接收端的冻结与丢包、卡顿规则、帧龄对齐与浏览器回报、拼接的画面计数、会话与累计、熔断、网关清洗与阶段、按 `boot` 累加不重复、7 天结论、`device_admin` 操作与锁定、真实回环通道上的会话指标、只测量不要通道）。
- **只能在真机和真实网络上验证**：手机热点到家里电脑的对称 NAT 经云中转起通道、之后换直连；60 fps 的局域网和锥形 NAT 通道；5 % 丢包下每分钟零冻结、p95 采集到上屏不差于干净链路上的内嵌；浏览器上报的帧龄与真实观感是否一致；上线第 ② 步的 7 天数据本身。

### 22.10 远程窗口：终端和远程桌面共用的标签页窗口

主人要求：标签页要像 Windows Terminal 或浏览器；远程终端也要自己画标题栏；拖出成新窗口和合并要可靠。

以前拖动的那一层画在网页里：网页画不出自己的窗口，也看不到别的窗口，所以拖出去时没有东西跟着指针，松手才 `window.open`，合并只能靠各窗口广播自己的位置来猜；终端的会话又跟着页面走，换窗口就断。现在每件事放在知道答案的那一层：

| 事情 | 归谁 | 代码 |
| --- | --- | --- |
| 栏里的标签页：点、排序、关、让位 | 页面 | `ui/tab-strip.js`，几何和命名是纯函数 `ui/tab-layout.js` |
| 离开栏以后：窗口跟指针、指针在谁的栏上、合并、关掉空窗口 | 桌面应用 | `desktop/src-tauri/src/tab_windows.rs` |
| 终端会话 | 本机核心 | `agent_nexus/term_sessions.py` |
| 一个窗口里有哪些标签页、菜单、快捷键、全屏 | 页面 | `ui/tab-window.js`；终端 `ui/terminal.js`、桌面 `local/desktop.js` 各是一“种”（kind） |

- **窗口是标签页的容器**：同一个栏里可以混放任何设备的终端和远程桌面。桌面应用里每个窗口（标签 `view-<n>`）打开的都是 `#/viewer?viewer=1`，标签页的内容（spec：种类、设备、网关、屏幕、会话）由桌面应用交给它；浏览器里直接打开 `#/terminal/<id>?viewer=1`、`#/desktop/<id>?viewer=1` 也是这个页面。从控制台再点一次已经开着的设备，会切到那个标签页而不是再开一个（`tab_key`，页面和 Rust 各一份，测试核对一致）。
- **拖动**：指针离开栏上下 16px、左右 24px（`TEAR_Y` / `TEAR_X`）时页面调一次 `tab_window("tear")`（窗口只有一个标签页时是 `lift`，直接拖整个窗口），以后的事页面不参与。Rust 每 7ms 读一次系统的指针和左键（`pointer`，Windows 是 `GetCursorPos` + `GetAsyncKeyState`，macOS 是 CoreGraphics），移动真正的窗口，让指针始终停在标签页上按下的那一点。指针到了另一个远程窗口的栏上（按窗口前后次序，被盖住的不算）：拖着的窗口藏起来，那边的页面收到 `over`，在栏里让出一个半透明的位置；离开就收回；松手发 `adopt`，等那边回报 `adopted` 才关掉原窗口，超时就把窗口还给用户，标签页不会丢。窗口创建要几百毫秒，所以有远程窗口开着时总备着一个隐藏的空窗口。
  - 事件用 `anx:tabs`（CustomEvent）推给页面。命令 `tab_window` 有自己的权限 `allow-tab-window`，运行时只授给 `view-*` 窗口里控制台的准确来源，参数里的 spec 逐项检查；主窗口调不到它，这些窗口也调不到 `window_shell`。
  - 藏窗口：macOS 不让窗口整个离开屏幕，用透明度 0；别的系统移到屏幕外。
  - 拖动中的窗口是由程序移动的，所以拖**标签页**时没有 Windows 的贴边分屏；拖栏上的空白处是系统拖动，贴边照常。
- **Ubuntu**（`packaging/ubuntu/remote_windows.py`，启动器自己的窗口，消息和页面与上面相同）：Wayland 既不告诉程序指针在哪，也不让程序摆放窗口，所以标签页交给系统的拖放（GTK 的 drag and drop）。松手前标签页留在原来的窗口里；到了另一个窗口的栏上，那边让出位置，松手就合并；放在别处成为新窗口（X11 上在松手的地方，Wayland 上由系统摆）。Wayland 不区分“放在别处”和按 Esc，两者都成为新窗口。
- **普通浏览器**没有这一层：标签页脱出后在页面里画虚线框，松手时用 `BroadcastChannel`（`anx.tab-windows`）问别的窗口谁的栏在这个位置，没有就 `window.open`（`tab-host.js` 的 `browserHost`）。
- **终端会话归核心**：`/api/remote/devices/{id}/terminal/ws` 的第一条消息是 `{"type":"session","id":…}`，接着是最近 2 MiB 输出的回放，再是 `{"type":"live"}`，之后和以前一样。另一个页面用 `?session=<id>` 接上同一个会话，原来的页面收到 `{"type":"moved"}` 和关闭码 4410。页面断开时会话立即结束，除非它先发过 `{"type":"hold"}`（正在换窗口），那样保留 30 秒；接不上的会话是 `{"type":"gone"}` 和 4411。到对方设备的那条连接不变，所以对方不需要更新。
- **远程桌面**：换窗口是重新连接（`?screen=n`）；应用里画面跟着标签页走，不会黑（§22.14），浏览器里连上之前显示拖出时的最后一帧。隐藏的桌面标签页 30 秒后断开，切回来再连。
- **一条中线**：栏高 40px，标签页文字、＋、状态、控制中心和窗口按钮的中心都在 20px。macOS 的红黄绿按钮由系统摆放：标题栏高度由窗口的工具栏样式决定，所以 `centre_lights` 给窗口装一个空的 `NSToolbar`（`UnifiedCompact`），系统的标题栏正好 40pt，按钮就居中，缩放和退出全屏后也一样；以前用固定坐标，窗口一缩放系统就把按钮放回 16pt。主窗口用同一段代码。
- **颜色**：栏和内容总是深色（`color-scheme: dark`），状态颜色（`--ok` 等）在 `.tabwin` 里固定为深色底用的那组，不随应用的浅色主题变。
- **全屏**：栏收起，指针碰到屏幕顶端时滑出来，Esc 退出。Windows 上无边框窗口的顶端盖着一条系统缩放区（Tauri 的 `undecorated_resizing`），会把指针截走，所以全屏期间窗口设为不可缩放（`free_top_edge`），退出时恢复。
- **快捷键**只在终端标签页里生效（远程桌面要把按键原样送过去）：Ctrl+Shift+T / W、Ctrl+Tab；macOS 上是 ⌘T / ⌘W / ⌘1–9。
- 测试：`tests/test_tab_window.cjs`（几何、命名、让位、两个浏览器窗口之间的合并）、`tests/test_term_sessions.py`、`tab_windows.rs` 的单元测试、`tests/test_tab_windows_native.py`（真实窗口：拖出后同一个会话、跟随、预览、合并、整窗合并、两块屏幕各成一窗再并回、中线对齐；需要 `ANX_NATIVE_VIEWER_FIXTURE`）。macOS 和 Windows 11 上都跑过；Windows 11 上另外用 `SendInput` 的真实鼠标试过排序、拖出、合并、全屏。Ubuntu 是 `tests/test_remote_windows_gtk.py`：在一个没有屏幕的 GNOME（`tests/gtk/desktop.sh`）里用它自己的指针拖，Wayland 和 X11 都跑。

### 22.11 远程里又开了远程：由发起的人直接打开

甲在看乙的桌面，乙又打开了丙的桌面：画面压缩两遍，键盘和剪贴板都要经过乙。甲、乙、丙在同一个网里时，甲本来就能直接连丙，所以不做嵌套的转发，而是问甲要不要直接打开（`nested.py`）。

- **谁知道**：乙的核心知道自己打开了哪些桌面（`DesktopProcess.viewings`，不算只看不控的预览）和服务器桌面（页面最近一分钟内还在问 `/system`）。名单变了就经远程桌面进程、系统服务时再经会话助手（消息 `nested`），送到正在看乙的每个会话，会话发扩展消息 `{"t":"nested","devices":[{"id","kind":"desktop"|"server"}]}`；新开始的会话在名单不空时马上收到。
- **甲的窗口**：画面上方出现“乙 正在远控 丙，要在这里直接打开吗？”，`直接打开` 或 `不用`。丙就是甲自己、或者不在甲的设备列表里时不问；同一次打开只问一遍，乙关掉丙时提示自己消失。
- **接过来以后**：甲打开丙的标签页，并发 `{"t":"nested-take","id"}`；乙的核心关掉自己那个窗口的连接，窗口显示“已在另一台电脑上直接打开”（拒绝码 `taken`），点重试可以再开。服务器桌面的页面没有持续的连接，留着不动。
- 旧版本不认识这条消息，什么都不发生。
- 测试：`tests/test_desktop_process.py`（名单、过期、接过去后关掉）、`tests/test_clip_share.py`（经会话助手）、`tests/test_desktop_ext.py`、`tests/test_desktop_ext.cjs`。

### 22.12 被控的电脑：提示、自己的键鼠优先、断开

- **提示**（`notice.py`，窗口在 `notice_mac.py`、`notice_win.py`、`notice_x11.py`）：有人在看或在控制时，主屏幕右下角有一个小提示“书房电脑 正在控制这台电脑 | 隐藏 | 断开”，6 秒后缩成“书房电脑 控制中”，鼠标移上去再展开；可以拖走。只看不控时写“正在查看”。`隐藏` 一直有效到又有别的设备进来，`断开` 结束所有人的会话。
  - 提示是单独的进程 `anx __notice`，由跑会话的进程（`anx __desktop`，系统服务时是会话助手）在第一个人进来时启动、最后一个人走后结束；平时不占内存，开着约 43 MB（macOS）。没有屏幕可显示时以退出码 3 结束，不再重试。`ANX_DESKTOP_NOTICE=0` 关掉它，这时也没有下面的礼让。
  - 它是普通的置顶窗口，对方的画面里也看得到。
- **自己的键鼠优先**（`controlled.py`）：坐在电脑前的人一动鼠标或按键，查看端的键鼠就不再生效，停手 1.5 秒后恢复。会话先松开已经按下的键和按钮，再发 `{"t":"yield","on":true|false}`，查看端显示“对方正在操作，稍等”；这段时间按下的鼠标键要先松开才重新算数。画面和剪贴板不受影响。
  - 怎么区分是谁动的：查看端的输入带记号——Windows 是 `dwExtraInfo`（`vnc.INJECTED`），macOS 是事件的来源进程，X11 是 XTEST 设备；插件 `device` 的桌面工具也带同样的记号。鼠标零星抖动不算。只看有没有动，不读是什么键。
  - Wayland 上提示经 XWayland 显示，只有鼠标经过 XWayland 的窗口时看得到动作，所以礼让不完整。
- **断开**：`RemoteHub.end(visit)`。桌面会话先发 `{"t":"ended"}`，查看端显示“对方结束了远程控制”，不自动重连，点“重新连接”才再连；终端收到错误帧“对方断开了这次连接”。旧版本的查看端不认识 `ended`，一秒后会自己重连。
  - 提示上的按钮，和「活跃连接」里每一行的“断开”（`POST /api/remote-sessions/{id}/end`）走的是同一条路：会话在本机就直接结束；在别的设备上由网关转给那台（`visit_end`）；终端由网关自己转发时在网关结束。服务器桌面的页面没有持续的连接，没有这个按钮。
  - 没连上网关时，本机的「活跃连接」照样列出正在控制本机的设备（`/api/active-exec-self` 的 `remote`），也能断开。
- 测试：`tests/test_controlled.py`（礼让、按着的键松开、断开、提示的文字和按钮、音量；CI 的 Xvfb 里还启动真的提示窗口）、`tests/test_desktop_process.py`、`tests/test_links_topology.py`、`tests/test_desktop_input.cjs`、`tests/test_desktop_ext.cjs`。

### 22.13 对方电脑的声音、这边的手柄

- **声音**（`sound.py`）：对方电脑正在放的声音在查看端播放，默认开着，控制中心的“音量”调这边多响或静音（`hear`、`deaf`，按设备记住；静音时对方不采集）。
  - 取声音：Windows 是默认输出设备的 WASAPI 环回，macOS 是 ScreenCaptureKit（13 起，用的是已有的屏幕录制权限，`sound_mac.py`），Linux 是 PulseAudio / PipeWire 的 `@DEFAULT_MONITOR@`（`libpulse-simple.so.0`，没有就不提供）。都不装驱动。输出设备换了、采集断了，3 秒后重新打开。
  - 一台电脑只采集一次、编码一次（Opus，48 kHz 立体声，96 kbit/s，20 毫秒一个包），所有在听的会话共用，没人听就停。安静 0.5 秒后不再发，包的序号照样往下数。
  - 协议：hello 的 `features` 有 `sound` 时，查看端发 `{"t":"sound","on":true|false}`，主机发 `{"t":"sound","n":<序号>,"d":"<base64>"}`。有 UDP 媒体通道时走通道（`lane_wire.SOUND`，类型 9）：每个数据报带上前两个包，丢了不用等重传；走 P2P 隧道的洞时隧道自己会补，不重复带。查看端核心按序号去重，再用同一条消息交给页面。旧版本丢掉不认识的类型。走流时最多等 0.2 秒，再多就丢最早的。
  - 播放（`desktop-sound.js`、`desktop-sound-worklet.js`）：WebCodecs 解 Opus，AudioWorklet 播放。先攒 40 毫秒，断过就多攒一点（最多 240 毫秒），攒多了快 0.5% 放掉，丢的包用静音补。同一台电脑开了几个窗口时只有一个出声（Web Lock）。浏览器不让自动播放时，第一次点击或按键后开始。没有 `AudioDecoder` 的浏览器（Safari 26 以前）不提供声音。
- **手柄**（`gamepad.py`、`desktop-pads.js`）：插在这边的手柄（最多 4 个），对方电脑上出现一个虚拟的 Xbox 360 手柄，震动传回来。
  - 查看端用 Gamepad API 读，有变化才发 `{"t":"pad","i":0–3,"s":[按键,左扳机,右扳机,左x,左y,右x,右y]}`（按键和范围同 XInput），`"s":null` 是拔掉；主机发 `{"t":"rumble","i","s":[强,弱]}`（0–255）。窗口不在前面或“仅观看”时按键全部松开；对方的人在动键鼠时（§22.12）也松开。会话结束就拔掉。
  - hello 的 `pads`：`yes`；`driver`，Windows 上没有 ViGEmBus 驱动（装过 Sunshine 之类串流软件的电脑一般已经有）；`no`，macOS 造虚拟手柄要苹果单独批准的权限，做不了。
  - Linux 用 uinput，只有 root 能用：系统服务里由核心建，会话助手用一行 `{"pad","state"}` 告诉它；不传震动。
- 测试：`tests/test_sound.py`、`tests/test_gamepad.py`（CI 的 Linux 上建一个真的）、`tests/test_lane.py`、`tests/test_system_mode.py`、`tests/test_desktop_sound.cjs`、`tests/test_desktop_pads.cjs`。

### 22.14 应用里的远程画面由应用自己画

主人的决定：应用里的远程画面不走网页，Windows、macOS、Linux 各写各的显示部分；出错时**不退回**网页画面。网页画面（`desktop-h264.js`、`desktop-video.js`）留给浏览器里的控制台，两者并行，谁也不替谁。

实测（1080p，从收到一张到它上屏，中位数）：网页 39–43 ms，原生 14–19 ms（Windows，RTX 4060，60 fps）。

- **分工**：页面（`local/desktop.js`）仍管会话、键鼠和画面上面的一切（标签栏、控制中心、提示），画面所在的地方是透明的；应用在页面后面解码、显示。页面只发单向消息告诉应用拿哪个会话的画面、画在哪（`local/desktop-native.js`：`take`、`leave`、`show`、`hide`、`close`），应用用事件 `anx:picture` 报计数。
- **从核心拿画面**：页面自己选一个 sid，放在会话地址里（`?picture=<sid>`）；这个会话的**每一张**画面，包括夹在 RFB 流里的，都送到同一个 sid 的视频连接（`/desktop/video?sid=`，中心模式的别的设备是 `/api/remote/desktop/video?sid=`）。应用的连接到之前先存着（最多 240 张，从关键帧开始）。
- **画面属于标签页，不属于会话**：编号写在标签页的描述里（`picture`），会话重连、休眠时最后一张留着。标签页换窗口时应用先把画面移过去，再告诉那边的页面，所以没有黑的时候；多屏幕的一块拖出去时复制一份当时的画面（`copy`）。一个画面只归一个窗口，别的窗口发来的消息不理。
- **共用的部分**（`desktop/picture`，crate `anx-picture`）：视频连接、排队、丢旧图要关键帧、30 秒内失败两次就换处理器解，处理器也不行才报 `unfit`、双方换编码（§22.4）、计数。每个系统一个文件，三样东西：位置（`Layer`）、画（`Painter`）、解码（`Decoder`）。

| 系统 | 解码 | 显示 |
| --- | --- | --- |
| Windows | FFmpeg：显卡（D3D11VA）或处理器 | 页面下面的 DirectComposition 视觉对象，交换链 `FLIP_DISCARD`，`Present(0, RESTART)` |
| macOS | VideoToolbox | WKWebView 下面的 `AVSampleBufferDisplayLayer` |
| Linux | FFmpeg：NVIDIA 显卡（NVDEC）或处理器 | 透明的 WebKitGTK 下面的 `Gtk.GLArea`，OpenGL 换算颜色 |

- **FFmpeg 不另外带**：用核心里 PyAV 已有的那份（`core/_internal/av.libs`），按名字取函数，所以程序没有变大多少，HEVC 也不需要微软的扩展。能解什么在启动时各真解一张试出来，放进握手（§22.4 的协商）。自动时仍只要能硬解的 AV1 / HEVC，其余用 H.264；4:4:4 在 Windows、Linux 上由处理器解，macOS 没有。
- **Windows**：窗口不透明，WebView2 背景透明，视觉对象放在它下面（`topmost = false`）。显示器刷新率和画面帧率相同时，交换链里排着的旧图会被新的顶掉（`RESTART`，3 个缓冲），不会一直欠一帧。
- **macOS**：不能用 Tauri 的 `with_webview`（它会让网页视图不释放），网页视图从窗口里找（`see_through`）。视图只在主线程释放。
- **Linux**：启动器是 Python，所以 crate 编成 `libanx_picture.so`，用 ctypes 调（`launcher.rs`）；解好的图从显卡拷回内存再交给 OpenGL。PyAV 的 Linux 版 FFmpeg 只带 NVDEC，没有 VAAPI，**Intel、AMD 显卡的 Linux 电脑用处理器解**。用 NVIDIA 驱动时 WebKitGTK 默认不用显卡画页面，而那条路不清掉透明处的旧内容，所以启动器给远程窗口打开另一条（`WEBKIT_FORCE_DMABUF_RENDERER`、`WEBKIT_DMABUF_RENDERER_FORCE_SHM`），主窗口照旧。
- **命令**：Windows、macOS 是 `remote_picture`，自己的权限 `allow-remote-picture`，和 `tab_window` 一样只给 `view-*` 窗口里控制台的准确来源；Linux 的消息带每次启动随机的口令，只认控制台的页面。
- **测试**：`cargo test`（`desktop/picture`；`ANX_FFMPEG` 指向 `av.libs` 时每种编码在显卡和处理器上各解一遍，对颜色）、`tests/test_desktop_native.cjs`、`tests/test_desktop_video.py`；真实窗口里看屏幕上的颜色：`tests/test_tab_windows_native.py`（Windows、macOS）、`tests/test_remote_windows_gtk.py`（Linux）。CI 在三个系统上跑 crate 的测试，真实窗口的测试要手动跑。
