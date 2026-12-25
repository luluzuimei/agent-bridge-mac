# Agent Bridge Mac — 手机远程控制 Mac + 十 Agent 派发桥

用手机（或任何能发 HTTP 请求的 AI 助手）远程控制你的 Mac，并把任务派发给本机运行的十个 Agent：**Codex、WorkBuddy（CodeBuddy）、DeepSeek Harness（dsh）、Grok、Gemini CLI、Antigravity（agy）、豆包桌面端（doubao）、Claude Code CLI（claude）、Devin CLI（devin）、阿里云百炼 CLI（bailian / bl）**。派发的对话会进入各 Agent 自己的会话历史；百炼没有服务端会话时，续聊由桥注入上文并标明 `conversation=simulated`。

## 功能

- **Agent 派发**：派任务、续聊同一会话、取消、查看历史对话、额度/用量（Codex 官方 rate_limits；其余 Agent 给出实际可查的本地统计或如实的“未知/无接口”说明）
- **豆包桌面端**：通过 macOS Accessibility 驱动已登录的豆包桌面 App（无需额外账号/API Key；需要给桥/Python 辅助功能权限）；会话出现在豆包侧栏
- **Claude Code CLI**：通过 `claude -p --output-format stream-json` 派发与 `--resume` 续聊；需本机已登录 Claude Code
- **Devin CLI**：通过 `devin -p --prompt-file` 派发（`-p` 即 `--print`）。默认 `--permission-mode dangerous`（桥的 `sandbox=full`）和模型 `claude-opus-5-6-medium`（请求里的 `model` 或环境变量 `DEVIN_MODEL` 可覆盖）。续聊用 `--resume <session_id>`。工作目录是任务的 `cwd`。代理由 `~/.local/bin/devin` wrapper 注入 `127.0.0.1:7897`。
- **百炼 CLI（bailian）**：`bl` 2.27.1 没有本地持久对话。自然语言走 `bl text chat`（默认模型 `qwen-flash`，可用请求里的 `model` 或 `BAILIAN_CHAT_MODEL` 覆盖）；`reply` 把桥里保存的上文重新放进同一次请求，并标明 `conversation=simulated`。以 `bl` 子命令开头的派发会原样执行并返回输出。桥不创建托管 Agent，也不猜测 `flow-agent` 的 app id。
- **手机遥控 Mac**：截屏、打开 App/网址/文件、查电量/磁盘/进程、音量/亮度/锁屏/休眠、剪贴板读写、弹通知、任意终端命令
- **文件**：按文件名查找、拉文件到手机（≤20MB）、上传文件到 Mac
- **合盖不睡开关**：配合 `sudo pmset -a disablesleep` 免密授权，远程开关合盖模式
- **开机自启 + 断线重连**：LaunchAgent 常驻，SSH 反向隧道穿透到你的服务器，公网 HTTPS 访问

## 架构

```
手机 / AI 助手 ──HTTPS──> 你的服务器 nginx /agent-bridge/ ──SSH反向隧道──> Mac 127.0.0.1:8810 桥服务 ──> 十个 Agent（含豆包桌面端 / Claude Code CLI / Devin CLI / 百炼 CLI）
```

桥服务是零依赖 Python 标准库实现，Bearer Token 鉴权，任务记录落盘。每个任务单独一个线程和 CLI 进程：不同 Agent 并行，同一个 Agent 的多个新任务也并行，各自独立会话。只有续聊同一会话的 `reply` 按提交顺序执行，避免后一轮盖过前一轮。HTTP 接口不变。重启时，磁盘上仍是 `queued` 的任务会重新开始（同一会话的 reply 仍按创建时间排队）；`running` 表示上次进程已经不在，记为 `interrupted`。所以重启生产桥要等没有 `running` 的任务，排队中的任务不会丢。豆包桌面端只有一个窗口，两个驱动进程可能抢同一个界面，这是 App 的限制，桥不再为此把别的任务串行化。

## 快速开始

```bash
git clone https://github.com/luluzuimei/agent-bridge-mac.git
cd agent-bridge-mac
./install-autostart.sh /Users/你的用户名
```

安装后 Token 在 `~/.agent-bridge/token`。本地验证：

```bash
curl http://127.0.0.1:8810/health
curl -H "Authorization: Bearer $(cat ~/.agent-bridge/token)" http://127.0.0.1:8810/status
```

公网访问：在你的服务器上配 nginx 反代 + SSH 反向隧道（`run-forever.sh` 里把 `YOUR_SERVER_IP` 换成你的服务器，并生成 `~/.ssh/agent-bridge-tunnel` 密钥，服务器端用 `restrict,port-forwarding,permitlisten` 限制转发端口）。

## API 一览

| 接口 | 说明 |
|---|---|
| `GET /health` | 健康检查（免鉴权） |
| `GET /status` | 十个 Agent 的路径/版本/可见性、允许根目录、任务列表（`devin` 与 `bailian` 另含登录状态） |
| `POST /tasks` | 派发任务 `{agent, cwd, prompt, sandbox, model}` |
| `GET /tasks/<id>` | 查任务状态与回复 |
| `POST /tasks/<id>/reply` | 续聊同一会话 |
| `POST /tasks/<id>/cancel` | 取消任务 |
| `GET /sessions?agent=codex` | 历史对话列表（`doubao` 读桌面端侧栏，`claude` 读 `~/.claude/projects`，`devin` 读 `~/.local/share/devin/cli/sessions.db`，`bailian` 读桥上保存的轮次） |
| `GET /usage` | 用量与各 Agent 可查额度（查不到的明确标注未知/无接口） |
| `GET /find?q=关键词` | 在 Mac 上找文件 |
| `GET /file?path=` | 拉文件（base64） |
| `POST /admin/mac` | 遥控动作 `{action: screenshot/open/sysinfo/volume/lock/sleep/clipboard_get/notify/exec/...}` |

## 演示

真实使用场景（2026-12-24 凌晨实测）：

- 手机一句话让 Mac 截屏、锁屏、查电量磁盘
- 合盖模式远程开关，合盖状态下桥不断、工作台网页照常访问
- 派任务给 dsh 并收到回复，Codex 剩余额度实时可查
- 本地剪辑工作台通过隧道透传，手机浏览器实时看效果

## 安全说明

- Token 只通过安全渠道传递，不要写进代码或聊天记录
- 允许根目录在安装时指定；给整个用户目录等于开放全部文件，Agent 读取的内容会发给模型服务商
- 完整权限模式下 Agent 可修改文件，派发指令时请限定范围
- 服务器隧道密钥务必用 `permitlisten` 限制只能转发指定端口

## 豆包 / Claude 接入说明

- **豆包（`doubao`）**：消费级豆包桌面 App 没有官方 CLI 或公开 API。桥使用 `doubao_driver.py`（macOS Accessibility + Quartz 键盘事件）驱动 `/Applications/Doubao 2.app`（或 `Doubao.app`）：
  - 前提：豆包桌面 App 已安装并已登录；运行桥的 Python 需要「辅助功能」权限；需要 `pyobjc-framework-Quartz`、`pyobjc-framework-Cocoa`（本仓库的 mac 鼠标键盘控制也复用 `~/.agent-bridge/venv`）。
  - 桥会新建对话、填入输入框、点击发送并轮询回复；`reply` 按会话标题切回侧栏历史对话续聊；`sessions`/`session` 读取侧栏会话；`cancel` 会结束驱动进程。
  - 如果存在共享记忆库 `~/Projects/agent-memory/`，派发给 `doubao` 时会自动注入最新 `handoff/*-latest.md` 与 `USER.md` 摘要（桌面聊天没有本地文件读取工具）；也可在 `~/Doubao/AGENTS.md` / `~/Doubao/skills/agent-memory/SKILL.md` 放置共享记忆规则。
  - 限制：GUI 自动化依赖当前豆包界面结构，App 大更新后可能需要调整文案选择器；操作期间会短暂切到豆包窗口，结束后恢复原前台 App。
- **Claude（`claude`）**：若本机有 Claude Code CLI（`claude` 在 PATH 中，或 `~/.local/bin/claude` 包装脚本指向已有 CLI），桥直接使用 `claude -p --output-format stream-json --verbose`，全权限模式加 `--dangerously-skip-permissions`，新会话 `--session-id`、续聊 `--resume <session-id>`，会话文件在 `~/.claude/projects/`。
  - 前提：CLI 已登录 Claude Code（交互式运行 `claude` 后 `/login`，或使用本机已有登录态）。桥不读取/不保存任何凭据。
  - 若派发返回 `Not logged in · Please run /login`，说明本机 CLI 尚未登录；登录后无需重启桥即可使用。
- **Devin（`devin`）**：本机已安装并登录 Devin CLI（`~/.local/bin/devin`）时，桥使用 `devin -p --prompt-file <文件> --permission-mode dangerous --model <uid> --process-model in-process`。
  - `-p` 就是 `--print`。默认模型是 `claude-opus-5-6-medium`。单次请求的 `model` 优先；未传时可用环境变量 `DEVIN_MODEL` 覆盖默认值。2026-12-25 本机 Free 账号直接调用该默认模型时，CLI 返回 `Upgrade to Pro to access this model`；桥仍按请求保留这个默认值，需要时在单次任务里传 `model` 覆盖。
  - `sandbox=full`（桥的默认）对应 `--permission-mode dangerous`；`workspace-write` 对应 `accept-edits`；`read-only` 对应 `normal`。
  - 任务 `cwd` 作为子进程工作目录。新会话 id 从 `sessions.db` 里本次新增、且工作目录匹配的行读取；`reply` 使用 `--resume`（即 `-r`）。`-c` 只会续当前目录最近一次会话，桥不用它，避免串到别的会话。
  - 若存在共享记忆库 `~/Projects/agent-memory/`，派发时把 `USER.md` 摘要和最新一份他人 `handoff/*-latest.md` 注入提示词。任务结束后桥写回 `log/`、`projects/agent-bridge.md`、`handoff/devin-latest.md`，并在共享库本地 commit，不 push。
  - 超时或非零退出写入任务的 `status`（`timeout` / `failed`）和 `error`，不把失败说成成功。
  - `/status` 显示 `--version` 以及登录是否成功（不返回账号标识）。`/usage` 只读 `auth status` 里的 plan/tier，以及本地会话行上能解析到的 token 数字；没有额度接口时 `quota.available=false`，不编造剩余额度。
  - `~/.local/bin/devin` 是代理 wrapper：导出 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`（默认 `http://127.0.0.1:7897`）后 exec 真实二进制。桥不保存凭据。规则在 `~/.devin/global_rules.md`。
- **百炼（`bailian`，别名 `bl`）**：调用本机 `bl`（`~/.local/npm-global/bin/bl`）。`bl --help` 里没有本地常驻对话命令。
  - 自然语言派发执行 `bl text chat --messages-file ... --model qwen-flash --no-stream --output json --quiet --enable-search false --enable-thinking false`。这是一次模型调用，按量计费；默认不用 CLI 自带的 `qwen4-max`，避免无意走高价模型。
  - `reply` 续的是桥自己的 `session_id`。百炼这次请求没有服务端 session，桥把上一轮用户原文和回复放进同一次 `messages`，任务字段 `conversation` 为 `simulated`。
  - `flow-agent call --session-id` 和 `managed-agent session run/send` 是服务端会话，但分别要已有的 app id 或 `agents.yaml`。桥不创建应用、不猜测 id。用户把完整 `bl` 子命令写进 `prompt`（或以 `bl ` 开头）时，桥原样执行并返回输出。
  - 桥拒绝会碰凭据的命令：`auth login/logout/generate-access-token`、`config set`、`managed-agent destroy`、`managed-agent vault credential`，以及 `--api-key`、`--verbose`。
  - 百炼走直连，不套用 Devin/Grok 的本地代理。`/usage` 读 `bl benefit free-tier`；命令失败就写失败原因，不编造余量。
  - 记忆注入和写回与 Devin 相同，交接单是 `handoff/bailian-latest.md`。规则文件在 `~/.bailian/AGENTS.md`（`bl` 不会自动加载它，桥在自然语言派发时注入同一套规矩）。

## License

MIT
