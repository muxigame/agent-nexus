# Agent 对话（agent chat）设计

> 状态：实现中。对应 owner 需求：概览页集成聊天；选设备和 CLI；CLI 安装/登录状态与安装进度；会话发现与管理；
> ask_user / 邮件 / 会话打通；工作目录；系统提示词片段 + `$变量`；临时目录管理。

## 1. 两层模型：运行位置 与 工作上下文

一次对话（run）有两个独立的“设备”概念：

| 层 | 含义 | 决定什么 |
|---|---|---|
| **运行位置**（runner device） | CLI 进程跑在哪台设备上 | 用哪台设备上装好的 CLI、哪份登录态；会话发现和管理也在这台设备上做 |
| **工作上下文**（context） | Agent 要操作的设备和目录 | 注入提示词的 `$device` / `$workdir`；是否需要经网关工具操作 |

- 选 **本机**：运行位置 = 当前控制台所在设备（本机控制台）。发现/管理的是本机的 CLI 和会话，直接调用进程内的 AgentHub，不经网关，云端断开也能用。
- 选 **远端设备 X**：运行位置 = X。所有发现、管理、运行请求都发给 X 上的 AgentHub（云端控制台：网关直接转发；本机控制台：经网关中转）。
- 工作上下文默认 **与运行位置相同**（模式 `direct`）：CLI 在 `$workdir` 里直接用自己的工具工作，不需要网关。
- **经网关操作其他设备**（模式 `gateway`）：CLI 在运行设备上跑，但要操作上下文设备 Y 的目录 D。界面上不是单独的选项：
  在“目录”标签里选了其他设备上的目录就是这个模式，选运行设备自己的目录就是 `direct`（见 §11“目录”标签）。网关为 (Y, D) 签发一个
  workspace handle（`use_device` 的 `workspace_id`），提示词片段“网关工作方式”被启用并带上 `$handle`、`$context_device`、`$context_workdir`。
  CLI 通过运行设备的**本机 MCP**（`http://127.0.0.1:8399/mcp`，design.md §19）使用网关工具，不需要手动配置：客户端事先在 CLI 的配置里
  写好 `agent-nexus` 配置项（CLI 已经通过云端网关接入时用它原有的连接器，不重复添加），写不进去的（dsh、命令里有 `{mcp_url}` 的自定义 CLI、关闭了自动接入）
  这次运行用参数临时接入；API 模型在进程内接入。提示词片段“Agent Nexus MCP 与工作区”（`$mcp_hint`）写明用哪个连接器、
  已选好的 `workspace_id`、目标设备和目录、邮箱地址。只有什么都接不上时（本机 MCP 关闭、未加入、已吊销、已锁定、网关过旧、网关关闭了设备接入、凭据不被接受，或这个 CLI 接不了）状态栏才提示原因。

`direct` 模式下网关仍然用于 ask_user / 邮件：运行开始时网关为 (运行设备, workdir) 签发 handle 并绑定邮箱地址，
这样 Agent 调 `ask_user`、`mail_send` 时能落到同一个会话里。网关不可达时（本机 + 云端断开），对话照常进行，只是没有 ask_user / 邮件。

## 2. CLI 注册表（多 CLI）

`agent_nexus/agents/registry.py` 定义每种 CLI（`kind`）：

| kind | 名称 | 可执行文件 | 安装（Windows / macOS / Linux） | 登录检测 | 对话适配器 |
|---|---|---|---|---|---|
| `claude` | Claude Code | `claude` | `npm i -g @anthropic-ai/claude-code`（或官方 install.ps1 / install.sh） | `claude auth status`（JSON，exit 0 = 已登录，`authMethod`）；命令不可用时看 `~/.claude/.credentials.json` / `ANTHROPIC_API_KEY` | `claude-stream`：`claude -p --output-format stream-json --verbose --input-format stream-json` |
| `codex` | Codex | `codex` | `npm i -g @openai/codex`（或官方 install 脚本） | `agent_cli.codex_signed_in`；`codex login status` | `codex-exec`：每轮一个 `codex exec --json`（续接用 `exec resume <id>`） |
| `dsh` | DeepSeek Harness | `dsh` | `npm i -g @deepseek-ai/dsh`（需要 Node.js ≥ 22） | 环境里有 `DEEPSEEK_API_KEY` / `OPENROUTER_API_KEY`，或 `~/.dsh/settings.yaml` 存在 → ok；否则 unknown | `acp`：`dsh --profile acp`（ACP over stdio）；失败时退化为 `text`：`dsh --profile headless <prompt>` |
| `gemini` | Gemini CLI | `gemini` | `npm i -g @google/gemini-cli` | `GEMINI_API_KEY` / `~/.gemini/oauth_creds.json` | `acp`：`gemini --experimental-acp` |

每个定义包含：`kind, label, binaries, install{win,mac,linux}, version_args, login_probe, sessions(发现规则), adapter, resume 支持, 权限模式表`。
用户可在 `agent-nexus.json` 的 `agents.custom` 里覆盖命令模板或添加新 CLI（同样的字段，适配器选 `text` / `jsonl`）。

**状态**（`agent_info`）：`{kind,label,installed,path,version,login:"ok|missing|unknown",install:{job_id,state,progress,log_tail}|null,supports:{resume,approvals,stream}}`。

**安装**：后台任务（参照 `plugins.manage.Jobs`），以执行账户运行安装命令，逐行收集输出，按 npm/安装脚本的输出估算进度（阶段：下载 → 安装 → 校验版本）。
完成后重新探测。没有 npm 时提示先装 Node.js 或用官方安装脚本。

## 3. 会话发现与管理（按 CLI 分组）

`agent_nexus/agents/sessions.py`，在运行设备上执行，以执行账户的 HOME 为准：

- Claude：`~/.claude/projects/<mangled cwd>/<id>.jsonl`
- Codex：`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`（`$CODEX_HOME` 优先）
- dsh / gemini：注册表里的 glob；未知格式时只列文件和时间。

每条会话：`{kind,id,title,cwd,updated_at,created_at,messages,size,source:"disk",managed:bool,pinned,archived,alias}`。
标题取首条用户消息（截断）或 CLI 自带的 summary。读取有大小上限并缓存（mtime + size）。

Codex 多代理 / 分叉（字段名和分叉点的计数方式按真实 rollout 推测，未在所有版本上核实）：
- 子代理线程（`session_meta.parent_thread_id` / `source.subagent.thread_spawn`）不单独列出，并入顶层会话的 `subagents`（个数，含嵌套）；
  按 id 仍可打开（`parent_id`、`agent_nickname`）。父会话不在列表里（已删除或超出列表窗口）的子代理作为普通会话列出（`orphan: true`）。
  `source.subagent` 是字符串（review、compact 等）的线程没有父 id，照常列出。
- 分叉（`forked_from_id`）是独立会话，带 `forked_from`；标题取分叉点之后自己的第一条提问。
- 同一线程 id 写在多个 rollout 里时合并成一条：续接用最新文件；历史按时间拼接，新文件开头复制的旧历史（只比内容，不比时间戳）跳过一次；标题取最早文件的提问。
- 界面：会话行显示「子代理 N」；分叉嵌在原会话下面（见下文「分叉嵌套」）。

管理元数据（重命名、置顶、归档、隐藏）存在 `<root>/.anx/agents/sessions.json`，不改 CLI 自己的文件。
anx 以 root 运行（Ubuntu 系统服务）而执行账户是普通用户时，发现、读取、删除只认**执行账户自己拥有的普通文件**（`lstat`，不跟随文件符号链接）：
执行账户在 `~/.claude/projects/` 里放一个指向 root 目录的符号链接，既列不出也删不掉里面的文件。
“删除”= 从列表隐藏；可选“删除会话文件”，需二次确认，只删除注册表认识的会话文件。

`agent_session_read`：把会话文件规范化成统一事件（见 §4），用于在聊天区展示历史。

UI：侧栏顶部是 CLI 标签（Claude Code / Codex / DeepSeek / 全部），下面按最近时间列出会话，常规行仅显示标题和时间 / 状态，可搜索目录，悬停查看完整标题和目录；
置顶在前、归档折叠。点会话 = 加载历史并可以续接。

**待回答**：会话（`s.address`，会话元数据里的邮箱地址）或还没落盘的 run（`run.address`）有 open 的 ask（Agent 调了 `ask_user`
还没人回答）时，会话行标题后面有一个强调色的小标签「待回答」（问号图标，多个时「待回答 N」，`aria-label`「有 N 个提问等你回答」），
它所在的 CLI 标签右边多一个强调色小点（title / aria-label 里写出个数）。数据来自 `GET /api/inbox/asks?state=open&group=from`
（网关按提问者分组数全部 open 的 ask：`{counts:[{from_address, from, open}]}`，设计 §8.12；不认识 `group` 的旧网关返回 `{asks}` 列表，
也能用）。纯函数 `askCounts` 把每个提问者同时记在原始地址（`name@<agent_id>`，`from_address`）和显示地址（`name@<别名或主机名>`，`from`；
会话和 run 上存的是这个）下，同一种写法只记一次。传输适配器可以给 `openAsks()` 代替，没有 `conversation` 的传输不读。对话页显示着时每 15 秒
读一次，页面隐藏或对话被别的页面换下时不读，重新显示、接回页面和在对话里回答之后立即读一次（正在读时又要读，就在这次读完后马上再读一次，
免得回答前发出的读把标签留到 15 秒后）；读失败（本机 + 云端断开）时安静地不显示标签。

**分叉嵌套**（`ui/session-tree.js`，纯函数，`tests/session_tree.test.cjs`）：
- 分叉关系 `forked_from`（同一 CLI 的会话 id）的来源：Codex `session_meta.forked_from_id`；Claude Code 记录里第一条
  `forkedFrom.sessionId`；控制台「分叉继续」以及 Claude 主会话 init 明确指向本次运行原会话的分叉，由 hub `_on_session` 写进
  元数据 `forked_from`。仅变更会话 id（例如 `/clear`）不推断分叉。CLI 显式来源优先，元数据只补缺。
- 旧式 Claude 文件中，继承记录可能保留原来的 `sessionId` 和消息 `uuid`。仅在复制前缀后确有本文件自己的主会话消息、
  且同一项目下来源文件中能核对相同消息标识时恢复关系；多代按最近一代，不按标题、时间、`parentUuid` 或目录相似程度配对。
  大文件首尾不连续时限量查找交界（额外最多 2 MiB），证据不足仍独立列出。只在内存中关联，不改历史文件。
  列表窗口外的可见父会话随分叉列出，仍遵守搜索、隐藏和归档；分叉标题优先自己的第一条提问，没有时再用继承的。
- 列表里分叉显示在原会话下面（每级缩进 14px，最多 3 级，更深的保持第 3 级缩进，`aria-level` 仍是真实层级），
  原会话下面一行「N 个分叉」（N 算所有层级，即折叠后藏起来的数量）可以折叠；折叠状态是每个浏览器自己的
  （`chatStore.forkCollapsed`，最多记 200 个），默认展开，当前打开的会话所在的分支总是展开，搜索时全部展开：
  这两种情况下那一行不能点（`aria-disabled`），提示「当前打开的会话在里面」/「搜索时全部展开」，存的折叠状态不变。一组（原会话 + 所有分叉）按其中最新的活动排序，组内按时间倒序。
- 只有原会话也在同一组里（置顶 + 最近一棵树，已归档另一棵）、没有 `detached`、本身没置顶的分叉才嵌套；其余照常列在顶层，
  下面一行「分叉自 ‹原会话›」，原会话不在时注明（已删除或不在列表里 / 已归档 / 已从列表移除 / 不在筛选里）。
  置顶的分叉留在「置顶」里；置顶的原会话把它的分叉带进「置顶」。归档原会话不会归档分叉；删除原会话后分叉保留
  `forked_from`，恢复原会话又会嵌套回去。
- 右键菜单（会话行 ⋯ 同）：嵌套的分叉「移出到顶层」，移出过的「放回原会话」（不能放回时灰掉，提示原因：原会话不在列表里 / 原会话已归档 / 这个分叉已归档 / 置顶的会话显示在置顶里），
  有原会话的「打开原会话」。移出 / 放回存在设备端的会话元数据 `detached`（`agent_session_meta {detached}`），
  换设备、换浏览器都一样。

**调整宽度**（`ui/side-resize.js`，`tests/side_resize.test.cjs`）：会话列表右边缘是一条分隔条（`role=separator`），
拖动在 200–480px 之间调整，同时保证对话区不窄于 420px（窗口变窄时列表先让，记住的宽度不变）；
聚焦后 ←/→ 每次 16px，Home / End 到两端，双击恢复默认（232px，窄于 1000px 时 216px）。宽度是每个浏览器自己的
`chatStore.sideWidth`。手机抽屉模式和收起时没有分隔条。CLI 标签换行显示，不再横向滚动；列表窄于 240px 时每个标签
只显示图标和会话数（名称在 title / aria-label 里）。

## 4. 统一事件

所有适配器把 CLI 输出转成同一种事件，前端只认这一种：

```json
{"seq": 12, "t": 1764150000.1, "type": "message", "role": "assistant", "text": "…"}
{"type": "thinking", "text": "…"}
{"type": "tool", "id": "call_1", "name": "Bash", "title": "npm test", "input": {…}, "status": "running|ok|error", "output": "…(截断)"}
{"type": "tool", "id": "call_2", "status": "ok", "output": "…", "images": [{"mime": "image/png", "data": "<base64>"}, {"mime": "image/png", "omitted": true, "bytes": 3145728}]}
{"type": "file_change", "path": "src/a.ts", "kind": "edit|add|delete", "diff": "…"}
{"type": "file_change", "path": "/srv/app/a.py", "kind": "edit", "diff": "…", "remote": true, "device": "<workspace_id>"}
{"type": "approval", "id": "ap_1", "tool": "Bash", "summary": "rm -rf build", "state": "pending|allowed|denied"}
{"type": "ask", "ask_id": "q_…", "title": "…", "options": […], "state": "open|answered"}
{"type": "mail", "message_id": "m_…", "from": "codex@pc", "subject": "…", "body": "…"}
{"type": "status", "state": "starting|running|idle|done|failed|stopped", "session_id": "…", "usage": {"input": 0, "output": 0, "cost_usd": 0}}
{"type": "error", "text": "…"}
{"type": "user", "text": "…"}
```

**工具结果里的图片**（`tool.images`，实时和历史回放都有）：工具结果里的图片原样带给界面，文字仍在 `output`。
来源：Claude Code stream-json / jsonl 的 `tool_result` 内容块 `{type: image, source: {type: base64, media_type, data}}`；
MCP 结果的 `{type: image, data, mimeType}`（Codex `mcp_tool_call` 的 `result.content`、ACP 工具的 `content`、API 模型调用本机 MCP 的结果，
Codex 历史里 `function_call_output` 和 `mcp_tool_call_end` 的结果）；Codex 历史里 view_image 之后那条只有图片的用户消息（`input_image` 的 data URL）
挂到这次 view_image 调用上。每次调用最多 4 张，每张 base64 最多 1,500,000 个字符；更大的、或不是 png / jpeg / gif / webp / bmp / avif 的，
只留 `{mime, omitted: true, bytes, reason}`（`bytes` 是解码后的大小；`reason`：`size` 太大、`type` 格式不支持、`invalid` 不是 base64），不带数据。
URL 安全的 base64（`-` / `_`）先换成标准字母表（`+` / `/`）并补齐 `=`，所以带出去的 `data` 总能通过控制台的检查。
历史回放一次最多保留最新的 40 张（`HISTORY_IMAGES_MAX`），而且这些图片的 base64 合计不超过 12,000,000 个字符（`HISTORY_IMAGES_CHARS`，
从最新往前算），更早的变成 `reason: "history"` 的 omitted 占位——远程设备的历史回复要经网关 websocket，单条消息上限 32 MiB
（`federation.MAX_MESSAGE_BYTES`）。CLI 会话和 API 模型会话（`ApiStore.read_events`）用同一个 `_cap_history_images`。
实现：`sessions.tool_images` / `sessions.image_entry`。

**经网关改文件的 diff**（`file_change` 带 `remote: true`）：Agent Nexus 的设备工具 `edit_file(path, old_string, new_string, replace_all)`、
`file_write(path, content, mode)`、`patch_file(patch, workdir, dry_run)` 成功后，适配器像 Claude 的 Edit / Write 一样发 `file_change`，
另带 `remote: true` 和 `device`（调用里的 `workspace_id`，tooluse 里内层参数的 `workspace_id` 或 `mcp_id` / `"<设备>.tool"` 的前缀；
API 模型用的是这次运行的 workspace 句柄；都没有时不带）。`device` 是这次运行自己的 workspace 句柄时（网关签发的 32 位十六进制 id，
控制台不认识），运行设备换成句柄所在设备的网关 id，另带 `device_name`（设备显示名）和原来的 `workspace_id`：实时事件在 `Runs._push` 里换
（`run.context.handle_device`），历史回放按会话元数据里记下的 `handles`（`[{handle, device, name}]`，最近 8 个）换（`sessions.map_handle_devices`）。
Agent 用 use_device 拿到的其他句柄不在其中，照原样带出。认得直接调用（Claude `mcp__<server>__edit_file`、Codex `<server>.edit_file`、
Codex 历史里的 `mcp__<server>__edit_file` / `<server>__edit_file`、API 模型的 `edit_file` / `nx_edit_file`、ACP 标题是这些名字的工具）和
`tooluse(tool="edit_file", arguments={…})`；参数形状也要对（别的 MCP 同名但参数不同的工具不算）。diff：edit_file 是 old → new；
file_write 的 overwrite / create 是 `kind: add`、从空内容起的 diff（不知道旧内容），append 是 `kind: edit`、只有 `+` 行；
patch_file 就是补丁本身，按 `---` / `+++` 头每个文件一条（路径取补丁头，`/dev/null` 一侧决定 add / delete，其余 edit）。
失败的调用（`is_error` / `isError`、Codex 的 `error` 或 failed 状态、设备返回 `{"status": "error"}`）和 `dry_run` 不发。
历史回放（Claude jsonl、Codex rollout）同样在拿到成功结果后补出这些事件。实现：`sessions.gateway_file_changes`（`adapters.gateway_file_changes` 包一层）。

**工具卡片怎么显示**（`ui/tool-format.js`，纯函数，`tests/tool_format.test.cjs`）：
- 名称：去掉 MCP 前缀（`mcp__<server>__<tool>`，server 本身可以带 `_` / `-`，如 `claude_ai_agent-nexus`；Codex 的 `<server>.<tool>`；`<server>/<tool>`），
  已知工具换成简短的中文动词：Agent Nexus 工具（exec_command 执行命令、file_read 读取、file_write 写入、edit_file / patch_file 编辑、file_grep 搜索、
  mail_send 发邮件、ask_user 提问、use_device 选择设备……）、Claude Code / Codex 内置工具（Bash / shell 执行命令、Read 读取、Write 写入、Edit / MultiEdit 编辑、
  Grep 搜索、Glob 查找文件、WebFetch 抓取网页、web_search 网页搜索、Task 子代理、TodoWrite / todo_list 任务清单……）和 ACP 的 kind（execute、read、edit……）。
  `tooluse` 显示它调用的内层工具（`arguments.tool`）。不认识的工具显示去掉前缀后的原名。完整原名在名称的 title / aria-label 里，展开后「原始调用」里也有。
- 标题：这次调用最有用的那个参数——命令（cmd / command，数组用空格连起来）、文件（只显示文件名，完整路径在 title，可点击打开，见 §17.2）、
  搜索的 `pattern · 目录名`、URL、查询、邮件的「收件人 · 主题」、ask_user 的问题、use_device 的「设备 · 目录」、file_copy 的「源 → 目标」、
  exec_wait / write_stdin 的「会话 N」。都没有时用事件自己的 `title`（`adapters.tool_title`，ACP 的标题），和工具名相同时不重复显示。
- 展开后：参数可读地显示——命令、写入的内容、old/new_string 等长文本各自一个代码块（带「命令」「内容」「原文」「改为」等小标题；
  `input` 只有 Codex 的 apply_patch 标「补丁」，别的工具用参数名本身），
  其余参数是 `键  值` 两列（`workspace_id` 只是路由，不显示）；输出是 exec 结果（`{output, exit_code, wall_time_seconds, shell}` 的 JSON，
  MCP content 里套着的 JSON，或网关 `[exit 0 · 2.4s · 设备 · bash]` 头）时只显示输出正文，上面一排小标签「退出码 0 · 2.4 s · bash」
  （只有说明失败的那个标签标红：非 0 的退出码或「出错」，shell 名、用时不标；还在运行时「仍在运行 · 会话 N」；Codex shell 事件自带的
  `exit_code` 也显示；网关头 `]` 后面的附注也是标签：`(truncated from ~N tokens)` 显示为「已截断（约 N tokens）」，其他附注原样）；
  别的 JSON 两格缩进排版，但含超过 15 位的整数（JSON.parse 会改掉超过 2^53 的数）时原样显示；
  截断的 JSON 和普通文本原样显示，不做任何反转义。「原始调用」（默认收起）里是完整工具名、server 和原始参数 JSON，什么都不丢。
- 审批卡片（`approval.tool`）和读屏提示用同样的简短名称，完整名在 title 里。历史回放和实时事件都经同一个 `toolNode`。
- 图片（`tool.images`）：`toolImages` 只认 png / jpeg / gif / webp / bmp / avif（从不显示 svg），数据必须是 base64、不超过 1,500,000 个字符，
  每次调用最多 4 张，图片只用 `el("img", {src: "data:<mime>;base64,…"})` 建出来。一行式的状态行（✓ / ✗ 图标、名称、标题）不变，
  收起时它下面多一排缩略图（高度不超过 120px，是 summary 的第二行，点缩略图不会展开这一行）；展开后正文里是大一些的图。点图片打开大图（弹窗）。
  展开后缩略图那一排隐藏，图片只在正文里出现一次。
  omitted 占位按 `reason` 显示：`size`（或没有 reason）「图片过大，未显示（N MB）」，`type`「图片未显示（格式不支持）」，
  `invalid`「图片未显示（数据无效）」，`history`「较早的图片，历史中未保留（N MB）」。URL 安全的 base64 同样先换成标准字母表再检查。
  「显示图片」关掉时每张图换成一行「图片（点击显示）」（§11）。
- 经网关改文件（`file_change` 带 `remote: true`）：「修改 / 新增」标签后先显示设备（`device` 是控制台认识的设备 id 时用它的名称，
  否则用 `deviceNames` 里记下的名称或事件带的 `device_name`，再不然：32 位十六进制的 workspace 句柄显示「远程设备」，其他提示显示它本身，
  太长截短，完整值在 title），再显示路径和 +/− 统计，展开是红绿 diff。
  路径是那台设备上的：认识这台设备时经它打开（`agent_file_stat` / `agent_file_read`，§17），不认识时只显示文字，从不当成运行设备的本地文件打开。
  同一次调用的工具行（「编辑 a.py」）仍保留在它上面，两行连在一起读。

## 5. 运行（run）

`agent_nexus/agents/runner.py`。一个 run = 一个会话窗口，在运行设备上：

- `agent_run_open {kind, workdir, resume_id?, prompt, permission, preset?, fragments?, context?, model?, effort?, attachments?, stage?}` → `{rid, session_id?, model, effort, moved_from?}`
  （`attachments` / `stage` 见 §18；`workdir` 和会话记录的目录不同时是“换目录续接”，见 §19，成功时带 `moved_from` = 原目录）
- `agent_run_send {rid, prompt, model?, effort?, attachments?, stage?}`：发下一轮（claude-stream 写入 stdin；codex-exec 启动 `exec resume`）；`model` / `effort` 与当前不同时从这一轮起换模型 / 思考强度（§16.7）；
  有附件时 `prompt` 可以为空
- `agent_run_read {rid, cursor, wait≤20}` → `{events, cursor, state}`（长轮询，与 `term_read` 一样有上限，不取消进行中的调用）
- `agent_run_answer {rid, approval_id, allow, remember?}`：回应审批
- `agent_run_stop {rid}`：中断当前轮；`agent_run_close {rid}`；`agent_run_list {}`：在跑的 run

进程一律以执行账户启动（`accounts.effective(root, "terminal")` 的 `popen_args` / env），工作目录必须存在且在允许范围内（§7）。

**Ubuntu 系统服务（root 核心）里找 CLI**：和 Windows「为所有用户安装」（SYSTEM 服务按当前登录用户运行）是同一个模型——对话、终端都以执行账户
（`accounts.default`，安装时写成桌面用户）运行，env 是执行账户的（`HOME`、`USER`、`/run/user/<uid>`），PATH 仍是 systemd 给核心的 PATH，
不含用户 `~/.profile` 里加的目录。所以：
- `registry.locate` / `agent_cli.find` 先查这个 PATH（同一个 CLI 装了好几份时 Codex 用版本最高的那份，见 §16.7「用哪个 Codex」），再查安装器常放、但不在 PATH 上的位置（`agent_cli.candidates`）：`~/.local/bin`
  （Codex、Claude 的官方安装脚本）、`~/.npm-global/bin`、`~/.npmrc` 里 `prefix=` 指的 `<prefix>/bin`、`~/.local/share/pnpm`、
  `~/.bun/bin`、`~/.volta/bin`、`~/bin`、`~/.nvm/versions/node/*/bin`（新版本在前）、`~/.claude/local/claude`。
- npm 装的 CLI 是 `#!/usr/bin/env node` 脚本，node 就在同一个 nvm 目录里；以前 systemd 的 PATH 里没有 node，启动报
  `env: 'node': No such file or directory`。现在运行对话（`Runs.start`）、探测（`registry.run_capture`）和终端页的 `--version`
  （`terminal._version_of`）都调 `registry.cli_folder_on_path`：只有当脚本是 `#!/usr/bin/env <解释器>`、这个解释器不在当前 PATH 上、
  而 CLI 旁边正好有它时，才把 CLI 所在目录插进 PATH，位置在私有 `anx` 之后、系统 PATH 之前。原生二进制（如 macOS 上 Codex.app 的
  Resources 目录）、PATH 上已有解释器的脚本都不改 PATH，免得 App 自带的 node、rg 等盖住系统的。
- 设备列表的 `agent_runtimes`（网关控制台、`mail_who`）按执行账户找（`agent_cli.user_env(root)`：只有显式传 `root` 时 Linux 才换成执行账户的
  env；不传仍是本进程的 env——hub、MCP 链接在自己没有执行账户时用它兜底，那时进程以 root 运行，绝不能拿到桌面用户的 HOME，否则 root 会往用户的
  `~/.claude` 里写 root 所有的文件）。终端页的工具按钮（`terminal.detect_clis(account)`）用终端账户的 env 找，`--version` 以终端账户运行：
  用户 HOME 里的程序不会被 root 执行。以前它们按 root 的 HOME 找，Ubuntu 上一律显示 Claude / Codex 未安装。`agent_cli.runtimes` 的
  十分钟缓存按「谁的视角」（本进程 / 某个 root 的执行账户 / 某个 env 的 HOME+PATH）分开存，一个视角的结果不会顶替另一个。
- Windows「为所有用户安装」不变：终端按钮仍用 `winsession.environment`（屏幕用户的 env）查找，`--version` 仍以 SYSTEM 带用户 env 运行
  （原有行为，没有改成以用户运行）。

**运行环境里的 `anx`**（`agents/anx_shim.py`，`Runs._env(..., path_first)`）：安装包从不把 `anx` 放进 PATH（Windows、macOS 直接用运行时
venv 的 python 启动核心，deb 只装 `/usr/bin/agent-nexus`），而 venv 自己的 bin 目录也不能放进去（里面的 `python` 和依赖脚本会盖住用户的
工具）。所以 hub 在会话文件夹的内部目录（`~/.agent-nexus/chats/<key>/.anx/`，§8）里建一个只有 `anx` 的 `.bin`，放在 PATH 最前面（PATH 的键名不分大小写，Windows 上是 `Path`）：
POSIX 是一个 `#!/bin/sh` 脚本，`exec <这个客户端的 python> -P -m agent_nexus.cli --root <root> "$@"`；Windows 复制 venv 的 `anx.exe`
（uv 的启动器，内含 python 的绝对路径，PowerShell / cmd 都能找到，也不经 cmd.exe 二次解析 `& | ^ %`），没有可用的启动器时改写
`anx.cmd`；两种情况旁边都有一个无扩展名的 sh 脚本 `anx`，给 Git Bash（Windows 上 Claude Code 的 shell）用（与 npm 的做法相同：bash 优先
运行它，PowerShell / cmd 按 PATHEXT 不会选它）。它先 `export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'` 再启动 `anx.exe`：否则 MSYS
会把传给原生程序的 `/srv/app`、`/var/log` 这类参数改写成 `C:/Program Files/Git/srv/app`，在 Linux 设备上运行错误的命令。只对 anx
关掉路径转换，不改整个 run 的环境（Claude 的其他命令仍按 Git Bash 的习惯转换）。会话文件夹在交给执行账户之后写入，账户可读可执行；Android 不写（应用数据不能执行，也没有 CLI Agent）。
同时设置 `ANX_CONSOLE_URL=http://127.0.0.1:<控制台端口>`：`anx devices / exec / wait / kill / cp` 只连这个地址（本机 MCP 的 `/mcp`
和 `/mcp/self`），不读根目录、不需要凭据；`ANX_ROOT` 照旧被去掉（所以脚本带 `--root`）。API 模型（§16.4）不写这些。
事件缓冲每个 run 最多 2000 条 / 16 MB（一条带 4 张图的工具事件约 6 MB），超出丢最旧的并记录 `dropped`；刚放进来的那条从不丢，
哪怕它自己就超过上限。`agent_run_read` 一次最多返回 500 条、合计不超过 12 MB（至少一条），远程设备的回复不会超过网关 websocket 的 32 MiB。run 空闲 30 分钟自动关闭进程（会话文件仍在，可续接）。

**权限模式**（每个 CLI 映射到自己的参数）：

| 模式 | Claude | Codex | dsh |
|---|---|---|---|
| `ask`（默认）需要审批 | `--permission-prompt-tool` 指向 anx 的审批 MCP 工具 | `--sandbox workspace-write --ask-for-approval never`（exec 模式不能交互审批，越界操作会被沙箱拒绝） | ACP `session/request_permission` → 审批卡片 |
| `edits` 自动改文件 | `--permission-mode acceptEdits` | `--sandbox workspace-write` | — |
| `readonly` 只读 | `--permission-mode plan` | `--sandbox read-only` | — |
| `full` 完全信任 | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` | — |

`full` 在 UI 上需要明确勾选，且不作为新对话的默认值；选过之后它是这个会话的选择（见下面“权限是会话的”）。界面的权限菜单按 `agent_info.permissions` 列出该 CLI 支持的模式（不支持的灰显并注明），
`supports.approvals` 为假时（Codex）“需要审批”显示为“沙箱内自动执行”，如实说明不会逐项询问。

**远程访问策略**（`agent-nexus.json` 的 `agents`）：本机控制台总能用进程内的 AgentHub；其他设备和云端控制台只有在 `agents.remote` 为真时才看得到
`agents/1`——Agent 能以执行账户运行命令，和终端一样，所以它默认跟随 `terminal.enabled`（关掉远程终端也就关掉了远程 Agent）。
`agents.allow_full_remote`（默认同样跟随 `terminal.enabled`）为假时，远程调用以 `full` 打开 run 会被拒绝（`code: permission_disabled`），
`agent_info` 带 `policy: {full: false}`，界面把“完全信任”灰显；同样的远程调用用 `agent_run_send {permission: "full"}` 把已开的 run
切到完全信任也会被拒绝（同一个 `code: permission_disabled`），界面提示错误并把权限芯片改回 run 当前的模式。
设置本身从不被界面或 AgentHub 改动。会话记住的选择是完全信任、而闸门此刻不允许时，远程控制台不再悄悄降级：芯片显示实际运行的模式
并标“受设备限制”（悬停 / 菜单里写明“这个会话选的是完全信任，但设备不允许远程使用……设备允许后会恢复”，第一次出现时另有一条提示），
打开 / 发送带 `permission: "ask"` 和 `permission_wanted: "full"`：这次按需要审批运行，会话记住的仍是完全信任，事件流里有一条警告说明原因；
闸门重新允许后，下次打开就按完全信任运行。经 `remote_handlers` 的 `agent_run_open` / `agent_run_send` 一律带上 `permission_remote: true`，
所以远程做出的完全信任选择以后被自动沿用（邮件重开、离开项目、不带模式的续接）时也要先过闸门。

**对话中切换权限**：run 已经开着时改权限芯片，下一条消息的 `agent_run_send` 带上 `permission`（只在和 run 当前模式不同时带），
从这条消息起生效：模式的校验和回退与打开时相同（CLI 没有“自动改文件”/“只读”时改为逐项审批并提示，其他不支持的模式 `code: bad_permission`）；
run 正忙时照旧 `code: busy`，不会在一轮中途切换。切换放在附件读取和忙碌检查之后、启动这一轮之前：被拒绝的消息不会改变 run 的模式。
- 每轮一个进程的 CLI（Codex exec、文本方式）：下一轮的参数直接用新模式的参数。
- 常驻进程（Claude stream-json、ACP）：参数只在启动时读，所以在空闲时结束当前进程，下一轮像空闲回收后一样用同一会话 ID 续接
  （`resume_command`，或 ACP 的 `session/load` / `session/resume`），带新模式的参数；模型、思考强度、系统提示词、会话文件夹和附件都不变。
  ACP 代理在 `initialize` 里既没有 `loadSession` 也没有 `sessionCapabilities.resume` 时，重启只能开一个新会话、丢掉对话上下文，
  所以切换被拒绝（`code: permission_switch_unsupported`，run 的模式不变，界面把芯片改回 run 的模式），新开对话时再选这个模式；
  声明能续接但 `session/load` 失败时照旧开新会话并提示“无法续接会话…已开始一个新会话”。
  Claude 切到 `ask` 时重新生成带审批服务器的 `--mcp-config`，切离 `ask` 时去掉审批服务器（只保留按旗标接入的本机 MCP）。
  没有用 stream-json 的 `set_permission_mode`：运行中切到 `bypassPermissions` 需要启动时带 `--allow-dangerously-skip-permissions`，
  而审批工具也是启动参数，重启续接最可靠。
- API 模型：每次工具调用都按 run 当前的模式判断，下一轮起提供的工具清单也随之变化。
- AgentHub 按模式推出的内容（Claude 免审批的连接器工具 `--allowedTools`、Codex 连接器的 `enabled_tools` / 免审批清单）随之重新计算；
  系统提示词里与模式有关的提示（如 `anx` 命令行是否可用）仍是打开时的。

切换成功时事件流里有一条提示“权限已切换为「完全信任」，从这条消息起生效”（`{type: error, level: notice, permission}`；主人自己从控制台
发起的切换另带 `chosen: true` 和主人要的模式 `wanted`——设备闸门把完全信任降成需要审批时 `permission` 是 `ask`、`wanted` 是 `full`，
其他窗口记住的是 `wanted`，不是降下来的模式），`agent_run_send` 的结果和 `agent_run_list` 都带 run 当前的 `permission` 和主人为这个会话的选择
`permission_chosen`。界面记着 run 的实际模式（`runPermission`）；另一个窗口切换了模式时，这里收到那条提示，芯片跟着变（这个窗口里改了芯片、
还没发出时不覆盖），不会在下一条消息里把模式切回去。
run 开着时权限菜单底部写明“切换后从下一条消息起生效”（Claude / ACP 另注明 CLI 会重新启动并续接这个会话，ACP 并注明不支持续接的代理不能切换），
切到完全信任仍需在确认框里勾选。

**权限是会话的**（取代早先“完全信任从不被记住”的规则）：主人在芯片上为一个会话选的模式——包括确认过的完全信任——就是这个会话的选择，
一直保留到主人再改：
- 设备上：`Run.chosen_permission`（控制台打开 / 切换时设，项目轮次和 hub 自己的切换不改它）写进会话元数据的 `permission`
  （远程做出的选择另记 `permission_remote`）。`agent_session_read` 返回它；`agent_run_open` 续接会话而没带 `permission` 时按它运行；
  run 关闭后被主人的邮件重新打开（§10）时也按它运行，包括完全信任（远程做出的完全信任要闸门此刻允许，否则这次按需要审批并在聊天里说明）；
  离开项目时 run 回到它（docs/projects.md §5.5），没有记录时才回到 `ask`；分叉出的新会话沿用它。
- 界面：`sessionPermission` 是打开的会话的选择（先用本窗口按设备记住的 `perms["kind:id"]`，再以 `agent_session_read` 的 `permission` 为准；
  附着到 run 时以 run 的 `permission_chosen` 为准）。重新载入、换窗口、换设备再回来、run 空闲回收后再发消息，芯片都还是这个选择，
  下一条消息按它打开或切换。芯片上没发出的改动是 `chosenPermission`，发出后成为会话的选择。`ownPermission` 只是本窗口新对话的默认值，
  仍然从不是完全信任——新对话的完全信任每次都要在确认框里勾选；一个会话的完全信任不会带到别的会话或新对话。
- 只打开会话的窗口不会降低正在运行的 run：`agent_run_open` 命中已经在跑的 run 时，只有带 `permission_explicit: true`（主人在那个窗口里
  改过芯片）才把 `permission` 转给它（见下一段）。没有在跑的 run 时也一样：界面续接会话总带 `permission_explicit`（没改过芯片时是
  `false`），这时设备用会话元数据里的选择而不是这个（可能已过时的）芯片，例如另一台设备之后改成了完全信任；不带这个字段的旧控制台仍按它的芯片。
  沿用存下的选择时 `permission_remote` 也一起沿用：远程选的完全信任，被本机不带模式的续接接手后，之后的邮件重开仍要闸门允许。

**完全信任时自动允许**：run 处于完全信任时，CLI 仍然发来的审批一律立即允许，事件流里记一条 `{type: approval, state: allowed, auto: true,
by: "full"}`，聊天区显示“完全信任，已自动允许”，不出卡片、不等超时：Claude 的审批 MCP（`approval_request`，例如切换前启动的进程）和
`can_use_tool`、ACP 的 `session/request_permission`（先选 `allow_once`，没有就选 `allow_always` 或其他 `allow*` 选项；一个允许选项都没有时
照常给主人卡片）。Codex 完全信任时本来不发审批；API 模型完全信任时本来不审批（工具事件照常显示）。**问题不自动回答**：`AskUserQuestion`、
`ExitPlanMode` 和 `ask_user` 仍然交给主人——这与 Claude Code 自己的 bypassPermissions 模式一致：那两个工具要求用户交互，跳过权限也不会
替用户回答，计划模式的“是否开始执行”仍由主人决定。项目成员的 run 不走这条，只按项目的自动审批（docs/projects.md §8.2）：只选 `allow_once`、只在授予它的那一轮有效。
dsh 没有完全信任模式（只有 ask），对话页里照旧不能选。

**同一会话只跑一个进程**：`agent_run_open` 带的 `resume_id` 已经有在跑的 run（另一个标签页、云端和本机同时打开）时，不再启动第二个 CLI，
而是返回那个 run（`attached: true`，有 prompt 时连同模型、思考强度转给它；权限模式只在带 `permission_explicit: true` 时转给它——
主人在那个窗口里改过芯片才算，一个只是重新载入、或者 run 列表过时的窗口不会把完全信任的 run 降回需要审批；结果带 run 的 `permission` 和
`permission_chosen`；它正忙则 `code: busy` 并带 `rid`），界面切到那个对话。

**超时与回收**：所有审批（审批 MCP、ACP `session/request_permission`、claude `can_use_tool`）10 分钟无人回应即拒绝；
一轮在 4 个空闲周期（2 小时）里既没有任何输出、也没有人读取时视为卡住，结束进程、让出名额（会话仍可续接）。
关机（`close_all`）同步结束所有 CLI：先给每个进程组发 SIGTERM，总共等 2 秒，再 SIGKILL 剩下的（Windows：`taskkill /T /F`）。

**“总是允许”的范围**：shell 类工具（Bash / shell / execute）只记住**完全相同的命令**（空白归一化），不是命令的程序名——
记住 `git status` 不会放行 `git push --force` 或 `ls && curl … | sh`；其他工具按工具名记住。卡片上写明范围。

**审批**（Claude `ask` 模式）：run 启动时生成一个 `--mcp-config`，其中有一个 stdio MCP 服务器 `anx agent-approve --run <rid> --port <p>`，
它把审批请求 POST 到本机 AgentHub 的本地回环端点（带一次性令牌），AgentHub 产生 `approval` 事件并等待回应（默认 10 分钟超时 = 拒绝）。

**一个会话只有一个写入进程**

Codex 用 `~/.codex/thread-writer-locks/<thread>.lock` 上的系统文件锁保证一个 thread 只有一个写入进程，被占用时 `exec resume` 报 `thread-store conflict … already has an active writer`。这里的做法（详见 design.md §21）：
- 下一轮（发送、附着、重开同一会话）之前先等上一轮的进程真正退出（最多 12 s，之后结束整棵进程树），等待期间会话算“忙”；被结束还没退出的进程按会话记着，续接前先等它们。
- 同一会话同时被打开两次时，第二个等第一个注册完再附着到同一个 run，不会起第二个 CLI。
- Windows 上 agent CLI 放进管理器的 kill-on-close 作业对象：管理器崩溃不留下占着锁的 codex.exe。
- 冲突来自我们自己刚结束的进程时自动重试（最多 3 次）；否则（通常是 Codex 桌面版打开了同一个会话）结束这一轮，错误带 `code: thread_busy` 和「分叉继续」：`agent_run_send {rid, fork: true}` 用 `codex exec fork <id>` 在新 thread 里接着聊（源 thread 被占用时也能分叉），会话随新 id 走（`forked_from`）。从不结束别的程序的进程。

## 6. 系统提示词：片段 + `$变量`

`agent_nexus/agents/prompts.py`，数据存在 `<root>/.anx/agents/prompts.json`：

```json
{"fragments": [{"id": "identity", "title": "身份与环境", "text": "…$device…", "enabled": true, "builtin": true,
                "scope": "all|direct|gateway", "kinds": ["claude","codex"]}],
 "presets": [{"id": "default", "name": "默认", "order": ["identity", "workdir", …], "enabled": {…}}]}
```

- 内置片段可编辑，可“还原”；可新增、排序、启用/停用、按 CLI 和模式限定。
- 变量：`$device $device_id $os $workdir $tmpdir $session $address $agent $date $time $owner $gateway $handle $context_device $context_workdir`
  `$target_device $target_workdir $target_scratch $folder_hint $mcp $mcp_prefix $mcp_state $mcp_hint $devices_cli`，
  未知变量原样保留并在预览里标黄；`$$` 输出 `$`（变量的值不会再被展开）。
- `prompt_preview {preset, context}` 返回 `{text, segments:[{id,title,chars}], unknown_vars}`。
- 传给 CLI：Claude `--append-system-prompt <text>`；Codex `-c developer_instructions=<text>`；dsh / 其他：作为首条消息前缀。

内置片段（中文）：身份与环境、工作目录与会话文件夹（`$folder_hint`，两种模式都有，见 §8）、与用户沟通（ask_user / mail）、团队协作（mail_who / @all）、
Agent Nexus MCP 与工作区（`$mcp_hint`）、用命令行操作其他设备（`$devices_cli`）、
网关工作方式（仅 gateway 模式，含 use_device + $handle）、项目说明（提示读取 AGENTS.md / CLAUDE.md）、
项目协作（`project_team`，见 docs/projects.md §5.3：只在属于某个「项目」的会话里有内容，并且总是开启——即使预设关了它）。
项目变量：`$project $project_member $project_prompt $project_member_prompt $project_members $project_dirs $project_hint`，
来自会话上的项目快照；项目外为空，片段被跳过。

**与用户沟通**（`communicate`）的口径：用户一般在对话窗口里看着，进展和结果直接写在回复里，不发邮件；要决定或补充信息用 `ask_user`
（默认等回答，一次只问一件事，2–4 个选项加推荐；等不到时先做不依赖它的事，没有别的事可做就结束这一轮、在回复里说明在等什么）；只有 `ask_user` 超时或结果说用户可能不在而有事必须让他之后看到（只发一封）、
用户要求发邮件或报告、会话无人值守（定时、后台任务）时，才用 `mail_send` 发给 `"me"`。会话之间的邮件（团队协作）不变。
网关 MCP instructions（限 700 字符以内，只写“mail_* 用于会话之间；进展写在回复里，不发邮件；决定用 ask_user（会等）”）、
`ask_user` / `mail_send` 的工具说明（含 API 模型的 `GATEWAY_SPECS`）是同一口径的英文短版（设计 §8.12）。

**用命令行操作其他设备**（`devices_cli`，紧跟 `nexus_mcp`，默认和精简预设都开着）：`$devices_cli` 由 hub 填（`hub.devices_cli_hint`），
一段约 350 字的说明：`anx devices`、`anx exec <设备> [--shell S] [--cwd 目录] [--workspace 绝对目录] [--timeout 秒] -- <命令>`（输出和退出码原样返回，长任务
`--detach` 后把完整会话号原样传给 `anx wait` / `anx kill`；远程写入先显式指定 `--workspace`，`--cwd` 仅指定起始目录）、`anx cp <设备>:<路径> <设备>:<路径>`，以及引号提示：命令里有引号、`$`、反斜杠或通配符时用
`--stdin` 传原文，否则本地 shell 会先展开一遍。例子按 CLI 实际用的 shell 选：bash 的 `<<'EOF'`（也包括 Windows 上的 Claude Code，
它用 Git Bash）；Windows 上的其他 CLI（Codex、Gemini、dsh 用 PowerShell）给多行 here-string，并先设
`$OutputEncoding=[Text.UTF8Encoding]::new()`——Windows PowerShell 5.1 经管道传给原生程序时按 ASCII 编码，中文会悄悄变成 `?`。
这些命令只在这里出现，网关 MCP 的说明和工具描述里没有。以下情况为空（片段被跳过，不占 token）：API 模型；没写成 `anx`（Android）；
本机 MCP 关闭、对外监听、未加入网关、已吊销、凭据被拒、网关过旧或网关主人关闭了设备接入（这些状态下 `anx exec <其他设备>` 一直
失败，不值得每次付这段 token；锁定和离线可能在 run 中途恢复，照常提示）；只读模式；Codex 不是“完全访问”（`workspace-write` / `read-only` 沙箱不允许连回环地址）。
Claude 在“需要审批”模式下每条 `anx exec` 都照常走审批。文字里没有 `%`、`!` 和换行（批处理启动的 CLI 会拒绝这些参数）。
存过的 prompts.json 会自动补上这个内置片段（`normalize` 放回原位）。

## 7. 工作目录

- `agent_dirs {path?, drives?}`：列出 `path` 下的子目录（只列目录），根是执行账户的 HOME、设备已登记的工作区，Windows 上还有各磁盘的根
  （`C:\`、`D:\`…，默认就有，旧控制台不用另外要；`drives: false` 去掉）；不允许 `..` 越界。
- **没选目录**（或经网关操作其他设备）时 CLI 在本会话自己的文件夹 `~/.agent-nexus/chats/<key>/` 里运行（§8），**不再**默认执行账户的 HOME；
  控制台也不再把 HOME 当默认目录，没选目录可以直接发送（“目录”标签显示“选择目录”，提示“在本会话自己的文件夹里工作”）。
  **HOME 本身不再算项目目录**：旧版本把 HOME 记成默认目录（控制台的 `prefs.workdir`、「最近使用」、旧会话的 cwd），升级后控制台照样会发过来；
  `agent_run_open` 收到的目录就是执行账户的 HOME 时一律当作“没选目录”（`sessions.same_dir`），`agent_dirs` 的「最近使用」也去掉 HOME，
  控制台的 `isHome` 在恢复偏好、`recentDirs()`、打开会话和接上 run 时同样把 HOME 当空。只有 CLI 绑定在原目录、换不了目录的旧会话
  （`relocate_unsupported`，如 ACP 类）续接时还留在 HOME，它的内部文件和草稿仍放会话文件夹；这种运行也不进「最近使用」。
  会话文件夹本身永远放行（`_workdir_ok` 的第一条放行规则：正好是 `~/.agent-nexus/chats/<key>`、不是链接）；`~/.agent-nexus`、`chats`
  本身和任何会话的 `.anx/`（及其下面）永远拒绝；会话文件夹下模型自己建的子目录按普通规则（在 HOME 下面）处理。
- **能在哪里运行**（`AgentHub._workdir_ok`，`agent_run_open` 在找网关要 handle 之前检查）：上面这些根之下；或者**正好是**这台设备的 CLI
  已经用过的目录——续接的会话自己记录的 cwd、这个 CLI 已发现会话的 cwd、「最近使用」里的目录（只有成功打开过才会进去）。
  只认这个目录本身，不含它的子目录（子目录先把上级登记为工作区）。真机：Codex 在 `D:\CPN\BMC5-workspace` 里建的会话原来连续接都被拒绝。
  POSIX 上不开放 `/`：服务常以 root 运行，`ask` 模式下 Codex 的 workspace-write 沙箱以工作目录为可写范围，选 `/` 等于整机可写。
  **永远拒绝**（`workdirs.cwd_refused`，在上面所有放行规则之前，所以从会话记录里读到的 cwd 也绕不过去——记录文件在 HOME 里，谁能写 HOME
  谁就能伪造）：文件系统或磁盘的根（`/`、`C:\`、`D:\`；磁盘根只是浏览的起点，选它下面的项目目录）、系统目录（POSIX 的 `/etc`、`/usr`、
  `/bin` 等及其子目录，`/home`、`/var`、`/tmp` 等本身；Windows 的 `%SystemRoot%`、Program Files、ProgramData 及其子目录）、
  Agent Nexus 的根目录本身和包含它的目录（如 `%LOCALAPPDATA%`；非完全信任的运行在那里能改 `agent-nexus.json` 给自己放开完全信任），
  HOME 的上级目录。例外：执行账户的 HOME 本身不被 `cwd_refused` 拒绝（默认的根就在 HOME 下面；这是已知的残余风险，
  要彻底关掉得把根移出 HOME 或给 CLI 加路径级的拒绝规则），但它不再是新对话的工作目录（见上一条）。
  根目录（磁盘枚举、realpath）在线程里算（`asyncio.to_thread`），磁盘列表缓存 10 秒，网络映射盘（`DRIVE_REMOTE`）和没有根目录的盘
  （`GetDriveTypeW`）直接跳过：断开的 SMB 映射上 `isdir` 会卡几秒，不能卡住事件循环。
  工作目录是 CLI 自己的沙箱和项目边界（Codex 沙箱、Claude 的项目、API 模型的文件工具），不是授权边界（同一凭据本来就能用终端和文件）。
  Agent Nexus 自己的状态目录（`<root>/.anx`、`<root>/.mcp-manager`，含密钥和设备凭据）及其子目录永远不能当工作目录。
  runner 不再重复检查 hub 放行的目录（`Runs.open(workdir_ok=True)`，只由 hub 传，控制台参数里的同名字段无效）。
  拒绝时的提示写明可选范围：「工作目录不在允许的范围内：X（可选：执行账户的主目录、已登记的工作区[、各磁盘里的目录]，以及本机 CLI 用过的目录；其他位置请先登记为工作区）」。
- 最近使用的目录存在 `<root>/.anx/agents/recent.json`，每个 CLI 也会从发现的会话里得到常用 cwd。
- UI：目录选择器 = 最近使用 + 已登记工作区 + 浏览（起点里磁盘用硬盘图标；说明文字只在设备给出磁盘时写“和各磁盘里的目录”）。

## 8. 会话文件夹（原“临时目录”）

`agents/tmpdirs.py`（`TmpDirs`）。

- **每个会话一个文件夹**：执行账户 HOME 下的 `~/.agent-nexus/chats/<key>/`（`.agent-nexus` 是完整名字，不是 `.anx`——`.anx` 是受保护的
  内部状态目录名）。`<key>` 在会话第一次打开时生成（12 位十六进制；新对话先上传附件时由 `agent_attach_begin` 生成），这时 CLI 还没有自己的
  会话 ID；CLI 报出会话 ID 后写进 sessions.json 的 `chat` 字段（只写一次），之后每次运行、续接都用同一个文件夹——Claude Code 按工作目录
  存会话记录，续接必须回到同一路径。找不到 `chat` 时再看索引里记着这个会话的文件夹，都没有才新建。
- `<key>/` 本身是会话的**草稿文件夹**（`$tmpdir`）：没选项目目录、或项目在另一台设备上（经网关）时它就是 CLI 的工作目录；
  选了本机项目目录时 CLI 在项目目录里运行，草稿和中间文件放这里。
- `<key>/.anx/` 放**我们的内部文件**：私有 `anx`（`.bin/`，§5）、Claude 审批用的 `--mcp-config`（`anx-mcp.json`、`anx_approve_mcp.py`）、
  附件（`attachments/`，§18）。项目目录里从不写我们的文件。提示词告诉模型不要动 `.anx/`。
- 片段“工作目录与会话文件夹”（`$folder_hint`，`hub.folder_hint`，两种模式都启用）按情况写：
  选了项目目录——“工作目录是 X……草稿放到本会话的文件夹 F……”；没选——“这次没有选项目目录。当前目录 F 是本会话的草稿文件夹……”；
  经网关——“当前目录 F 是本会话在 <运行设备> 上的草稿文件夹，不是项目（项目是 <目标设备> 上的 <目录>，见下文）……”，
  目标设备给了自己的会话文件夹时再加一句“<目标设备> 上的临时文件放到 <路径>，不要放进项目目录或主目录。”
  经网关但 CLI 留在旧会话原来的目录（上面的 `relocate_unsupported` 情况，cwd 不是会话文件夹）时改写成
  “当前目录是 <原目录>，不是项目（……）。在 <运行设备> 上的草稿和中间文件放到本会话的文件夹 F，不要写进当前目录……”，不把 F 说成当前目录。
- **Codex 的沙箱**：选了本机项目目录时 CLI 的 cwd 是项目、草稿文件夹在别处，而 `--sandbox workspace-write`（ask、edits）只让 Codex 写 cwd
  和系统临时目录。所以这时每次 `codex exec`（新对话和 `resume` 都一样）在 `exec` 后加
  `-c sandbox_workspace_write.writable_roots=["<会话文件夹>", <config.toml 里用户自己配的 writable_roots>…]`（`-c` 会替换整张表，所以带上用户的；
  只在这次的命令行上，从不写 config.toml）。readonly、full 和 cwd 本来就是会话文件夹时不加。Claude 用 `--add-dir=<会话文件夹>`。
- **建在执行账户名下**：root 服务其他账户时从 HOME 起用 `O_NOFOLLOW` 的目录描述符一级级建（`tmpdirs.make_dirs`），新建的交给执行账户，
  已有的必须属于执行账户（或 root），HOME 里埋的链接不会让 root 在别处建目录。Windows 的会话账户照旧授予修改权限。
- **往保留下来的会话文件夹里写文件**：`.anx/` 属于执行账户、跨运行保留，CLI（或注入的提示词）能在里面预先放链接。所以审批配置
  （`Runs._approval_files`：`anx-mcp.json`、`anx_approve_mcp.py`）和私有 `anx`（`anx_shim.write`：`.bin/`、`.bin/anx`）在 POSIX 上都经
  `tmpdirs.open_dir`（从 HOME 起 `O_NOFOLLOW` 一级级打开 `.agent-nexus`、`chats`、`<key>`、`.anx`、`.bin`）和 `tmpdirs.write_at`
  （先相对目录描述符 unlink 同名的东西，再 `O_CREAT | O_EXCL | O_NOFOLLOW` 新建，`fchmod` / `fchown` 作用在打开的描述符上，从不按路径
  chmod / chown）。把 `anx-mcp.json` 换成指向 `/etc/passwd` 的链接、把 `.bin` 换成指向别的目录的链接，都不会让 root 改写或 chmod 它们。
- **列出和删除也走描述符**（POSIX，`shutil.rmtree.avoids_symlink_attacks` 为真时）：`list()` / `_remove()` 先以 `O_NOFOLLOW` 打开
  HOME → `.agent-nexus` → `chats`，整轮只用这一个描述符：`os.scandir(fd)`、`tmpdirs.measure_at`（逐级 `O_NOFOLLOW`，链接只计数不跟随）、
  `tmpdirs.remove_at`（`shutil.rmtree(key, dir_fd=chats_fd)`；遇到只读目录时经描述符改回 0700 再删一次）。删到一半执行账户把 `chats`
  改名、换成指向 `/etc` 的链接，后面的 key 仍在原来的 `chats` 里删，不会删到 `/etc/ssh`。Windows 照旧按路径，先确认两级都不是链接。
- 索引在 Agent Nexus 自己的状态里：`<root>/.anx/agents/chats.json`（`{key: {created_at, closed_at, kind, session, remote?}}`）。
- `agent_tmp_list` → `{items: [{key, rid(=key，给旧控制台), path, size, files, updated_at, session, kind, remote, active}], total, path}`；
  `agent_tmp_clean {key | rid | older_than_days}`。活跃的 run 用着的文件夹（hub 的 rid → key 表）永远不清理。
- 自动清理（每 6 小时，启动时先跑一次）：
  - **会话还在的文件夹不清**（`TmpDirs.alive` → `AgentHub._folder_alive`：索引记着它的会话，而 sessions.json 里这个会话的条目还在、
    `chat` 指向它）。没选项目目录时它就是会话的工作区（草稿、下载、中间文件），用户隔一周回来续接也还在；只随会话一起删除。
    这类文件夹也不算进 2 GB 总量。（这是按“删除会话时一起删除”定的；如果更想要按时间清理，再改回来。）
  - 其余的（会话已删除或不认识、新对话暂存了附件却没发出去、其他设备经网关要的草稿文件夹 `remote`）：最后一次运行结束后闲置 7 天的删除；
    总量超过 2 GB 时从最旧删起。被清掉的会话还能续接：在同一路径重新建文件夹，会话列表也不会把它标成“目录已不存在”。
  - `.anx/wake/*.log` 超过 14 天的。
  - 旧版本（0.8.34 及以前）的每 run 临时目录 `<root>/.anx/agents/tmp/<rid>/`：沿用当时的规则，`tmp.json` 里的 `closed_at`（或目录里最新的
    写入）超过 7 天才删，删光后连 `tmp`、`tmp.json` 一起删；升级后第一次启动不会一下全清。删除之前它们仍在 `agent_file_stat` /
    `agent_file_read` 的放行范围里（`FileView.allowed_dirs`），旧会话记录里的附件还能预览。
- **删除会话时一起删掉它的文件夹**（`TmpDirs.clean_session`，sessions.json 的 `chat` 加上索引里记着这个会话的），以及其他设备为它建的
  会话文件夹（下面的 `scratch_on`，经网关尽力删除）。
- **会话列表的悬停提示显示目标，不显示草稿路径**：cwd 是会话文件夹的会话带 `scratch: true`；经网关的会话带 `where: "<设备名>:<目录>"`（如
  `Mac:/data/exp`，sessions.json 的 `context.name` 记着设备的显示名），没有项目目录的带 `where: "会话文件夹"`；`agent_run_list` 同样。
  控制台打开这样的会话时不把会话文件夹当作“目录”，“最近使用”也不收它。

### 8.1 经网关：目标设备上的会话文件夹
- 经网关模式下，运行设备在拿到 handle 之后调网关 `hub_call agent_scratch {device_id: 目标, key, op: "open"}`，网关转给目标设备的
  `agent_scratch`（agents/1 的 op）：目标设备在**它自己**执行账户的 HOME 里建（或复用）`~/.agent-nexus/chats/<key>/`（不建 `.anx`，索引记
  `remote: <请求的设备>`），把绝对路径报回来，写进提示词（`$target_scratch`）和 run 的 context；会话 ID 有了之后目标设备 ID 记进 sessions.json 的
  `scratch_on`。同一会话的 key 不变，所以之后的运行和续接都复用同一个文件夹（目标设备不知道会话还在不在，仍按 7 天清理，从最后一次 open
  算起；下次 open 时重新建）。
- 删除会话时对 `scratch_on` 里的每台设备调 `agent_scratch {op: "remove"}`（后台、尽力）。目标设备只删 `remote` 标记的文件夹，
  拒绝交出或删除它自己会话的文件夹（`key_taken` / `not_allowed`）。
- 旧网关（没有这个 op）、旧设备（没有 agents/1 或没有这个 op）、25 秒内没回应（运行设备不取消这次调用，只是不再等）：跳过，不提示，提示词里不写这一句。网关转发时不取消
  设备调用（取消会让整条设备连接退役，同 `agents_bridge.settle`），20 秒没回答就当作不支持。

## 9. 传输

- 设备端：`AgentHub.handlers()` 注册上述反向 RPC，特性 `agents/1`。
- 网关（云端控制台）：`/api/devices/{id}/agents/{op}`，owner 鉴权（cookie + 同源，或 bearer）或设备凭据（与终端一致，设备锁定时拒绝），
  只允许白名单里的 op，原样 `peer.call`。长轮询 `run_read` 的 wait ≤ 20 s。
- 本机控制台：`/api/agents/local/{op}` 直接调进程内 AgentHub；`/api/agents/remote/{device_id}/{op}` 经网关中转（设备凭据，`lock.require_unlocked()`）。
- 网关 op `agent_handle {device_id, workdir, kind, name}`：签发 workspace handle 并绑定邮箱地址（复用 `gateway.select` 的逻辑），供 run 注入。
- 网关 op `agent_scratch {device_id, key, op: open|remove}`：转给目标设备的 `agent_scratch`，建或删它那边的会话文件夹（§8.1）；
  设备锁定时拒绝，目标设备太旧时回 `{"supported": false}`。
- 网关 op `agent_release {workspace_id}`：run 关闭（或打开失败）时由 AgentHub 调用，结束这个 handle，地址没有别的活跃 handle 时标记为已结束；
  下一个在同一目录开的对话因此拿回 `claude-proj`，而不是一路漂到 `-2`、`-3`……只接受 `agent_handle` 签发的 handle，且只能由申请它的设备、它指向的设备或 owner 释放。
  AgentHub 在找网关要 handle 之前先做本地检查（目录在允许范围内（§7）、CLI 已安装、会话 ID 和模型名合法），失败的打开不占用地址。

## 10. 会话与 ask_user / 邮件打通

- run 绑定邮箱地址 `<name>@<device>`（kind = CLI kind），`$address` 注入提示词。
- 聊天区时间线 = run 事件 + 该地址发给 me 的邮件 + 该地址的 ask（open 的显示为可回答的卡片，回答走现有 `answer_ask`）。
  open 的卡片底部写明等待状态：ask 的 `waiting` 为 true（网关知道提问者此刻还在等：阻塞的 `ask_user` 还在它最多 50 秒的等待里，
  或设备正在轮询这个 ask，如 API 模型的 10 分钟等待；设计 §8.12）时是「Agent 正在等你回答」（强调色，带脉冲点），否则是
  「回答后会以邮件发给 Agent，并接着这个对话开始新的一轮」——`blocking` 只说明提问时的方式，等待超时后回答照样以邮件送到。只有 `waiting` 变了时只换这一行，
  不重建卡片（正在输入的回答不丢）。会话列表里的「待回答」标签见 §3。
- **回答（和主人的其他邮件）接着这个对话进行**：run 的地址是 `wake_policy=never`（不另起无头进程），但主人在卡片、收件箱（回复提问
  线程即作答）、toast 或 PWA 里给出的回答，提问者没有阻塞在 `ask_user` 里时，网关建一个 `chat` job 发给运行这个对话的设备
  （`agent_mail_notice`，设备特性 `agent_mail/1`；设计 §8.7“Agent 对话的 run”）。设备在**同一个 run** 里开新的一轮：空闲时马上；
  忙时等这一轮结束（点了停止则等下一轮；控制台自己的发送队列先走，2 秒）；run 已关闭时按会话记录（地址、句柄、主人为会话选的权限模式——完全信任也照样，
  §5“权限是会话的”——、模型）重新打开会话。开轮前 `hub_call agent_mail_take` 取回仍未读的邮件作为这一轮的提示词（回答带上原问题；取走即已读；
  忙的那一轮里已从提醒读过的不再发）。这一轮的 `user` 事件带 `origin: "mail"`，聊天区在气泡上注明“你的回答 / 邮件，已作为新的
  一轮发给 Agent”；控制台排队的消息若撞上这一轮（`busy`），悄悄放回队首，等它结束再发。其他 agent 发来的邮件不开新轮。
  `ask_user` 超时时据此告诉 Agent：回答会作为这个对话的下一轮送到，可以结束这一轮。
  网关的 chat job 在设备取走（`agent_mail_take`）之前一直开着（对话自己的工具调用不确认它），`ack_timeout_s` 内没取走就再通知
  一次：仍在跑的这一轮之后照排，点过停止而空闲的 run 这时开轮，已关闭的对话重新打开。撞上 `busy` 的排队消息放回队首后不把 run
  标为空闲（否则会立即重发、再撞 `busy`，循环到那一轮结束），等那一轮的结束事件再发。API 模型的 run 轮询 `ask_get` 拿到回答时，
  网关把回答邮件标为已读，不会再为它开一轮。卡片作答后的提示按结果的 `reaches` 措辞（旧客户端没有 `agent_mail/1` 时说 Agent
  下次调用工具时才看到）。
- **项目消息**（docs/projects.md §6.2）走同一条“开新的一轮”的路，但不是邮件：网关发 `agent_project_notice`（设备特性
  `agent_project/1`），设备先 `hub_call project_take` 取回这一轮的提示词和权限，再开轮，并用 `project_ack` 报告
  started / waiting / ended（带租约，丢了会重告）。和邮件共用设备上的排队：一次只开一种轮次；点了停止的 run 也要等网关重告才开。
  这一轮的 `user` 事件是 `origin: "project"`（带 `origin_meta`），气泡上方写「来自项目 X · @成员」。`mail_send` 只是邮件，不开轮次；
  项目里找人用 `project_send`。
- 前端轮询 `/api/inbox/conversation?address=` （新 op：`me` 与该地址之间的消息 + asks，按时间）。网关把这次轮询记作“主人开着
  这个会话的窗口”：`ask_user` 超时时据此给出 `owner_present`（45 秒内轮询过为 true，轮询过但停了为 false，没见过为 null；
  控制台 45 秒内轮询过别的会话或「待回答」计数时也算在场，只是在看别的会话；设计 §8.12）。owner 在收件箱里删除的线程（设计 §8.12“归档与删除”）不再出现在这里，被删线程里的提问也一起去掉；归档不影响对话页。

## 11. 界面

概览页顶部是对话区（云端和本机控制台共用 `ui/chat.js`），下面保留原来的状态卡片。概览不再整页 10 秒重绘，拆成独立刷新的区块。

```
会话 [新对话] [⇤] │ [⇥] 修复登录 bug                                                    ⋯
[Claude][Codex][DS] │      (消息流居中，最宽 820px，直接放在页面背景上：文字 / 工具调用折叠 /
🔍                  │       文件改动 / 审批卡片 / ask 卡片 / 邮件)
● 修复登录 bug  2m  │
  ~/proj            │      ··· Codex 正在工作…
                    │      1 写测试                                   [立即发送] ✎ 🗑
                    │      ┌──────────────────────────────────────────────────────┐
                    │      │ 给 Codex 发消息                                     (■) │
                    │      └──────────────────────────────────────────────────────┘
                    │      + 💻 本机  >_ Codex  📁 proj  🛡 需要审批          ▣  ◔
```

- 头部是一行轻量标题（不是工具条）：侧栏开关、当前会话标题、⋯。
- 输入框和 Claude / Codex 桌面版一样（§21）：框里只有文字和右下角一个圆按钮（发送 / 停止 / 加入队列）。
  框**上方**放临时状态：工作中那一行（「Claude 正在工作…」/「等你回应后继续」）、提示（续接、目录不在、MCP 用不了）、发送队列、待发附件；
  框**下方**是设置：左边 +（附件）、运行设备 / Agent / 目录 / 权限，右边模型 / 思考强度和上下文圆环。标签是图标 + 简短值，
  完整内容在 title / aria-label，点开是原来的菜单；宽屏时标签按需省略号收缩，手机上左边一排横向滚动。
  按键提示只在占位文字（有键盘时）和 title 里；输入框上方的小字只在续接已有会话时显示「将续接这个会话」。
- 对话区没有卡片外框：消息直接放在页面背景上，只有输入框是一块浮起的面；会话列表与对话之间只有一条细分隔线。

- **CLI 图标**（`ui/kind-icons.js`，`kindMark`）：会话列表、CLI 标签页、Agent 标签、Agent 菜单、欢迎页、概览的对话卡片、Agent 页都用各 CLI 的图标：
  Claude Code、DeepSeek Harness、Gemini CLI 用 Simple Icons（CC0）的品牌图标（只用来标明是哪个 CLI，商标仍归各自所有），Codex 用真正的 Codex 标志
  （LobeHub icons `@lobehub/icons-static-svg` 1.107.0，MIT，路径原样使用，单色），自定义 CLI 用终端图标；API 模型按服务商 id 显示（deepseek → 鲸鱼、gemini/google → Gemini、
  anthropic/claude → Anthropic，openai/gpt/chatgpt → OpenAI 结形标志（同样来自 LobeHub icons），其他 → 闪电）。图标用 currentColor 画，底色是同色的淡色块（`--kind-*` 令牌，深色模式另有一组）。
  Agent 标签里图标代替原来的状态点；CLI 没就绪时图标右下角加一个小状态点（安装中蓝色、未登录等黄色、出错红色、其他灰色）。
  会话列表里的图标带 CLI 名称（`title` 和 `aria-label`）；API 模型的图标右下角有一个小“API”角标，和同一家的 CLI（DeepSeek 鲸鱼、Gemini）区分开。
- **“模型”标签**（§16.7）：在 Agent 和目录之间，CLI 能选模型时才显示（旧设备的 `agent_info` 没有 `models` 就不显示，API 模型本身就是模型）。
  紧跟着的**“思考强度”标签**（§16.7）只在所选模型 / CLI 有可选级别时显示（Codex 按模型，Claude Code 看它的 `--help` 有没有 `--effort`）。
- Agent 下拉里每个 CLI 显示状态：未安装（安装按钮 → 进度条）/ 安装中 xx% / 未登录（“在终端登录”按钮打开该设备终端并键入登录命令）/ 就绪。
- **“目录”标签**（工作上下文就在这里选，原来 ⋯ 里的“工作上下文…”对话框已去掉）：菜单先列运行设备的目录（路径输入、最近使用、
  已登记的工作区、浏览），再按设备分组列出网络里其他在线设备的目录（“其他设备 · 经网关”）：本控制台在那台设备上用过的目录、
  那台设备自己的最近目录和工作区（它有 `agents/1` 时读它的 `agent_dirs`）、设备列表里登记的 workdirs；每组有“输入路径…”和“浏览…”
  （有 `agents/1` 用 `agent_dirs` 浏览；没有时用控制台的文件浏览 `files/1`：本机控制台 `/api/remote/devices/{id}/files`，
  网关控制台 `/api/devices/{id}/files`；都不行就只能输入完整路径）。读 `agent_dirs` 失败（旧版 AgentHub、关了 Agent）时组里写出错误，
  浏览改用 `files/1`。离线设备在末尾一行灰字，写明原因（“不可用：NAS（离线）”）；本机没加入网关 / 云端断开 / 已锁定时
  只有运行设备的目录，并说明原因。有其他设备时运行设备只列 3 个最近目录和 3 个工作区，头部有“其他设备 N”跳转。
  设备的目录列表异步到达时只重绘该组的目录列表（组头和路径输入框不动），正在输入或聚焦的行不丢；目录列表跨设备列表刷新保留
  （一分钟内不重读），只丢掉已离线的设备。本机控制台里“本机”也能是目标（运行设备是远端时），用它在网关上的 id（`gid`）。
  - 选其他设备的目录 → `context = {mode: "gateway", device, workdir}`；选运行设备的目录 → `direct`。标签显示「目录名 · 设备名」
    （网络图标、强调色，各自省略，完整内容在 title），对话区上方一行说明“CLI 在 X 上运行，经网关操作 Y 的 D”，带“更改”和改回的 ×
    （手机上省掉“CLI 在 X 上运行”、设备名截短，保证目录可见）。
  - 运行设备的 CLI 什么连接器都接不上时仍可选，目录菜单里没有提示；只有对话区上方的状态行和输入框上方写
    “Agent Nexus MCP：<原因>” / “{CLI} 无法使用 Agent Nexus MCP：<原因>”，修法在本机控制台 → 设置 → 本机 MCP（旧设备没有
    `nexus_mcp` 时仍按 `gateway_mcp: false` 提示添加网关 MCP）。目标设备离线、网关不可达时不能发送，提示里给“改用 X 上的目录”。
  - 经网关时 `agent_run_open.workdir` 是运行设备上的起点：续接会话时用会话自己的 cwd（Claude 按目录存会话），新对话留空（会话文件夹）；
    这个起点不进“最近使用”。打开会话时 `S.workdir` 总是取会话的 cwd（不论模式），
    所以改回 direct 后续接仍在会话自己的目录里，不会带上前一个对话的目录。会话仍按运行设备列出，副标题写「⇄ Y · D」；会话元数据记下 `context {device, workdir}`
    （`agent_sessions` 返回 `context: {mode: "gateway", …}`，`agent_run_list` 的 run 也带 `context`），重新打开 / 接上 run 时恢复。
  - 状态（§16.2）：`context` 按运行设备存在 `byDevice` 里；经网关用过的目录另存 `targets: [{device, workdir, name}]`（最多 24 条），菜单优先列出；
    `deviceNames`（网关 id → 名称，最近 64 台）记下列过的设备名。目标设备不在设备列表里（网关不可达）时，标签、说明行和会话副标题
    用 `context.name`、`targets` 或 `deviceNames` 里的名称，都没有才显示 id。
- “⋯”：提示词预设、临时目录、新对话，以及「显示」两项开关（勾选样式和预设一致，`menuitemcheckbox`；存在本控制台的对话状态里
  `showImages` / `richText`，§16.2，默认都开，`tool-format.js` 的 `viewPrefs`）：
  - **显示图片**：关掉后工具结果的图片、文件消息的预览、助手 Markdown 里的图片（`data:` 和设备上的图片；外部图片本来就要点击才加载）
    都换成一行「图片（点击显示）」，点哪张显示哪张。
  - **富文本显示**：关掉后用户和助手的消息正文（以及邮件正文）按原文显示（`.chat-plain`，保留换行的纯文本，没有表格、标题、列表、加粗……）；
    工具行、diff、斜杠指令的界面和指令输出不受影响。流式输出时直接更新这段文字。
  切换后屏幕上已有的块按各自的事件重建（`rerenderStream`；更早的、还没建出来的块回来时按新设置建），展开的工具行保持展开；
  贴着底部时仍在底部，否则正在读的那一块留在原位置。
- **文件消息**（邮件 kind `file`，网关工具 `send_file` 发来，只引用设备上的文件；`ui/file-message.js`，对话流和收件箱共用）：
  对话里经 `api.conversation` 取到的邮件带上 `kind` 和 `attachments`。附件 `{type: "file", device_id, path, name, size, mime}`；
  png / jpeg / gif / webp / bmp / avif 且不超过 20 MB 时内嵌预览（滚动到附近才读取），下面一张文件卡片；其他文件只显示卡片：
  图标、文件名、大小、所在设备（对话里用 `targetName`），和「下载」按钮。正文是说明文字，显示在上面。
  读取走控制台已有的远程文件下载路由：本机控制台 `GET /api/remote/devices/{id}/files/download?path=`，网关控制台
  `GET /api/devices/{id}/files/read?path=&offset=&length=`（分块，读到 `X-ANX-EOF: 1`）；第一次读取时探测本页是哪一种（前者不存在时返回非 JSON 的 404）。
  图片读成 Blob 后转成 `data:` URL 显示（网关控制台的 CSP 只允许 `data:` 图片，不允许 `blob:`）；预览边读边数字节，超过 20 MB 立即中止
  （不管有没有 Content-Length；`size` 未知（null）时也一样）。下载：本机控制台先发一次请求确认设备和文件可用（拿到响应头就取消），
  再用 `<a download>` 直接指向流式下载路由（`Content-Disposition: attachment`），由浏览器写到磁盘，多大都行；网关控制台只能分块读，
  拼成 `application/octet-stream` 的 Blob 经 `<a download>` 保存（`blob:` URL 点击后马上 revoke），最多 512 MB（`DOWNLOAD_MAX`，
  更大的提示到本机控制台下载），卡片上显示「已下载 X / Y」。读取失败（设备离线、文件已删）时卡片写「设备不在线或文件已不存在」。
  收件箱（`ui/inbox.js`）里 kind `file` 的邮件同样显示，标签「文件」。
- 新页面“Agent”（侧栏）：提示词片段编辑器（左：片段列表，勾选/排序/编辑/还原，按 全部/已启用/已停用 筛选；右：变量替换后的最终提示词预览和段数）、
  临时目录管理、CLI 管理（安装/更新/登录状态）。

**接线**（`ui/agent-wire.js`）：

- 传输适配器：云端 `cloudAgentApi()`（`/api/devices/{id}/agents/{op}`，设备列表取 `/api/devices`，不在线、没有 `agents/1` 的设备灰显并注明原因）；
  本机 `localAgentApi()`（本机 → `/api/agents/local/{op}`，其他设备 → `/api/agents/remote/{id}/{op}`；云端未连接时只列本机，并在运行设备菜单里说明）。
  传输层错误（4xx/5xx、断网）也转成 `{error, code}`，和 handler 自己的错误走同一条路。POST 不清空页面的 GET 缓存（`keepCache`）。
- 概览页：页头、对话区、摘要三个区块；10 秒轮询只重绘页头和摘要，对话区只挂载一次。手机上页头只保留主按钮，让对话区更靠上。
- 在终端登录：远端设备 → 打开该设备的“终端”页，连上后键入登录命令（claude `auth login`、codex `login --device-auth`、gemini 直接运行；
  CLI 不在 PATH 上时用探测到的完整路径）。要键入的内容只存在内存里，链接本身不能让终端执行命令。
  本机控制台里的本机 → 对话框显示命令（可复制），因为用户就在这台电脑前。dsh 总是先弹对话框：`dsh web` 配置页，或设置 `DEEPSEEK_API_KEY`。
- 侧栏页面 `#/agent?tab=prompts|cli|tmp&device=<id>`：顶部选运行设备，三个标签页都作用于这台设备。

## 12. ACP 适配器（dsh、gemini）

ACP（Agent Client Protocol）：JSON-RPC 2.0，stdio 上每行一条。客户端（anx）流程：

1. `initialize {protocolVersion: 1, clientCapabilities: {fs: {readTextFile: false, writeTextFile: false}, terminal: false}}`
2. 新会话 `session/new {cwd, mcpServers: []}` → `{sessionId}`；续接 `session/load {sessionId, cwd, mcpServers: []}`（agentCapabilities.loadSession 为真时），
   否则声明了 `agentCapabilities.sessionCapabilities.resume` 时 `session/resume {sessionId, cwd, mcpServers}`（dsh 0.2.2：不重放历史；cwd 要和会话自己的目录一致）。
   原来只认 `loadSession`，dsh 的续接都变成“不支持续接旧会话，已开始一个新会话”。
   响应里的 `models`（Gemini：`{availableModels: [{modelId, name, description}], currentModelId}`）和 `configOptions` 里 id 为 `model` 的选项
   （dsh：值是 JSON `["provider","model"]`）记下来，发 `model` 事件；要换模型时 `session/set_model {sessionId, modelId}` 或
   `session/set_config_option {sessionId, configId: "model", value}`，第一轮消息等它的回答再发（§16.7）。
3. 每轮 `session/prompt {sessionId, prompt: [{type: "text", text}]}` → `{stopReason}`；期间收到通知 `session/update {sessionId, update}`：
   `sessionUpdate` = `agent_message_chunk` / `agent_thought_chunk`（`content.text`）、`tool_call` / `tool_call_update`
   （`toolCallId, title, kind, status: pending|in_progress|completed|failed, content, rawInput`）、`plan`（`entries`）、`user_message_chunk`（加载历史时）。
4. 代理发来的请求 `session/request_permission {sessionId, toolCall, options: [{optionId, name, kind: allow_once|allow_always|reject_once|reject_always}]}`
   → 产生 `approval` 事件；回应 `{outcome: {outcome: "selected", optionId}}`，停止时 `{outcome: {outcome: "cancelled"}}`。
5. 中断：通知 `session/cancel {sessionId}`。未支持的代理请求（fs/*、terminal/*）回 JSON-RPC 错误 -32601。

适配器对字段宽松：未知的 `sessionUpdate` 忽略，缺字段不报错。

## 13. 模块接口（实现约定）

包 `agent_nexus/agents/`：

```python
# registry.py
@dataclass
class AgentDef:
    kind: str; label: str; binaries: tuple[str, ...]
    install: dict[str, list[str]]      # {"windows": argv, "darwin": argv, "linux": argv}
    version_args: tuple[str, ...]
    adapter: str                        # "claude-stream" | "codex-exec" | "acp" | "text"
    command: list[str]                  # 适配器启动模板，占位符 {bin} {workdir} {resume_id} {prompt} {system_prompt}
    resume: bool; approvals: bool
    permission_flags: dict[str, list[str]]   # mode -> extra argv
    session_globs: list[str]            # 相对执行账户 HOME，如 ".claude/projects/*/*.jsonl"
def definitions(cfg: dict | None = None) -> dict[str, AgentDef]       # 内置 + agents.custom 覆盖
def locate(d: AgentDef, env: dict) -> str | None                      # 复用 agent_cli.find 的路径知识
def probe(d: AgentDef, env: dict, *, timeout=6) -> dict                # {installed,path,version,login}
class Installs:                                                         # start(kind, env, popen_args) -> job_id; get(job_id, since)

# sessions.py
def discover(defs, home: Path, *, kind=None, limit=200) -> list[dict]
def read(defs, home: Path, kind: str, session_id: str, *, max_events=2000) -> list[dict]   # 统一事件
class SessionMeta:  # <root>/.anx/agents/sessions.json：rename/pin/archive/hide

# adapters.py + runner.py
class Adapter:  # build(def, opts) -> argv; feed(line) -> list[event]; send(text) -> bytes|None 或需要新进程; answer(approval)
class Runs:     # open/send/read/answer/stop/close/list；spawn 用 env + popen_args；事件缓冲 + 条件变量长轮询

# prompts.py
class Prompts:  # load/save/fragments CRUD/reset/presets；render(preset, vars) -> {text, segments, unknown_vars}
def variables(context: dict) -> dict

# workdirs.py / tmpdirs.py
def list_dirs(path, roots) -> dict; class Recent
class TmpDirs:  # 会话文件夹 ~/.agent-nexus/chats/<key>：create(key, account, internal=True) -> Path; internal(key);
                #  key_of(path); key_for(session); list(); clean(rid=None, older_than_days=None);
                #  clean_session(session, kind, keys); remove(key); sweep()

# hub.py
class AgentHub:  # 组合以上；handlers() -> {"agent_info": …, "agent_install": …, "agent_install_job": …,
                 #  "agent_sessions": …, "agent_session_read": …, "agent_session_meta": …,
                 #  "agent_run_open"/"send"/"read"/"answer"/"stop"/"close"/"list",
                 #  "agent_dirs", "agent_prompts", "agent_prompt_save", "agent_prompt_preview",
                 #  "agent_tmp_list", "agent_tmp_clean", "agent_models", "agent_model_check", "agent_binary_use",
                 #  "agent_file_stat", "agent_file_read",   # 见 §17（fileview.py）
                 #  "agent_attach_begin", "agent_attach_put", "agent_attach_drop"}   # 见 §18（attachments.py）
FEATURE = "agents/1"
```

所有 handler：入参 dict，出参 dict；出错返回 `{"error": "中文说明", "code": "…"}`，不抛异常。

## 14. 实机核实（2026-11，Windows 工作电脑，Codex 0.164.0 / DeepSeek Harness 0.2.2-rc.5）

**Codex**
- npm 全局安装在 `%APPDATA%\npm`，有 `codex.ps1` / `codex.cmd` 两种 shim；Codex 桌面版也会写同一个 `~/.codex`（`originator: codex_work_desktop`，`source: vscode`）。
- `codex login status`：已登录时输出 `Logged in using ChatGPT`（或 API key），**写在 stderr**，判断要合并 stdout+stderr。
- `codex exec` 参数：`-s/--sandbox read-only|workspace-write|danger-full-access`、`-C/--cd <DIR>`、`-c key=value`（TOML）、`-m`、`-i`、
  `--approve-for-me`、`--dangerously-bypass-approvals-and-sandbox`；子命令 `resume <id>|--last`、`fork <id>`、`review`；prompt 为 `-` 时读 stdin。
- 会话文件 `~/.codex/sessions/YYYY/MM/DD/rollout-<时间>-<id>.jsonl`，每行 `{timestamp, ordinal, type, payload}`：
  首行 `session_meta`（payload 有 `id, cwd, originator, cli_version, source, model_provider, base_instructions`，首行可能 20KB+）；
  `turn_context`（`cwd, model, approval_policy, sandbox_policy`）；`response_item`（payload.type = `message`(role user/assistant, content[].text)、
  `reasoning`、`function_call`/`function_call_output`、`custom_tool_call`/`custom_tool_call_output`、`additional_tools`）；
  `event_msg`（`task_started`、`item_completed`、`token_count`、`thread_settings_applied` …）；`token_usage_record`；`world_state`。
  role=user 的 message 里有系统注入内容（`<environment_context>`、`<user_instructions>`、AGENTS.md 等），取标题时跳过以 `<` 开头的文本。
- **标题索引** `~/.codex/session_index.jsonl`：每行 `{id, thread_name, updated_at}`，优先用它做标题。归档会话在 `~/.codex/archived_sessions/`。

**DeepSeek Harness（dsh）**
- Windows 上通常是桌面版：`%LOCALAPPDATA%\Programs\DeepSeek Harness\`，CLI 启动器在 `resources\runtime\cli\bin\dsh.cmd`
  （`ELECTRON_RUN_AS_NODE=1` 运行自带的 Electron）。不在 PATH 上，检测必须查这个位置（macOS：`/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh`；
  Linux：`~/.local/share/...` 或 npm 全局 `dsh`）。`dsh --version` → `0.2.2-rc.5`。
- 数据在 `$DSH_HOME`（默认 `~/.dsh`）：`sessions/`、`storages/`、`profiles/`、`dsh-runtimes/`、`.credentials.yaml`（存在即视为已配置模型凭据；**不读取内容**）。
- 档案（profile）：`dsh --profile acp`（ACP over stdio）、`dsh --profile sdk`（JSON-RPC stdio）、
  `dsh --profile headless [--json] [--session-id <id>] [--permission-mode <preset>] [--approval-policy ask|never] [--add-dir <path>] <task|->`。
  `--json` 输出逐行的 run 事件（格式未公开，解析要宽松）。首次运行某个档案会在 `~/.dsh/profiles/<name>` 生成该档案。
- 会话：`~/.dsh/sessions/<编码后的 cwd>/<session-id>/session.v4.jsonl.zstd`（zstd 压缩；旧版 v3）。编码规则：`C:\Users\you\proj` → `--C-Users-you-proj--`，空格 → `~0020`。
  **索引** `~/.dsh/storages/session_projcache/sessions/<session-id>.json`：`{version, record: {identity: {createdAt(ms), cwd}, rows: {title.val, titleInput.val.first,
  sessionListMetadata.val {blank, lastPromptAt}, sessionStats.val {turns, ...}, workingDirectory.val, sandboxMode.val, agentPreset.val, tokenUsage.val, ...}}}`。
  会话列表用这个索引（不需要解压 zstd）：标题 = `title.val` 或 `titleInput.val.first`；`blank: true` 的空会话默认隐藏。读历史需要 zstd（可选依赖，缺失时只显示元数据）。
- 适配器选择：优先 `acp`（流式 + 审批）；ACP 初始化失败时退回 `headless --json`，续接用 `--session-id`。

## 15. 实机核实（第二轮：新代码直接跑在真机上）

在 Windows 工作电脑、4090 主机（Windows）、笔记本（Windows）、Mac mini、台式机（Windows）、一台 Linux 服务器上，把本分支的
`agents/` 模块下到临时目录直接运行（只输出计数和字段名，不读会话内容；对话只在空临时目录里发测试句）。得到的事实与对应改动：

**Codex**
- 桌面版（originator `codex_work_desktop`）分叉 / 续接的会话：开头两条 `session_meta`，第三行是几 MB 的 `compacted`
  （`payload.replacement_history` 里是之前的消息），会话自己的第一句在它之后。只读头尾时 167 个会话里 103 个没标题 →
  头尾找不到时按行流式扫描（上限 `READ_BYTES`，结果随摘要缓存），再退回 compacted 历史里的第一句。修复后 165/168 有标题。
- `session_index.jsonl` 只覆盖一部分会话（121 条里只匹配 25 个），不能只靠它。
- `codex exec --json` 的非致命提示（如 config.toml 里有不认识的设置）会同时作为 `error` item 和顶层 `error` 事件出现 → 每轮去重、显示为警告；
  真正失败时先来一个顶层 `error`、再来同文的 `turn.failed`（如账户不支持配置的模型）→ 顶层 `error` 暂存一行，后面是同文失败就只显示失败。
- 官方安装脚本（Windows：`irm https://chatgpt.com/codex/install.ps1 | iex`）装到 `%LOCALAPPDATA%\Programs\OpenAI\Codex\bin\codex.exe`；
  第一行就是 "==> Installing Codex CLI"（在下载之前），进度估计不能把它当作安装阶段。装完同一进程里就能找到（不依赖 PATH 刷新）。
- npm 的 `.cmd` 启动器和原生 `codex.exe` 两种都跑通两轮对话。

**DeepSeek Harness（dsh 0.2.2-rc.5）**
- `session.v4.jsonl` 记录：`session`（id、createdAt、cwd）、`user/message`（`data.content[]`，只有 `data.source.kind == "user"` 是用户说的，
  `runtime-context` / `skill-catalog` 是注入的）、`assistant/message`（`data.message.content[]`：`reasoning` / `text` / `tool-call {id,name,arguments(JSON 字符串)}`）、
  `tool/call`、`tool/result`（`data.message.toolCallId`、`content[]`、`isError`）、`turn/start`、`turn/end`（`reason.kind`）、`session/title`（dsh 自己取的标题）、
  `system/message`、`request/header` 等。读历史按这些解析。
- ACP 的 `tool_call` 对内置读文件工具报 `kind: "other"`、`title: "read"` → 名字用 title。
- dsh 不声明 `promptCapabilities.embeddedContext`，系统提示词只能拼在第一条消息前面，dsh 会用这段混合文字取标题 →
  控制台记录自己发起的会话的第一句（`first_prompt`），列表里用它当标题。声明了 embeddedContext 的 ACP CLI 会改用独立的 `resource` 块传系统提示词。
- dsh 机器上的 Python 有 `zstandard`，`.zstd` 记录能直接解压。

**Claude Code**
- 只装了 Claude 桌面版的机器上，桌面版自带完整的 Claude Code CLI：
  macOS `~/Library/Application Support/Claude/claude-code/<版本>/<id>/claude.app/Contents/MacOS/claude`（见到 2.1.331），
  Windows `%APPDATA%\Claude\claude-code\<版本>\claude.exe`（见到 2.1.275、2.1.280）。检测时取最新版本。
  这个 CLI 单独登录（`claude auth status` → `loggedIn: false`，桌面版的登录不共享）。
- 未登录时 `claude -p` 回一条 "Not logged in · Please run /login" 的回复，再给一个同文的失败 result → 不重复显示，改成指向「在终端登录」的提示。

**运行环境**
- Linux 服务器上 agent-nexus 以 root 运行且没有 `HOME` 环境变量：检测和会话发现正确落到 `/root`。
- 没有 npm 时：Claude Code / Codex 自动改用官方安装脚本；dsh / Gemini 只能用 npm，给出需要的 Node.js 版本（dsh 另外建议装自带 dsh 的桌面版）。
- 有的国内服务器访问 raw.githubusercontent.com 很慢或不通。

**经网关（真机）**：在 Windows 工作电脑上用本分支起一个临时网关（loopback、独立数据目录）并让一个临时设备客户端加入，
以网关主人身份通过 `/api/devices/{id}/agents/*` 驱动：设备宣告 `agents/1`；`agent_info` 看到 Codex 0.164.0、dsh 0.2.2-rc.5、Gemini 0.45.0；
`agent_sessions` 按 CLI 分组（claude 168、codex 174、dsh 27、gemini 43）；Codex（codex-exec，只读）和 dsh（acp）各两轮对话都正常，
之后会话出现在列表里（标题是第一句、managed），历史可读，改名 / 置顶 / 隐藏生效；`agent_dirs`、提示词预览正常。
注意：网关主人的写请求需要 `X-ANX: 1` 头（浏览器控制台会带）；设备客户端被强杀时 muxi-p2p-agent 子进程会留下。

**经网关模式（真机）**：同一台 Windows 电脑上起临时网关 + 设备 A、B。A 上的 Codex（只为这次测试用 `-c mcp_servers.anx.url=… bearer_token_env_var=…`
给它网关 MCP，用户的 config.toml 不动）以经网关模式操作 B 上的目录：拿到网关签发的 handle 和地址 `codex-target-b@anx-e2e-b`，
用系统提示里的 workspace_id 调网关的 `mail_send`，邮件进了这个地址的会话（`/api/inbox/conversation`，聊天里合并显示）。
发现：`codex exec` 从不询问，需要审批的 MCP 工具一律被拒（"该工具需要审批，但当前审批策略为 never"）。Codex 的
`mcp_servers.<name>.default_tools_approval_mode`（取值 auto / prompt / writes / approve，从 0.164 的二进制里查到）设为 `approve` 后正常 →
经网关模式下非只读的 Codex 运行，对检测到的 Agent Nexus 连接器自动加这条覆盖。

0.8.31 起由本机 MCP 接管（design.md §19）：每个对话最多一个 Agent Nexus 连接器——`agent-nexus` 配置项、用户原有的网关连接器
（配置项或 Claude.ai / ChatGPT 账户连接器），或者按运行临时接入（claude `--mcp-config` 里的 `agent-nexus`、codex `-c mcp_servers.agent-nexus.url=…`、
ACP `mcpServers` 的 http 项、自定义 CLI 的 `{mcp_url}`）；检测结果是“无法确定”（unknown）时什么都不接，提示词只写“如果你有 Agent Nexus
的工具，只用其中一个连接器”。免审批的工具按权限模式给出明确清单（只读：只读工具；逐项审批：再加 mail_send + ask_user；自动改文件：
经网关时再加 file_write / edit_file / patch_file；完全：全部），exec_command 等在完全之外从不免审批：Codex 用 `enabled_tools` 只留下清单里的
工具再加审批覆盖，Claude 用 `--allowedTools` 列出清单。只读清单里有 `exec_wait`（只等待、读取已经批准过的命令）。0.8.35 起网关默认不直接列出少用的工具（design.md §20.1）：`curr_time`、`device_info` 等按名字调用仍免审批，经 `tooluse` 调用时和其它 `tooluse` 一样要审批。`agent_info` 的 `nexus_mcp` 报告每个 CLI
用哪个连接器（`gateway_mcp` 保留一版，只有什么都接不上时为 false）；“没有配置连接器”的提示已删除。

**Codex 的 ChatGPT 账户连接器**（真机，codex-cli 0.164.0）：账户里的连接器是 `codex_apps` 下的 app（工具名 `<app>.<tool>`），`codex exec`
固定以审批策略 never 运行，app 的工具调用一律被 Codex 自己拒绝（“MCP tool call requires approval, but approval policy is never”，完全信任的
`--dangerously-bypass-approvals-and-sandbox` 也不例外）；`mcp_servers.<名字>.default_tools_approval_mode` 管不到 app，按运行批准 app 要
`apps.<connector id>.…`，而 id 不是显示名（名字写错会被静默忽略）。所以 `for_run` 对 Codex 的 `gateway_account` 改为按运行临时接入本机 MCP
（`attach: "flags"`、`use: agent-nexus`、`shadowed: <账户连接器名>`、`run_only: true`，`state` 不变，config.toml 仍不写条目），
运行带 `-c mcp_servers.agent-nexus.url=…`、`default_tools_approval_mode="approve"` 和按权限模式的 `enabled_tools`；提示词写“临时接入了本机
Agent Nexus MCP……不要调用 <名字>.*”（没有 handle 时也有这一句）。本机 MCP 提供不了网关工具（未加入、已吊销、关闭等）时保持原样并在对话里
警告“codex exec 无法审批……本次对话调用不了 Agent Nexus 工具”。Agent 页的标签写成“ChatGPT 账户连接器 X（codex exec 无法审批它的工具）”，
本机 MCP 能提供时接“；对话中临时接入本机 MCP（不写入配置）”，不能时接“；本机 MCP 不可用，对话里调用不了 Agent Nexus 工具，请先开启本机 MCP”；
工具列表过时只作为交互式 Codex 的提醒放在最后（刷新它对对话没有用）。
被动检测只看得到 `codex_apps`，不再用它覆盖检测到的连接器名和“过时”标记。

**0.8.34 起（主人的决定）**：既然账户连接器在 `codex exec` 里批准不了、工具列表又是快照，Codex 只有账户连接器（`gateway_account`，或
`both` 且另一个不是配置项）时，客户端照样把专用配置项永久写进 `~/.codex/config.toml`，并且无需审批：
`[mcp_servers.agent-nexus]` 带 `url`、`tool_timeout_sec`、`default_tools_approval_mode = "approve"`（Gemini 的条目同理带 `"trust": true`）。
“延长 MCP 等待”开着时（默认），这个条目的超时是 24 小时、URL 带 `?wait_max=86100`（docs/design.md §19.4），所以使用配置项的 Codex 对话也能
在一次调用里等长命令结束；按运行临时接入的仍是 900 秒。对话提示（`devices_cli`）另外建议长任务把 `anx exec` 作为 CLI 自己 shell 的后台任务运行。
之后状态是 `both`，对话里用 `agent-nexus`；主人手动删除的条目不再加回。早先写入的、缺少审批设置的条目会自动补上。上面“按运行临时接入”
只在本机 MCP 当时提供不了网关工具、条目还没写入时才用得上。读取各 CLI 的配置文件时忽略 BOM（Windows 编辑器常带）。

**Claude Code（真机，Mac mini）**：桌面版自带的 Claude Code 2.1.331 需要单独 `auth login`（桌面版的登录不给命令行用；登录信息进钥匙串
`Claude Code-credentials`）。登录后：`claude-stream` 两轮对话正常（第一轮用 `Read` 读测试文件并回复内容，第二轮续接）；会话出现在列表里，
目录和标题正确，历史含工具调用；"需要审批"模式下 `echo` 这类只读命令 Claude Code 自己放行，`touch` 这类写操作经 anx 的审批 MCP
发出审批请求，允许后执行。

## 16. 第二期：独立对话页、状态保持、上下文用量、API 接入

### 16.1 独立「对话」页
- 两个控制台的侧边栏新增「对话」（路由 `#/chat`，可带 `?device=&kind=&session=`），聊天组件铺满内容区（侧栏 + 消息流 + 输入框，高度 = 视口 − 顶栏，手机端减去底部标签栏）。
- 概览页不再嵌入聊天，改为一张「对话」卡片：最近 3 个会话（点开直达 `#/chat?…`）+「新对话」按钮。
- 「Agent 设置」页（提示词 / CLI / 临时目录 / API）不变，另加 API 标签页（16.5）。

### 16.2 状态保持
- 聊天状态（运行设备、Agent、目录、权限、工作上下文、当前会话 kind+id、当前 rid、侧栏是否收起 `sideClosed`、未发出的草稿、⋯ 里的显示开关 `showImages` / `richText`（§11））存 `localStorage`，键 `anx-chat:<console>`（`<console>` = `local` 或 `cloud:<origin>`），每次变化写入。
- 打开对话页时按这个状态恢复：设备离线或不再支持时退回默认设备并提示一次；rid 还活着就接上（`agent_run_read`），否则打开该会话的历史。
- 切换页面不销毁正在进行的读取：聊天组件在模块级保留一个实例（同一个 console 只建一次），页面切走时只把 DOM 摘下，回来时挂回，长轮询继续（页面隐藏超过 10 分钟才暂停）。
- URL 参数优先于存储的状态（从概览卡片 / 收件箱跳转用）。
- 会话列表在宽布局下默认打开；只有新键 `sideClosed: true`（本版本里点了收起）才保持收起，旧版本的 `sideCollapsed` 读到后删除一次、不再生效。
  断点按聊天组件自身宽度（container query）：≥ 720px 列表常驻（720–999px 时窄一些，216px），< 720px 变成组件内的抽屉。

### 16.3 上下文用量圆环
- 事件：`{"type": "usage", "context": {"used": 123456, "limit": 1000000|null, "model": "…"}, "turn": {"input":…, "output":…, "cached":…, "cost_usd":…}}`。每轮结束发一次（在 `status done` 之前）；拿得到时在轮内也可以更新。`limit` 未知时为 null。
- 来源：
  - Claude（stream-json）：`result.modelUsage[<model>].contextWindow` 为上限；`used` = 最后一条 assistant 消息 `usage` 的 input + cache_read + cache_creation + output。
  - Codex（exec --json）：`turn.completed.usage` 给本轮 token；上限优先取会话 rollout 里最近的 `event_msg/token_count.info.model_context_window`（runner 知道 session id，按 sessions 的 codex 路径找文件尾部），没有就按模型表；`used` = `info.last_token_usage.input_tokens + output_tokens`（rollout）或本轮 input+output。
  - ACP / text：没有可靠数据时只发 `turn`（若有），`context.limit=null`。
  - API（16.4）：自己计：`used` = 上一次请求的 prompt+completion token（以服务商返回为准），上限来自模型配置（`context_window`），没配就查内置表，查不到为 null。
- 历史：`agent_session_read` 返回的事件里，最后一次能算出的用量也以一条 `usage` 事件给出（Claude 从 jsonl 的 usage，Codex 从 token_count）。
- 界面：输入框下方一行的最右边一个圆环（直径 18px，按 used/limit 填充；>80% 变黄，>95% 变红）；`limit` 为 null 时圆环换成 token 数字。悬停显示「已用 872.1K / 1M（87%）· 模型 …」。

### 16.4 API 接入（网关托管与设备直连）

**网关模型（默认新增入口，`model_gateway/1`）**：客户端和云端控制台使用同一网关的 `/api/gateway/model-providers`。客户端直接通过当前已认证的连接对应的网关操作，不经正在查看的运行设备。变更须带列表返回的连接标识；重连前的表单需刷新。设备离线、锁定或网关不支持时不会回退到本机保存。网关控制台即使没有在线运行设备也可以管理。
- 注册、更新、清除和删除均针对网关。网关将凭据与定义一起原子写入状态目录 `models/registry/providers.json`（沿用连接器的 SecretStore，受文件权限保护，备份应视为敏感数据）。只写密钥；列表仅含是否设置，不含尾号、环境变量或密钥本身。旧设备密钥不会迁移。
- 网关默认允许 OpenAI、DeepSeek、通义、Kimi、OpenRouter、Anthropic、Gemini 的预设协议和完整 HTTPS 地址。额外地址须由管理员预先在 `gateway.json` 设置，例如 `{"gateway":{"model_endpoints":[{"protocol":"openai","base_url":"https://model.example.com/v1"}]}}`。仅配置可信、无内嵌密钥的地址；网关不接受环境变量引用、额外请求头或重定向。既有记录的协议和地址不可改，切换服务商请另建。
- 客户端通过 `api_config_get {managed:true}` 获取非敏感目录（通常缓存 60 秒，可刷新），单独保存在内存，使用 `api:gw.<路由 ID>/<模型 ID>`，与本地同名服务商隔离。重建同名服务商不会复用旧路由。设备按对话选模型，并不强制统一默认值。
- 运行设备使用专用 `POST /api/gateway/model-providers/turn` 发送已配置的路由、修订号、模型 ID 与本轮所需的系统提示、上下文和工具定义。网关复核在线身份、锁定状态和启用的模型，调用固定服务商并回传流式文本、思考、用量和结构化工具调用，不在控制链路等待推理。设备处理审批、工具执行和会话文件；工具结果会随上下文发送至网关和服务商。此通道不提供任意 REST 转发。每轮请求上限 8 MiB，推理单步最长 300 秒。

**运行设备模型（兼容原配置）**：设备直接请求服务商，本机 Ollama / vLLM 和旧的非机密同步配置均保留。下列本机配置与密钥规则仅适用于设备直连；两种模式共用协议适配器和设备端工具循环。
- **协议**（三种，每种一个适配器，全部流式）：
  - `openai`：Chat Completions（`POST {base_url}/chat/completions`，`stream: true`，`stream_options.include_usage`），tools = function calling。覆盖 OpenAI、DeepSeek、通义、Kimi、智谱、OpenRouter、Ollama、vLLM、NewAPI/OneAPI 等中转。
  - `anthropic`：Messages（`POST {base_url}/v1/messages`，SSE），tool_use / tool_result。
  - `gemini`：`POST {base_url}/v1beta/models/{model}:streamGenerateContent?alt=sse`，functionDeclarations / functionResponse。
- **配置**：`agent-nexus.json` → `agents.api.providers[]`：`{id, label, protocol, base_url, headers?: {…非机密}, models: [{id, label?, context_window?, max_output?, tools?: true}], enabled}`；网关同步的同名结构存在网关，设备拉取后合并（本机配置优先）。
- **密钥**：本机 `<root>/.anx/agents/api-keys.json`（0600 / 仅当前账户 ACL），`{provider_id: {key, updated}}`；接口只能写和删，读时只返回 `{set: true, last4}`。也支持 `env:VARNAME` 引用环境变量。密钥设置时绑定服务商地址的 origin（scheme://host:port）；地址改了（本机编辑或网关同步）密钥不会发往新地址，状态为 `origin_changed`，`agent_run_open` / `agent_api_test` 返回 `code: key_origin_changed`（「服务商地址变了，请重新输入密钥」）。`base_url` 不能带账号密码。
- **作为 Agent**：每个启用的模型是一个 Agent，kind = `api:<provider>/<model>`，label = 模型 label，在 Agent 选择器里单列「API 模型」一组；`supports`: resume ✓、approvals ✓、tools 按模型配置。
- **对话循环**（`agents/api/loop.py`）：消息 → 服务商流式 → 文本/思考增量转统一事件；遇到工具调用 → 按权限模式审批（复用 approval 事件与 `agent_run_answer`）→ 在本机执行 → 结果回填 → 继续，直到无工具调用（上限 50 步）。
- **工具**（首期）：`read_file`、`write_file`、`edit_file`（精确替换）、`list_dir`、`glob`、`grep`、`run_command`（工作目录内，超时 120s，输出截断）、以及经网关的 `ask_user` / `mail_send` / `send_file`（有 handle 时）。权限：readonly 只给读类工具；ask 时写/执行需审批；edits 时写自动、执行需审批；full 全自动。路径限制在工作目录 + 临时目录内（符号链接解析后校验）。anx 自己的状态目录（`<root>/.anx`、`.mcp-manager`，含密钥和设备凭据）即使在工作目录内也拒绝访问；服务以 root / SYSTEM 运行、执行账户是别的用户时，文件工具在以执行账户启动的辅助进程里执行（`agents/api/fileops.py`）。`ask_user` / `mail_send` / `send_file` 走网关 `hub_call agent_ask` / `agent_mail_send` / `agent_send_file`（带 run 的 workspace handle，只接受申请它的设备；
`send_file` 的相对路径在直连模式下按工作目录补全），`ask_user` 轮询 `ask_get` 等主人回答（最多 10 分钟；等不到时告诉模型主人可能不在，先做不依赖回答的事、不要重复提问，必要时只给 `me` 发一封邮件；没有别的事可做就结束这一轮并说明在等什么）；readonly 只给 `ask_user`，`mail_send` / `send_file` 按写操作审批。
- **会话存储**：`<root>/.anx/agents/api-sessions/<id>.jsonl`（每行一条统一事件 + 用于续接的原始消息），会话发现里作为 kind `api:*` 列出，按 provider 分组显示为「API」标签页。
- **系统提示词**：直接作为各协议的 system 字段（openai: system 消息；anthropic: `system`；gemini: `systemInstruction`）。
- **错误**：401/403 → 「密钥无效或无权限」；429 → 显示并按 `retry-after` 自动重试一次；网络错误 → 显示服务商 host。
- **RPC**（设备端，经 `agents/1` 同样可远程调用）：`agent_api_providers`（列出，含 key 状态）、`agent_api_provider_save`、`agent_api_provider_delete`、`agent_api_key_set {provider_id, key|null}`、`agent_api_test {provider_id, model}`（发一条极短请求，返回延迟/错误）、`agent_api_models {provider_id}`（openai 协议调 `/models` 列出可选模型）。
- **旧版同步**：`hub_call` 的 `api_config_get` / `api_config_put` 继续支持非机密字段，带 key 字段直接拒绝。旧同步不修改网关托管模型，新界面不再提供整表覆盖同步。

### 16.5 界面：Agent 配置 → 模型与 API
- 网关模型与运行设备模型分别列出名称、协议、地址、密钥状态（仅旧设备配置可能显示尾号）和模型数。新增/编辑弹窗：预设模板（OpenAI、DeepSeek、通义、Kimi、OpenRouter、Ollama、Anthropic、Gemini、自定义 OpenAI 兼容/NewAPI），选模板自动填 protocol + base_url；密钥输入框只写不读；「测试」按钮；「从服务商拉取模型」（openai 协议）。
- 每个模型一行：启用开关、显示名、上下文窗口、是否允许工具。

### 16.6 Codex 配置警告与 AGENTS.md 上限
- 对话里的每次 `codex exec` 都在 `exec` 后面加 `-c project_doc_max_bytes=262144`（只在这次的命令行上，从不写 config.toml；命令里已经有就不加）：
  Codex 默认只读 AGENTS.md 的前 32 KiB，较大的项目说明会被截掉，并提示“Loaded only N of M bytes from AGENTS.md…”和“Combined user
  instructions use … above the 32768-byte project_doc_max_bytes”。我们自己的上下文提示词（`developer_instructions`）默认预设在经网关模式下约 3.6 KB
  （UTF-8），直连约 3.1 KB（测试 `test_the_codex_context_prompt_stays_small` 卡在 6 KB 以下）；`$mcp_hint` 不再重复邮箱地址（身份片段里已有），
  经网关时 `$folder_hint` 只点到目标、细节留给“网关工作方式”。
- `Codex is ignoring … unrecognized configuration setting` 这类来自 CLI 自身配置的提示：适配器发 `{"type":"error","level":"notice",…}`；界面把 `notice` 显示成一行灰色小字（可展开），同一会话同一文本只显示一次。`warn` 仍为黄色，无 level 为红色。

### 16.7 选择模型与思考强度
- **每个 CLI 怎么换**（registry `model_args` / `model_hints`，`agent_info` 和 `AgentDef.view()` 里是 `models: {flag, protocol, hints}`）：
  - Claude Code：`--model <别名或全名>`（sonnet / opus / haiku / opusplan …），放在 `{options...}`，续接时也带；进程活着时换模型发
    stream-json 控制请求 `{"type":"control_request","request":{"subtype":"set_model","model":…}}`，Claude 回答成功后才发 `model` 事件，
    被拒绝时显示黄色警告并保持原来的模型。
  - Codex：`codex exec -m <id>`，放在 `{options...}`，也就在 `resume` 之前；每轮一个进程，所以下一轮就用新模型；用量行和上下文上限按所选模型算。
    `-m` 在 `exec resume` 上是否生效要在真机确认（不行就改 `-c model="<id>"`）。
  - Gemini CLI：`-m <id>`（auto / pro / flash / flash-lite …），ACP 会话里再用 `session/set_model`。gemini-cli 0.71.1 的
    `availableModels` 只列完整 id（`gemini-2.5-pro` 等），别名 pro / flash / flash-lite 对到该档最新的 `gemini-<版本>-<档>`；列表里没有的 id
    也照发 `session/set_model`，由 Gemini 的回答决定（拒绝时警告并保持当前模型）。
  - DeepSeek Harness：没有命令行参数，只能经 ACP 的 `model` 配置项换；请求的名字要和它列出的选项对上（`provider/model`、模型名或显示名），
    对不上就提示“没有提供模型 X，沿用当前模型”（不改运行的模型）；ACP 起不来改用 headless 时不能选模型，给一行灰色提示。
  - ACP 会话里切回“默认模型”：会话以默认模型开始时记下它报告的模型，切回时再请求它；以指定模型开始的会话不知道默认是哪个，
    提示“这个会话没有报告默认模型，保持当前模型 X”，运行的模型不变。
  - 自定义 CLI：`agents.custom.<kind>.model_args`（如 `["--model", "{model}"]`）和 `model_hints`；没有 `model_args` 又不是 ACP 时不能选。
  - API 模型：kind 本身就是模型，不显示模型标签，`model` 被忽略。
- **模型名**：`[A-Za-z0-9][A-Za-z0-9._:/@+=\[\]-]{0,99}`（不能以 `-` 开头，没有空格、引号、`%`、`!`），总是单独一个 argv，不拼进 shell 字符串；
  不合法时 `agent_run_open` / `agent_run_send` 返回 `bad_model`（在找网关要 handle 之前）；空值或不传 = CLI 自己的默认模型。
- **用哪个 Codex**（`registry.locate_detail`，`AgentDef.newest_binary`）：一台机器上常有好几份 Codex——npm 装的 CLI、Codex 桌面版
  自带的 `codex(.exe)`（Windows `C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe`，macOS
  `/Applications/Codex.app/Contents/Resources/codex`）、官方脚本装的 `~/.local/bin/codex` / `%LOCALAPPDATA%\Programs\OpenAI\Codex\bin`。
  **服务端按客户端版本决定账户能用哪些模型**：真机上 npm 的 codex-cli 0.164.0 的 `model/list` 没有 gpt-6.2-sol / gpt-6.2-astra，桌面版自带的
  0.171.0-alpha.13.2 有；用旧 CLI 跑 `-m gpt-6.2-sol` 先警告 “Model metadata for `gpt-6.2-sol` not found”，再 400
  `model_not_found` / `model_not_in_accessible_catalog`。所以 Codex 不再用“先找到的那份”，而是把所有安装（PATH、`agent_cli.candidates`、
  `extra_paths`；都没有时 npm 全局目录）都以执行账户跑一次 `--version`，用版本最高的（按 semver 比较：预发布版排在同号正式版之前，
预发布标识逐段比，数字按数值、数字段在单词段之前，alpha < beta < rc；同版本取先找到的）。
  `--version` 按「路径 + 大小 + mtime + 执行账户」缓存：文件不变不再问，跑不起来的（执行账户读不了、不能执行）60 秒后再试，不会被选中；
  「重新检测」（`fresh`）重问。`agents.custom.codex.path` 指定的路径永远优先（不比较版本）；在模型检查或 Agent 页“其他安装”里点“使用”
  （`agent_binary_use {kind, path|null}`，只接受这台设备找到的安装，存在 `<root>/.anx/agent-binaries.json`，按文件 mtime 缓存解析结果，
读改写在一把锁里）又优先于它，“恢复自动选择”清掉。控制台选的路径**不在了**（应用商店更新桌面版会删掉带版本号的
`OpenAI.Codex_*` 目录，npm 换了前缀）时不报“未安装”，而是暂用自动选择，`binary.choice_missing` 带那个旧路径，Agent 页写
“手动选择的 … 已不存在，暂用自动选择”并给“恢复自动选择”；`agents.custom.codex.path` 是主人写进配置的，不在了照旧算未安装。
  `agent_info` 每个 CLI 带 `binary: {chosen: explicit|newest|first, source: path|npm|native|app|config|console, candidates: [{path, source, version|error}]}`，
  Agent 页的 CLI 行显示“来源”（如“桌面版自带 · 找到 2 个，用版本最新的”）和其他安装的版本。Windows 服务里探测照旧以 SYSTEM 带用户 env 运行，
  对话本身以用户会话运行（§2）。
- **`agent_models {kind, fresh?}`** → `{models: [{id, label, desc?, default?, efforts?: [{id, desc?}], default_effort?, hidden?}], default,
  default_effort, source: cli|saved|cache|session|hints, stale, cli_version, binary, catalog_version?, note?, flag, protocol, effort, efforts}`：
  Codex 以执行账户启动所用那份 codex 的 `app-server` 调 `model/list`（`includeHidden: true, limit: 100`，按 `nextCursor` 在同一个 app-server
  里翻页，最多 10 页；隐藏模型带 `hidden`，菜单不列，但手填它不算“不支持”）。每个模型保留 `supportedReasoningEfforts`（`[{reasoningEffort, description?}]`
  或字符串）和 `defaultReasoningEffort`。**目录存盘**：最后一次成功的列表按「账户 | kind | CLI 版本」存在 `<root>/.anx/model-catalog.json`
  （每个账户 + kind 最多留 4 个版本）。“账户”是执行账户名加上 **Codex 登录的指纹**（`model_catalog.login_fingerprint`：
`CODEX_HOME/auth.json` 里的 auth_mode、ChatGPT 账户 / 工作区 id、套餐、API key 的摘要做 sha256 取 12 位，从不存令牌本身；读不到时为空），
所以 `codex logout` / 换一个 ChatGPT 账户、Plus 换 Pro、改用 API key 后会重新询问，不会拿上一个登录的列表回答或检查。
翻页没翻完（还有 `nextCursor` 但下一页没回答：超时、app-server 退出、到了 10 页）时结果带 `partial`：照样显示，但**不存盘**、
只在内存里留 60 秒，模型检查把它当“无法事先确认”（`known: null`）。有这个版本的存档就立即用它回答（`source: saved`），超过 10 分钟的标 `stale` 并在后台重问
  （stale-while-revalidate，同一个键同时只问一次），`fresh` 且距上次询问超过 60 秒时当场重问；没有存档才当场问（同一账户和版本同时只起一个
  app-server，其他调用等它——app-server 会顺带启动用户配置的 stdio MCP；失败 60 秒内不重问）。问失败时**绝不退回空列表**：先用同一账户别的
  CLI 版本的存档（`stale`，`catalog_version`、`note` 说明；优先取**不高于**所用版本里最高的那个，只有更新版本的存档时才用它并带
  `catalog_newer`——那份列表里可能有当前版本用不了的模型和级别，思考强度菜单这时只给 low / medium / high，免得旧版 Codex 读配置时
  不认 max / ultra），再用 `~/.codex/models_cache.json`（也读 `supported_reasoning_levels`），最后才是
  提示列表。以前只有内存缓存，重启后 app-server 慢或失败一次，菜单就只剩“默认模型 / 其他模型”（“选项有时候就会消失”）；界面也不再用空列表顶替
  已有的列表（`mergeModelList`）。ACP 代理用正在运行的会话报告的列表；其他用定义里的提示。
  `default` 是 CLI 自己设置里的模型（Codex `config.toml` 的 `model`、Claude `~/.claude/settings.json` 的 `model`），`default_effort` 同理
  （Codex `model_reasoning_effort`、Claude `effortLevel`），都不是凭据文件。旧设备没有这个 op 时界面只用 `agent_info.models.hints`。
- **思考强度**（`effort`，`AgentDef.effort_args` / `effort_help` / `efforts`，`agent_info.models.effort`）：
  - Codex：`-c model_reasoning_effort="<v>"`，放在 `{options...}`，所以 `exec`、`exec resume`、`exec fork` 都带；可选值按模型来自 `model/list`
    （实测有 low / medium / high / xhigh / max / ultra），不在列表里的手填模型不显示这个标签。每轮一个进程，下一轮就生效。
  - Claude Code：`--effort <level>`（2.1.333 的 `--help`：low, medium, high, xhigh, max）。只有这份 claude 的 `--help` 写了 `--effort` 才算支持
    （按文件缓存），级别取帮助里括号中的列表；旧版本不显示标签，传了也会被去掉并提示。`--effort` 只在启动时读：进程活着时换强度只记下，
    给一行灰字“CLI 重新启动后才生效”（stream-json 没有不写用户设置文件的切换方式）。
  - Gemini CLI、DeepSeek Harness、自定义 CLI（没有 `effort_args`）：没有这个能力，不显示标签；API 模型忽略。
  - 值：`[a-z][a-z0-9_-]{0,31}`，不合法时 `agent_run_open` / `agent_run_send` 返回 `bad_effort`；空 = CLI / 模型自己的默认。`Run.view()`、
    `agent_run_open` / `agent_run_send` 的结果带 `effort`，会话元数据记下最后要的强度，`agent_session_read` 返回 `effort`；换强度确定后发
    `{"type":"effort","effort":X|null}`，消息流里画一行“思考强度：高”。
- **模型检查**（`agent_model_check {kind, model}` → `{ok, known: true|false|null, model, cli_version, binary, message?, alternative?, upgrade?}`）：
  发送前，所选模型（手填的）不在所用 Codex 这个版本的目录里（只认 `cli` / `saved` 的同版本目录；提示列表、别的版本的存档都不能说“没有”）时，
  界面先问设备：`message` 是“当前 Codex 0.164.0 不支持 gpt-6.2-sol：这个账户用这个版本的 Codex 能用的模型里没有它……”；这台设备上有更高版本的
  另一份 Codex（只在手动指定了路径时才会出现）且它的目录有这个模型时给 `alternative`，界面的“改用 Codex X”调 `agent_binary_use`（已有运行中的对话时先
`agent_run_close` 那个 run——它的进程参数里还是旧的 codex——再发送，新 run 续接同一个会话 id，用新的 codex）；有 npm 装的
  Codex 且 `npm view @openai/codex version`（执行账户，缓存 1 小时）比所用版本新时给 `upgrade: {method: "npm", current, latest, command}`，
  界面的“升级 Codex CLI”调 `agent_install {kind, method: "npm", update: true}`（`npm install -g @openai/codex@latest`，以执行账户运行，
  进度和输出显示在对话框里）——**只在主人点这个按钮时运行，从不自动升级**。对话框还有“仍然发送”和“取消”。Agent 页的“更新”按钮同样装 `@latest`。
  运行时 Codex 拒绝模型（`turn.failed` / `error` 里的 `model_not_in_accessible_catalog`、“model is not supported when using Codex with a
  ChatGPT account”；单独的 `model_not_found` 不算——自定义 `model_provider` 打错名字也是它）由 `model_catalog.codex_model_error` 改写成
  同样的中文说明（带所用版本，原文在 `detail`）。之前那条 “Model metadata for X not found” 警告保持原文：Codex 对所有没有内置元数据的模型都这样
  警告，包括自定义 provider（OSS / Azure / OpenRouter）能正常用的模型。
  `code: model_unsupported`、`action: model_check`，错误下面有“检查可用的 Codex”按钮，打开同一个对话框。
- **事件**：`{"type":"model","model":X|null,"options"?:[{id,label,desc}]}`：换模型**确定之后**才发（每轮一个进程的 Codex、还没启动的进程：
  立即；活着的 Claude / ACP 进程：CLI 回答成功后），ACP 会话开始时也发；界面在消息流里画一行“模型：X”，有 `options` 时更新菜单。
  `Run.view()` 和 `agent_run_open` 的结果带 `model`；会话元数据记下控制台最后要的模型（续接时每次打开都记，默认模型记为空；运行中
  `agent_run_send` 换的模型在运行关闭时记下），`agent_session_read` 返回 `model`。
- **界面**：模型标签只在选了模型时显示模型名；没选时只有一个芯片图标（提示文字仍是“模型：默认模型”），手机上不把目录和权限标签挤出屏幕。
  模型标签右边是**思考强度**标签（大脑图标）：所选模型（没选时是 CLI 的默认模型）有可选级别时才显示；没选时只有图标，选了显示中文名
  （低 / 中 / 高 / 超高 xhigh / 极高 max / 极限 ultra，最低 minimal，关闭 none，不认识的原样显示），原值在菜单说明和悬停提示里。
  菜单第一项“默认（中）”写出默认是什么（CLI 设置，否则模型的默认）。按“设备:CLI”记在控制台存储的 `effortBy` 里，**只有主人在菜单里选才改**；打开一个会话（元数据里的强度）或接上一个运行中的对话（那个
  run 的强度）只设这个会话自己的 `sessionEffort`，标签显示它，关掉 / 新建对话就回到设备记住的级别，看一眼旧会话不会改掉以后新对话的强度；已有对话里改了，下一次 `agent_run_send` 带上新的 `effort`（“下一轮起思考强度：高”）。模型标签第一次显示时就静默
  取一次模型列表（级别随列表来）；列表 `stale` 时再次打开菜单会重新取。模型菜单顶部写明列表来自哪个版本（“Codex 0.172.0 的模型”，
  暂用别的版本的存档、正在刷新时注明）。
  菜单：默认模型（“使用 {CLI} 自己的设置（X）”）、列出的模型（标签和 id 只差大小写时不重复写 id）、手动填过的、“这个会话上次用的”
  （已在列表里就在那一项的说明后加“· 这个会话上次用的”；只取会话元数据，不取 ACP 会话开始时代理自己报告的模型）、
  分隔线、“其他模型…”（输入框，同一个正则先在浏览器里检查，示例“opus、gpt-5.6-sol、gemini-2.5-pro”）。选择按 CLI 记在控制台存储的
  `modelByKind` 里（别名到处一样，所以不按设备）；模型列表（`agent_models` 的结果、ACP 报告的选项）按“设备:CLI”缓存，换设备不串。打开对话时带上 `model`；已有对话里改了模型，下一次 `agent_run_send` 带上新的
  `model`，正在运行时提示“下一轮起使用 X”。

### 16.8 长会话不变卡

长会话（上千个事件、大段工具输出、子 Agent）以前越聊越卡，最后整个桌面应用卡死。用合成的长会话（每轮约 75 个事件）测出的原因和对策：

- **动画让每一帧都遍历整个文档**：会话列表里运行中的绿点用 `box-shadow` 脉冲、消息流底部的“正在工作”三个点，都让浏览器每帧对整个文档做
  pre-paint / paint，文档越大每帧越贵——没有新事件时主线程也一直忙，这是“越来越卡直到卡死”的主因。现在绿点的脉冲是一个只动
  `transform` / `opacity` 的 `::after` 圆环（合成层），页面不可见时（`chat-bg`，桌面窗口隐藏也算）两个动画都暂停，`prefers-reduced-motion` 时不动。
- **消息流的 DOM 有上限**：文档里最多留 `DOM_KEEP = 240` 块（超出 60 块时整理一次），更早的块移出文档（能按事件重建的块只留事件，不留 DOM），消息流顶部出现
  “显示更早的内容（还有 N 条）”，每次拿回 200 块并保持滚动位置。内存里最多 `OLDER_KEEP = 4000` 块，再早的丢掉，
  按钮改为“更早的 N 条已不在这里显示，可以重新打开会话查看”。待批准的请求、没回答的提问永远留在文档里。
- **往上翻着看、或点了“显示更早”时也有上限** `DOM_HARD = 640` 块：超过时先把视野上方一屏以外的块移出（视野里的内容不动，
  按移走的高度校正滚动位置）；没有可移的，新到的块只记事件、不建 DOM，底部按钮显示“有 N 条新内容”，回到底部（或点按钮）时才建，
  超过 240 块的部分直接进“更早的内容”。“显示更早”拿回一页后，视野下方超出上限的块同样退回“新内容”。待批准 / 提问总是立刻显示。
  每块有一个序号，留在原处的块（当时待批准）之后被移出或拿回时按序号插回原来的位置，不会排到更新的块后面。
- **打开历史记录只建最后 240 块**：`agent_session_read` 最多 2000 个事件，读入时只记下每块的事件和构建函数，更早的块在点“显示更早的内容”时
  才建。工具输出、diff、思考过程的正文在第一次展开时才建（多数块从来不展开，而 8 KB 的输出占了节点内存的大头）。
- **流式回答增量渲染**：以前每帧把整段回答重新解析成 DOM，越长越慢。现在以“代码块外的空行、且下一行开始新的顶层块（不缩进、不是列表项）”
  为界（`markdown.js` 的 `stableCut`），界前的部分只渲染一次，每帧只重画最后一段；思考过程的增量也合并到每帧一次。
- **邮件和提问轮询不重建卡片**：`/api/inbox/conversation` 每 4 秒（空闲 12 秒）返回最多 200 封邮件，以前每次都重建全部卡片；现在内容没变就不动
  DOM（这也修了“Agent 在问你”卡片每隔几秒被替换、正在输入的回答丢失的问题）。
- 其他：每个事件不再扫描全部块来判断“等你回应”，`renderWelcome` / `renderComposer` 只在需要时调用。

压测页：`docs/mockups/agent-chat-bench.html`（参数见文件头；`?ui=<目录>` 可以加载另一份 `static/ui` 做对比），驱动脚本
`docs/mockups/agent-chat-bench.cjs`（playwright + CDP `Performance.getMetrics`）。2026-11 在同一台机器上、同一份合成数据的结果
（“以前”是改动前的 `static/ui`）：

| 场景 | 以前 | 现在 |
|---|---|---|
| 16000 个事件（约 210 轮）：每个事件的主线程时间，第 1k / 8k / 16k 个 | 1.18 / 6.56 / 14.0 ms（线性增长） | 1.49 / 2.55 / 2.90 ms |
| 同上：每 1000 个事件的耗时（固定节奏） | 2.1 s → 14.3 s | 2.3 s → 3.7 s |
| 同上：长任务（>50 ms） | 541 个，共 42 s，最长 277 ms | 2 个（启动时），最长 71 ms |
| 16000 个事件之后空闲 5 秒的主线程时间 | 4666 ms（几乎占满） | 44 ms |
| 文档里的元素数 / 消息流的块数 / GC 后的 DOM 节点 | 61282 / 2742 / 135505 | 5460 / 241 / 14252 |
| 一段 1500 个增量、约 90 KB 的回答：末尾每个事件 / 长任务 | 19.5 ms（布局 9.4 ms）/ 156 个 | 3.6 ms（布局 0.3 ms）/ 0 个 |
| 打开 5000 个事件的历史：最长任务 / 消息流块数 / DOM 节点 | 179 ms / 661 / 42377 | 112 ms / 241 / 7677 |
| 200 封邮件 + 1 个提问，空闲 12 秒 | 126 ms，DOM 节点 6.3k → 11.2k | 19 ms，不增长 |

现在的 JS 堆比以前大一些（16000 个事件后 GC 后约 34 MB）：移出文档的块只保留事件，事件里有工具输出的文字。

## 17. 消息里的 Markdown、图片和文件链接

### 17.1 渲染（安全）
- `ui/markdown.js` 是纯解析器：文本 → 普通对象组成的树，没有 DOM、没有 HTML；`chat.js` 的 `renderTree` 只用 `el()` 和文本节点建 DOM，
  从不用 `innerHTML`。原文里的 HTML 标签原样显示为文字。属性只有固定几种：链接 `href` 只能是 `http(s):` / `mailto:`；图片 `src` 只能是
  原文里的 `data:image/(png|jpeg|gif|webp|bmp|avif|svg+xml);base64,…`（≤ 5 MB）或我们从设备读到的字节拼成的 `data:` 地址；有序列表的 `start`
  是解析出的整数；任务列表的勾选框总是 `disabled`。
- 支持：`#`–`######` 标题（5、6 级按 4 级的样子）、段落（保留换行）、`---` / `***` / `___` 分隔线、` ``` ` 和 `~~~` 代码块（结束标记要同一字符且
  不短于开头；没结束的代码块标记为 `open`，流式输出时用）、GFM 表格（对齐、`\|` 转义、代码里的 `|` 不分列，最多 2000 行，横向滚动）、
  引用（可嵌套，最多 6 层，里面可以有列表和代码）、嵌套列表（续行缩进到内容列；有序列表保留起始编号；换符号或换类型开始新列表；项之间可以有空行）、
  任务列表 `- [ ]` / `- [x]`；行内：`` `代码` ``（任意个反引号）、`\` 转义、`**粗**` / `__粗__`、`*斜*` / `_斜_`（下划线要求两边不是字母数字，
  `snake_case_name` 不变斜体，中文正常）、`~~删除线~~`（单个 `~` 不算，`1~2 天`）、`***粗斜***`、链接 `[文字](url)` / `<https://…>` / 裸网址、图片 `![说明](地址)`。
  不安全的链接（`javascript:` 等）原样显示为文字。用户自己发的消息也按 Markdown 显示。
- 邮件正文和“Agent 在问你”的上下文来自别的会话或设备，也按 Markdown 显示，但其中的路径**不**变成链接（不按这次运行的设备解析）。

### 17.2 路径识别
- 形状：`/a/b`、`~/a`（或 `~\a`）、`C:\a` / `C:/a`、`./a`、`../a`、带斜杠的相对路径 `a/b.ext`；名字里可以有中文（`docs/设计/方案.md`）。
  行号后缀：`:12`、`:12:5`、`:12-20`、`#L12`、`#L12-L20`。
- 排除：网址里的路径、版本号（`v0.8.35`、`1.2.3`、`3/4`）、只有一级的路由（`/mcp`、`/s`）、通配符（`*`、`?`）；正文里的相对路径要有斜杠且最后一级有扩展名
  （`a/b` 只在代码里算）；没有斜杠的文件名（`chat.js`）只在整个代码片段就是它、且扩展名在已知列表里时才算，所以正文里的 `node.js`、`e.g.` 不是；
  空格只在整个代码片段、尖括号链接或 `file://` 里允许；末尾的标点去掉；和中文粘在一起时取出 ASCII 部分（`修改了src/app.py文件` → `src/app.py`）。
  Windows 路径先于 `\` 转义处理（`C:\Users\me\.codex` 不被拆开），代码片段里的 Windows 路径保持原样。
- **最后一道关是文件是否存在**：识别出的路径先显示成普通的 `span.chat-path`，向它所在的设备查过、确认是文件才变成链接；所以 `/api/agents`
  这类形状像路径的文字不会变成死链接。正在流式输出的最后一段不查，回答结束（或下一块出现）后才查；只查屏幕上和附近一屏的，
  300–400 ms 合并一次，每个设备和目录一次最多 200 个，结果按“设备 + 目录 + 原文”缓存（最多 2000 条）。
- 在哪台设备、哪个目录解析：直连模式是运行所在的设备和会话目录（运行中用这次运行的目录）；经网关模式先查工作上下文的设备和目录，
  不存在的绝对路径再到运行所在的设备上查（临时目录和附件在那里）。`~` 和相对路径都**在设备上**按它自己的系统规则解析，浏览器只发原文和目录。
  工具卡片标题里的文件（Read / Edit / Write 的 `file_path`、file_read / file_write 等的 `path`，标题是文件名时；搜索类工具的目录不算）和文件改动卡片的路径也是这样的链接；点它们打开文件，不展开卡片。

### 17.3 设备端：`agent_file_stat` / `agent_file_read`（`agents/fileview.py`）
- `agent_file_stat {base, paths: [≤200 个原文]}` → `{files: [{raw, path(解析后的绝对路径), exists, dir, size, mtime_ns, kind: text|image|binary, mime, name}]}`。
  `kind` 按扩展名和前 8 KB 里有没有 NUL 字节判断。
- `agent_file_read {path, base?, mode}`：`mode: "text"` 带 `line` 时返回该行附近约 1000 行 `{text, first_line, total_lines, truncated, scanned_all, encoding}`，
  依次按 utf-8、utf-8-sig、gb18030（中文 Windows 的文件）解码，最多扫描 8 MB；`mode: "bytes"` 带 `offset` / `length`（≤ 1 MiB）返回
  `{data(base64), size, mime, eof}`。
- 权限和文件共享（files/1）、终端一样：核心进程读，`~` 是执行账户的 HOME。**拒绝 Agent Nexus 自己的数据目录**（`.anx`、`.mcp-manager`，
  里面有网关凭据；先解析符号链接再判断）。会话文件夹 `~/.agent-nexus/chats`（附件、草稿和 Agent 的临时文件在那里，§8）在文件共享关闭时也能看。
- **拒绝网络路径**（`network`）：`\\host\share`、`//host/share`、`\\?\UNC\…`、`\\.\…`、`file://host/…`，以及这样的 `base`，在任何
  realpath / stat 之前就拒绝——Windows 上一次 stat 就会向模型写出的主机发起 SMB 连接并送出账户的 NTLM 凭据，而页面会自动查看屏幕附近的路径。
  浏览器端（`markdown.js` 的 `isNetworkPath`）也不把这类路径做成链接或设备图片，旧设备的 files/1 回退同样不读。
- **设备关了文件共享（`files.enabled = false`）时**，其他设备和云端控制台经 `agents/1` 调这两个 op 只能看托管临时目录（对话的附件），
  其他路径返回 `files_disabled`；本机控制台不受影响（`hub.remote_handlers(..., files=...)`）。
  远程调用和其他 op 一样经 `agents/1`；网关只转发它自己版本的 op 列表，所以要设备和网关都升级。
- 旧设备或旧网关（`unknown_op` / `gateway_too_old` / 404）：不查是否存在，只把绝对路径（和浏览器按目录分隔符拼出的相对路径）当链接，
  经 files/1 读：云端控制台 `GET /api/devices/{id}/files/read`，本地控制台 `GET /api/remote/devices/{id}/files/download`。

### 17.4 预览、图片和下载
- 点链接：文本文件在右侧抽屉里预览（行号、跳到并高亮那一行，显示复制路径 / 下载）；图片在弹窗里放大（可下载）；其他文件直接下载。
- `![说明](路径)` 的图片：确认存在后从设备分块读（每块 768 KB，最多 10 MB）拼成 `data:` 地址显示（最大高 320 px，点开放大）；更大的显示为“点击下载”。
  缓存最多 64 MB，切换会话时清空。用 `data:` 而不用 `blob:`，因为云端控制台页面的 CSP 是 `img-src 'self' data:`。
- 外部 `http(s)` 图片默认不加载（隐私）：显示“加载外部图片（域名）”，本地控制台点了才加载（`referrerpolicy=no-referrer`）；
  云端控制台的 CSP 不允许外部图片，点了在新标签页打开（`noopener noreferrer`）。适配器上的 `externalImages` 决定是哪种。
- 下载：分块读成 `application/octet-stream` 的 Blob，用 `<a download>` 保存，最多 256 MB；旧设备在本地控制台走 files/1 的下载地址。
  **从不在页面里打开 `blob:` / `data:` 文件**（SVG、HTML 文件在本站源下打开会运行脚本），也不用 iframe / object：图片只进 `<img>`，其他只下载。
- **唯一的例外：项目文档**（docs/projects.md §10.3）。项目里的 Web 文档先在网关上按白名单消毒，再由 `GET …/docs/{doc}/view`
  以 `Content-Security-Policy: sandbox …; default-src 'none'` 返回，页面用没有 `allow-scripts`、没有 `allow-same-origin` 的
  `<iframe sandbox>` 加载这个地址（不用 `srcdoc` / `blob:` / `data:`）。设备上的文件仍按上面的规则：从不内联显示 HTML。

## 18. 附件（上传到运行设备，再交给 CLI）

`agents/attachments.py`。可以点输入框下方的 + 选文件、粘贴截图、把文件拖进输入框；文件**立刻**上传到 CLI 所在的设备，放进托管的临时目录，
发消息时把路径交给 CLI。和其他 op 一样走 `agents/1`（本机、其他设备、云端控制台同一条路），所以 `files` 关掉时也能用。

### 18.1 放在哪里
- 会话文件夹的 `.anx/attachments/`：`~/.agent-nexus/chats/<key>/.anx/attachments/`（§8）。
- 新对话还没有 run：先 `agent_attach_begin {kind, resume_id?}` → `{stage, dir, limits}`，`stage` 就是会话文件夹的 key（续接的会话给它
  已有的 key；新对话新建一个，建好就标记为已关闭，没被用上就按 7 天规则清掉）；之后 `agent_run_open {…, stage}` 就在这个文件夹里运行，
  所以 Claude 的 `--add-dir=<会话文件夹>`、提示词里的 `$tmpdir` 都正好包含附件。暂存时还不知道会话已有文件夹（或会话已经在别的窗口运行，
  §5 “同一会话只跑一个进程”）时，附件被移进会话自己的文件夹再发过去，空了的暂存文件夹随即删除。
- **暂存文件夹只属于要它的那个对话**：hub 记下每个 stage 是为哪个会话发的（`_stages[stage] = {kind, at, session, fresh}`）。会话自己的
  文件夹（`fresh: false`）只接受同一个 `resume_id` 的 `agent_run_open` / `agent_run_send`；新建的（`fresh: true`）可以给新对话，也可以
  移进它后来变成的会话。别的会话或新对话拿着 A 的 stage 来，stage 作废，附件检查不过（`bad_attachment`），A 的文件夹不动。只有 `fresh`
  而且没有任何会话认领（索引的 `session`、sessions.json 的 `chat`）的暂存文件夹才会在文件移走后删除。控制台在 `clearAtts()`
  （换会话、新对话、换设备）里把 `att.stage / stageKey / staging` 一起清掉，不再把上一个对话的 stage 带过去。
- 属主和会话文件夹一样是执行账户（root 服务时 `fchown`；Windows 继承目录的权限）。整个文件夹都在执行账户的 HOME 里，它能改任何一级，所以
  服务端对附件的所有读写都从 HOME 起用 `O_NOFOLLOW` 的目录描述符一级级打开（`.agent-nexus`、`chats`、`<key>`、`.anx`、`attachments`，POSIX；
  审批配置、私有 `anx` 和清理见 §8），
  只开普通文件：把其中任何一级换成指向别处的链接都不会让核心写到或读到别的地方。
  文件以 `O_NONBLOCK` 打开后立刻 fstat，不是普通文件就拒绝：执行账户把 `.part` 换成 FIFO 也不会让上传线程（以及等同一把锁的所有上传）卡住。
- 删除会话时连同附件一起删除（§8）。

### 18.2 上传
- `agent_attach_put {rid | stage, name, size, offset, data(base64), id?}`（`rid`：写进那个 run 的会话文件夹）：每块最多 512 KiB 原始字节（base64 后仍在网关 1 MiB 的请求上限内）；
  `offset` 0 且没有 `id` 时开始一个上传，返回 `{id, have, size, done}`，最后一块写完后从 `.<id>.part` 改名，返回 `{path, name, display, mime}`。
  块必须连续（`bad_offset`），超过声明大小拒绝；一小时没有新块的上传被丢弃。
- 文件名：去掉目录、控制字符和 `, % ! ^ & | < > " * ? : ; $ ' `` ` ``（Codex 的 `--image` 按逗号分割；Windows `.cmd` 启动器不能带
  `% ! ^ & | < > "`），去掉开头的 `.` 和 `-`，最长 120 个字符，空白换成 `_`（消息里的路径到空格就断了），保留扩展名；同名时加 `-2`。界面上仍显示原名。
- `agent_attach_drop {rid | stage, path | id}`：发送前移除（只能删这个目录里的文件）。
- 限制（服务端检查）：单个文件 50 MB，一条消息最多 10 个、合计 100 MB，一个 run 的附件目录合计 500 MB。`agent_info.caps.attachments`
  告诉界面这些数字；没有 `caps.attachments` 的旧设备不显示回形针。网关只转发它自己版本的 op，旧网关上传会失败（界面提示版本太旧）。

### 18.3 交给 CLI
`agent_run_open` / `agent_run_send` 的 `attachments: [path, …]` 由 hub 逐个检查：必须是这个 run（或它的 stage）的 `attachments/` 里的普通文件，
数量和合计大小在限制内（`bad_attachment` / `too_many` / `too_large`）。runner 只接受 hub 检查过的列表（`Runs.open/send(files=…)`，
控制台参数里的同名字段无效），`user` 事件带 `attachments: [{path, name, size, mime}]`（不含文件内容）。消息只有附件时，发给 CLI 的文字是“请查看附件。”。

| CLI | 图片（png / jpeg / gif / webp） | 其他文件 |
|---|---|---|
| Codex | 每张一个 `--image=<绝对路径>`：`exec` 放在提示词前，`exec resume` 放在 `resume` 后面（`-i a.png 提示词` 会把提示词当成第二张图；相对路径按进程目录而不是 `-C` 解析） | 消息里写出路径（沙箱能读工作目录外的文件） |
| Claude Code | stream-json 的 `image` 内容块（base64，≤ 3.75 MB，API 的 5 MB base64 上限）；更大的写路径。注意 base64 会写进 Claude 的会话记录 | 写路径；启动时带 `--add-dir=<tmpdir>`（-p 模式默认拒绝读工作目录外的文件，实测 `permission_denials`） |
| ACP（Gemini、dsh） | 代理声明 `promptCapabilities.image` 时用 ACP `image` 块（≤ 7 MB，带 `file://` uri），否则写路径 | 写路径 |
| 文本方式、API 模型 | 写路径 | 写路径 |

“写路径”= 消息末尾加一段“附件（已上传到这台设备，可以直接读取）：”和每个文件的绝对路径。ACP 排队等握手的那一轮、回退到文本方式时
重发的那一轮都带着附件（`Run.last_files`）。

### 18.4 界面
- 待发附件是输入框上方的一排小卡片：图片有缩略图（浏览器本地读成 `data:` 地址，云端控制台的 CSP 不允许 `blob:` 图片），上传中显示百分比和进度条，
  失败显示原因，每个都能移除（调 `agent_attach_drop`）。上传没完成或有失败的附件时不能发送（也不能加入队列）。切换会话、设备或新开对话时丢弃未发出的附件；
  已经加入队列的附件跟着队列里那条消息走（§21）。
- 粘贴：剪贴板里只有文件时才当附件（从 Office 复制的文字会同时带一张图片，那时按文字粘贴）；粘贴的截图命名为 `截图-年月日-时分秒.png`。
- 已发出的消息里，附件显示在气泡里：图片是缩略图，点开放大（可下载）；文本文件点开在侧边预览、旁边有下载按钮；其他文件点了直接下载。
  都经 `agent_file_read` 从运行设备读（§17.4 的规则：`data:` 图片、`<a download>` 的 octet-stream，从不在页面里打开文件）。
  回答里提到的附件路径和其他路径一样变成链接（§17）。

## 19. 原目录没了，换个目录续接

会话记录里的工作目录已经不存在（项目删了、改名了、换了盘符）时，列表标 `cwd_missing`。能不能在别的目录接着聊同一个会话，取决于 CLI：

- **Codex**：会话按日期存（`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`），和目录无关；`codex exec -C <新目录> … resume <id>` 直接在新目录续接，
  新的一轮写一条新 cwd 的 `turn_context`。我们的模板本来就是这样，不需要额外处理。
- **Claude Code**：会话存在 `<配置目录>/projects/<目录名>/<id>.jsonl`（配置目录是 `$CLAUDE_CONFIG_DIR` 或 `~/.claude`），旁边的 `<id>/` 里是子代理和工具结果。
  目录名的规则（从 2.1.332 的程序里读出，`sessions.claude_project_name`）：路径先做 NFC，每个不是 `[A-Za-z0-9]` 的 UTF-16 单元换成 `-`；
  超过 200 个字符时截到 200 再加 `-` 和路径的 Java 式 32 位哈希的绝对值的 36 进制。实测：在 b 目录 `--resume <id>` 一个 a 目录的会话，
  新版会找到并**往 a 的原文件里追加**（旧版找不到：“No conversation found”）；`--fork-session` 会换成新的会话 ID。
  所以我们**先把 `<id>.jsonl` 和 `<id>/` 复制到新目录对应的项目目录，再普通地 `--resume <id>`**：Claude 优先用当前项目目录里的那份
  （实测副本从 2 行增长到 27 行，原文件一个字节不变），会话 ID 不变，旧版也能用。复制而不是硬链接（CLI 追加写，硬链接会改到原文件）；
  目标已经有这份时不再复制。项目目录名按新目录的**物理路径**算（POSIX 上先 realpath）：Claude Code 用 `process.cwd()`，
  经符号链接进入的目录（macOS 的 `/tmp` → `/private/tmp`、链接过去的 home 或项目目录）否则会复制到它从不读的地方。root 服务时只复制执行账户自己的普通文件，所有目录从 `/` 开始以 `O_NOFOLLOW` 逐级打开，新建的东西交给执行账户（`sessions.relocate_claude`）。
- **dsh**：`session/resume`、`session/load` 都要求 cwd 和会话记录的一致（`session cwd does not match`），记录在 zstd 压缩的会话文件里，改它太脆弱：**不支持**。
- **Gemini CLI**：`session/load` 只在新目录的项目存储（按 `~/.gemini/projects.json` 的短 ID）里找，换目录找不到；我们的注册表里 Gemini 本来也没开续接。**不支持**。

实现：
- `AgentDef.relocate`（Claude、Codex 为真；自定义 CLI 可在 `agents.custom` 里设），`supports.relocate` 告诉界面。
- `agent_run_open` 带 `resume_id` 且 `workdir` 和会话记录的目录不同（`sessions.same_dir`：规范化、Windows / macOS 不分大小写、解析链接）时：
  不支持的 CLI 返回 `relocate_unsupported`（不再像以前那样悄悄开一个新会话）；Claude 先复制（失败返回 `relocate_failed`，原记录不动）；
  ACP 代理带 `strict_resume`：加载失败就让这次运行失败，而不是开新会话、也不回退到文本方式。成功后在会话元数据里记 `cwd`（带时间），
  CLI 还没写新记录之前列表就显示新目录、不再是 `cwd_missing`。
- 列表的 cwd 取**最近的**记录（Claude 每条记录的 `cwd`，Codex 最后一条 `turn_context`），合并多个文件时取最近写过的那个文件的；
  `cwds` 列出用过的目录，`_workdir_ok` 都认（和以前认会话记录的 cwd 一样的信任程度）。在终端里换过目录的会话也因此不再显示目录不存在。
- 界面：打开这样的会话时，输入框上方写“这个会话原来的目录 X 已不存在”，按钮“选择新目录续接”（Claude、Codex）和“在其他目录新开对话”；
  选好后写“将在 Y 续接这个会话（原目录已不存在，原记录保持不变）”，可以“换一个”。dsh、Gemini 只有“在其他目录新开对话”，并说明会话和原目录绑定。
  经网关模式下换的是运行设备上 CLI 自己的目录，工作上下文不变。

新开的对话（不续接）：直连模式的工作目录就是“目录”里选的那个；没选目录、或经网关操作另一台设备时，CLI 在会话自己的文件夹里启动（§8）。
有会话文件夹之前（0.8.34 及更早）经网关开的会话记录的 cwd 是 HOME：续接时 Claude 照 §19 把记录复制进会话文件夹对应的项目目录；
和目录绑定的 CLI（dsh、Gemini）就留在原来的目录里续接，内部文件和草稿仍然放会话文件夹。

## 20. 斜杠指令

`agents/commands.py`（目录、展开）、`static/ui/slash-menu.js`（菜单、路由，`chat.js` 只接几个钩子）。输入框**第一个字符**是 `/`、光标还在第一个词里时，
输入框上方弹出指令菜单（`role=combobox` / `listbox`）：↑↓ 选择，Enter 执行（没有参数的指令立即执行，有参数的补全成 `/名字 ` 并在输入框上方显示参数提示），
Tab 只补全，Esc 关闭（同一个词不再弹出），输入法正在组字时不处理按键。边输入边按名字过滤（名字或 `:` `-` `_` `.` 后的部分开头匹配优先，其次名字或说明包含）。
分组：**本 CLI 指令**、**Agent Nexus**、**自定义**（带「项目」/「用户」标记）、**技能 / MCP**、**不可用**（灰色，写明原因）。每行一个处理方式标记：

| 标记 | `action` | 发生什么 |
|---|---|---|
| 直通 | `pass` | `/名字 参数` 原样发给 CLI，由它自己执行 |
| 本地 | `local` | Agent Nexus 自己处理（模型选择、新对话、状态等），不调用模型 |
| 调用 | `api` | 调用 CLI 的子命令（第二期：Codex `/review`、`/compact`） |
| 展开 | `expand` | 在运行设备上把提示词模板填好，作为普通消息发送；气泡显示 `/名字 参数`，可展开看实际发出的文字 |
| 不可用 | `unsupported` | 不能选，Enter 只提示原因，什么都不发 |

**看起来像指令的普通消息照常发送**：第一个词不是已知指令（如 `/home/u/x 帮我看看`）时菜单显示“未知指令，按 Enter 作为普通消息发送”，消息原样发出；
`//文字` 把 `/文字` 当作普通文字发出：第一个词像指令名时前面加一个零宽空格（U+200B），CLI 不会把它当成自己的指令执行
（包括我们映射为本地或标成不可用的那些，如 `//config`）；`//home/user/x` 这样的路径原样发出 `/home/user/x`。

### 20.1 各 CLI
| 指令 | Claude Code | Codex | Gemini（ACP） | dsh 和其他 ACP / 文本 / API |
|---|---|---|---|---|
| /model [x]、/effort [x] | 本地：对话设置里的模型 / 思考强度（Claude 的 `/effort`、`/config` 会改用户保存的设置，从不发给 CLI） | 本地 | 本地（/model） | 本地（/model） |
| /new、/status、/rename x、/resume、/stop、/copy | 本地（/resume 打开会话列表） | 本地 | 本地 | 本地 |
| /clear | 直通（`conversation_reset`：分隔线“上下文已清空”，跟随新的会话 ID） | 本地 → 新对话 | 本地 → 新对话 | 本地 → 新对话 |
| /compact | 直通（`status: compacting` → `compact_boundary`：“已压缩（原 N tokens）”，上下文圆环重置） | 不可用：exec 没有压缩，Codex 自动压缩（第二期经 app-server） | 不可用（`/compress` 在 ACP 下不可用） | 不可用 |
| /context、/cost、/usage、/mcp、/review、/init | 直通（CLI 自己的回复是 `model: "<synthetic>"`：显示为「指令输出」，不计用量） | /usage → 状态；/init 展开（Codex 自带的提示词，`agents/assets/codex_init.md`，Apache-2.0，见 THIRD_PARTY_NOTICES）；/review、/mcp、/diff 第二期 | /init 直通 | — |
| /fork | 不可用（暂不支持分叉 Claude 会话） | 本地：分叉继续（§5） | — | — |
| /stats | — | — | 本地 → 状态 | — |
| CLI 自己宣布的指令 | `system/init` 的 `slash_commands`（含技能、MCP prompts、自定义指令）：直通 | — | `available_commands_update`（/memory /extensions /init /restore /about /help）：直通；输出显示为「指令输出」（/init 交给模型，算普通回复） | 代理将来宣布时同 Gemini |
| 只在终端里有的（/theme /vim /login /doctor /permissions /hooks /rewind …） | 不可用：只在终端界面里可用；/memory：headless 下不可用 | 不可用；/goal /approve /ps /experimental：需要 app-server | 不可用 | — |

CLI 宣布的列表（`{type: "commands", source: "cli", names, skills?}` / `{source: "acp", items}`）只在变化时发出，runner 记在 `run.commands`，
重连读（`agent_run_read` 从头读）时一起返回；另外按 (CLI, 执行账户的 home, 目录 `realpath`) 和 (CLI, home, 任意目录) 记下最近一次
（`Runs.commands_seen`，`runner.commands_key`），新对话在 CLI 进程启动前也有这份列表：同一目录原样给；别的目录（或没有项目目录、网关方式）
用任意目录那份，但先去掉宣布它的那个目录自己的项目指令和技能的名字（`commands.project_names`：只在项目里、用户目录里没有同名的），
仓库里的指令名不会出现在别的目录或别的执行账户的对话里。
界面合并：设备的静态目录（`agent_commands`）为底，CLI 的列表替换其中直通的内置项，我们的本地 / 不可用映射和指令文件保留。

### 20.2 自定义指令（运行设备上，只读）
| CLI | 位置 | 处理 |
|---|---|---|
| Claude | `~/.claude/commands/**/*.md`、`<目录>/.claude/commands/**/*.md`（子目录成 `ns:name`）、`.claude/skills/*/SKILL.md` | 直通（Claude 自己展开 `$ARGUMENTS`、`` !`…` ``，受它自己的权限规则约束）；只读 frontmatter 的 `description`、`argument-hint` |
| Codex | `~/.codex/prompts/*.md`（`$CODEX_HOME`），以 `/prompts:<名字>` 调用 | 展开：`$1`..`$9`、`$ARGUMENTS`、`$KEY`（来自 `KEY=value` 参数）、`$$`（字面 `$`） |
| Codex | `~/.codex/skills/*/SKILL.md`、`<目录>/.codex/skills/*/SKILL.md` | 选中后在输入框插入 `$技能名 `，由模型使用 |
| Gemini | `~/.gemini/commands/**/*.toml`、`<目录>/.gemini/commands/**/*.toml` | 展开 `prompt` 的 `{{args}}`；没有 `{{args}}` 时在空行后附上整条指令（Gemini 的规则）；含 `!{…}` 或 `@{…}` 的一律**不可用**（“Agent Nexus 不执行命令或读文件”） |
| dsh、API 模型 | 无 | 只有 Agent Nexus 自己的指令 |

限制：单个文件 ≤ 64 KiB，每个目录最多 200 项，最多 3 层，`realpath` 必须在指令目录里（链接出去的跳过），名字 `[A-Za-z0-9_.:-]{1,64}`；
frontmatter 用简单的 `key: value` 读取，TOML 用 `tomllib`。同名时项目覆盖用户；指令文件不覆盖内置项（Claude 的技能除外，但 `/model` `/effort` `/config` 不行；Codex 的技能是 `$提及`，
和同名的 `/指令` 不冲突，两个都列出）。读文件时再按 `realpath` 打开（不跟随最后一级链接），打开后检查它仍是根目录里的那个文件
（读之前把文件或目录换成链接出去的，读不到）。
经网关操作另一台设备时项目目录不在运行设备上，只列用户目录里的。

### 20.3 展开与安全
- `agent_commands {kind, workdir?, context?, rid?}` → `{kind, family, commands, live?, project}`（记录不带文件路径）；
  `expand: {id, args, sha?}` 返回展开后的文字和 `sha`（项目指令的预览）。展开类的文件记录带 `sha`（文件内容的 SHA-256 前 32 位）。
- `agent_run_open` / `agent_run_send` 带 `command: {id, args}` 时，hub 在运行设备上**重新扫描**，用 `id`（我们自己的句柄：CLI、范围、名字）
  找到模板、检查 `realpath` 仍在根目录里，再一次性替换参数（一个正则，参数里的 `$1` 不会再被替换），结果 ≤ 100 KiB；
  发给 CLI 的是展开后的文字，`user` 事件 `text` 是 `/名字 参数`、`expanded` 是展开文字，会话标题也用 `/名字 参数`。客户端给的路径、模板或 `shown` 都被忽略。
  `command.sha`（客户端列出或预览时的内容哈希）和文件现在的不同时拒绝（`command_changed`：“指令文件在预览之后改过了”），界面随即重新读取目录。
- 指令文件里的任何东西都不执行：Codex 只做文字替换，Gemini 的 `!{}` / `@{}` 不可用，Claude 的文件交给 Claude 在它自己的权限下处理。
- 项目里的指令是仓库内容：标「项目」，第一次在某个目录用某个项目指令时先弹出展开后的全文确认（按设备、CLI、目录、名字和内容哈希记在
  `chatStore.slashSeen`）：文件变了（`git pull`、切分支）就再确认一次；发送时带上确认过的哈希，所以发出去的就是确认过的文字。
- 发送前要等目录（缓存 30 秒，经中继可能要一会儿）和预览：这期间再按 Enter 什么都不发。切换 CLI、目录、设备或运行时菜单清空旧目录（`slash.reset()`），
  不会先显示上一个 CLI 的指令。

## 21. 输入框与发送队列

`static/ui/send-queue.js`（纯状态，没有 DOM）+ `chat.js`。只在界面里，设备端不变。

- **一个按钮**：框里只有文字和右下角的圆按钮。没在运行时是「发送」（↑，没写东西时灰掉）；一轮正在运行、框里没写东西时是「停止」（■，
  走原来的 `agent_run_stop`）；一轮正在运行、框里写了东西或带了附件时是「加入队列」（↑ 加一个黄点，title「加入队列（Enter）：这一轮结束后发送」）。
  Enter 发送 / 加入队列，Shift+Enter 换行，输入法组字时的 Enter 不算（和原来一样）；占位文字和 title 跟着说「写下的消息会加入队列」/「Enter 加入队列」。
- **队列**：一轮运行时写的消息进队列，显示在输入框上方，每条一行：序号、第一行文字（没文字时「N 个附件」）、附件数，
  按钮「立即发送」「编辑」（放回输入框，接在框里已有文字后面，附件也放回）「删除」（附件随之从设备上删掉）。
  运行中输入的本地指令（/stop、/model、/effort、/status 等）和不可用的指令不进队列，马上执行或提示（按当时的指令目录判断）；
  其余斜杠指令（直通、模板）排队，发出时才走 §20 的路由（项目指令那时才弹预览）。斜杠指令正在取目录或预览时轮到的排队消息放回最前面，
  那条指令处理完、run 空闲就接着发，不会卡住。
- **自动发送**：一轮正常结束（`idle` / `done`）、没有待审批或待回答的 ask 时，队列里第一条自动发出；它那一轮结束后再发下一条，一次一条。
  最后一个审批 / ask 回答完、run 已空闲时也会接着发。
- **立即发送**：这条移到最前面。一轮在运行时先停止这一轮（同一条停止路径），停下来（`stopped`）后马上发它，排在其余消息前面；
  这次停止不会让队列暂停，也不等被停下那一轮留下的审批卡片。run 空闲时直接发。
- **暂停**：一轮失败（`failed`）或被停止（主人点了停止，或在别处停的），队列暂停，上方显示「队列已暂停 · 已停止 / 上一轮失败　▷ 继续」，
  不会盲目接着发；对话进程关闭时（「对话进程已关闭」）、离开这个会话期间那一轮结束了（不知道是怎么结束的）也暂停。点「继续」或某条的「立即发送」恢复。
  排队的消息发送失败（设备拒绝、模型检查没通过等）时放回最前面并暂停。框里直接发消息不受暂停影响。
- **范围**：每个对话一个队列，只在内存里，同一个窗口切换会话再回来还在（按 run、会话和新对话自己的键找到同一个队列；新对话有了 run 和会话 id 后还是那一个），
  重新载入页面后不保留。
