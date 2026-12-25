# Agent Bridge Mac — 手机远程控制 Mac + 十 Agent 派发桥

用手机（或任何能发 HTTP 请求的 AI 助手）远程控制你的 Mac，并把任务派发给本机运行的十个 Agent：**Codex、WorkBuddy（CodeBuddy）、DeepSeek Harness（dsh）、Grok、Gemini CLI、Antigravity（agy）、豆包工作 API 版（doubao-work）、Claude Code CLI（claude）、Devin CLI（devin）、阿里云百炼 CLI（bailian / bl）**。派发的对话会进入各 Agent 自己的会话历史；`doubao-work` 与百炼没有服务端会话时，续聊由桥注入上文并标明 `conversation=simulated`。

## 功能

- **Agent 派发**：派任务、续聊同一会话、取消、查看历史对话、额度/用量（Codex 官方 rate_limits；其余 Agent 给出实际可查的本地统计或如实的“未知/无接口”说明）
- **豆包工作（`doubao-work`，API 版兜底）**：真正的豆包工作桌面客户端 `/Applications/DoubaoWork.app`（`com.work.pc.doubao` 2.42.17）已安装但停在登录弹窗（飞书/手机号/扫码，当前未登录）；桥注册 `doubao-work` 走火山方舟 API（`doubao-seed-2-1-lite-260915`）派活+读回复+写共享记忆。**这是 API 版，不是客户端 GUI 版**，详见下方接入说明。
- **Claude Code CLI**：通过 `claude -p --output-format stream-json` 派发与 `--resume` 续聊；需本机已登录 Claude Code
- **Devin CLI**：通过 `devin -p --prompt-file` 派发（`-p` 即 `--print`）。默认 `--permission-mode dangerous`（桥的 `sandbox=full`）和模型 `claude-opus-5-6-medium`（请求里的 `model` 或环境变量 `DEVIN_MODEL` 可覆盖）。续聊用 `--resume <session_id>`。工作目录是任务的 `cwd`。代理由 `~/.local/bin/devin` wrapper 注入 `127.0.0.1:7897`。
- **百炼 CLI（bailian）**：`bl` 2.27.1 没有本地持久对话。自然语言走 `bl text chat`（默认模型 `qwen-flash`，可用请求里的 `model` 或 `BAILIAN_CHAT_MODEL` 覆盖）；`reply` 把桥里保存的上文重新放进同一次请求，并标明 `conversation=simulated`。以 `bl` 子命令开头的派发会原样执行并返回输出。桥不创建托管 Agent，也不猜测 `flow-agent` 的 app id。
- **手机遥控 Mac**：截屏、打开 App/网址/文件、查电量/磁盘/进程、音量/亮度/锁屏/休眠、剪贴板读写、弹通知、任意终端命令
- **文件**：按文件名查找、拉文件到手机（≤20MB）、上传文件到 Mac
- **合盖不睡开关**：配合 `sudo pmset -a disablesleep` 免密授权，远程开关合盖模式
- **开机自启 + 断线重连**：LaunchAgent 常驻，SSH 反向隧道穿透到你的服务器，公网 HTTPS 访问

## 架构

```
手机 / AI 助手 ──HTTPS──> 你的服务器 nginx /agent-bridge/ ──SSH反向隧道──> Mac 127.0.0.1:8810 桥服务 ──> 十个 Agent（含豆包工作 API 版 / Claude Code CLI / Devin CLI / 百炼 CLI）
```

桥服务是零依赖 Python 标准库实现，Bearer Token 鉴权，任务记录落盘。每个任务单独一个线程和 CLI 进程：不同 Agent 并行，同一个 Agent 的多个新任务也并行，各自独立会话。只有续聊同一会话的 `reply` 按提交顺序执行，避免后一轮盖过前一轮。HTTP 接口不变。重启时，磁盘上仍是 `queued` 的任务会重新开始（同一会话的 reply 仍按创建时间排队）；`running` 表示上次进程已经不在，记为 `interrupted`。所以重启生产桥要等没有 `running` 的任务，排队中的任务不会丢。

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
| `GET /status` | 十个 Agent 的路径/版本/可见性、允许根目录、任务列表（`doubao-work` 标明 API 兜底与客户端登录状态；`devin`/`bailian` 另含登录状态） |
| `POST /tasks` | 派发任务 `{agent, cwd, prompt, sandbox, model}` |
| `GET /tasks/<id>` | 查任务状态与回复 |
| `POST /tasks/<id>/reply` | 续聊同一会话 |
| `POST /tasks/<id>/cancel` | 取消任务 |
| `GET /sessions?agent=codex` | 历史对话列表（`claude` 读 `~/.claude/projects`，`devin` 读 `~/.local/share/devin/cli/sessions.db`，`bailian` 与 `doubao-work` 读桥上保存的轮次） |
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

## 豆包工作 / Claude 接入说明

- **豆包工作（`doubao-work`，API 版，非客户端版）**：
  - 真正的豆包工作桌面客户端已安装：`/Applications/DoubaoWork.app`，Bundle ID `com.work.pc.doubao`，版本 `2.42.17`（由 `www.doubao.com/service/settings/v3/?device_platform=web&brand=doubaowork&aid=1044603` 的官方下载清单取得）。客户端需要登录：飞书一键登录 / 手机号登录 / 扫码登录（打开豆包或飞书 App）；当前停在登录弹窗，**未登录**，因此客户端 GUI 自动化派活暂不可用（`~/Library/Application Support/DoubaoWork` 是 Chromium 本地 profile，未登录读不到任务记录）。
  - 为满足「桥能真正派活并读回结果」，桥把 `doubao-work` 注册为**火山方舟 API 兜底版**：`doubao_work_ark.py` 调 `https://ark.cn-beijing.volces.com/api/v3/chat/completions`，默认模型 `doubao-seed-2-1-lite-260915`（账户已开通的 doubao-seed chat 模型；可用请求里的 `model` 或环境变量 `DOUBAO_WORK_ARK_MODEL` 覆盖）。`/status` 里明确标注 `mode=api-fallback`、`api_version=true`、`not_client`。
  - API Key 从环境变量 `ARK_API_KEY` 或 `~/.muse/ark.env` 读取；桥不返回、不记录 key。`/status` 的 `available` 取决于脚本存在且 key 已配置。
  - `reply` 续聊由桥重放上文并在同一次请求里带上，任务字段 `conversation=simulated`；`sessions`/`session` 读桥保存的轮次（`GET /sessions/doubao-work/<id>`）。
  - 记忆：派发时注入最新 `handoff/*-latest.md` 与 `USER.md` 摘要；任务结束桥写回 `log/`、`projects/agent-bridge.md`、`handoff/doubao-work-latest.md` 并本地 commit（不 push）。API 版没有本地文件/工具能力，不能声称已读写文件。
  - 成本量级：`doubao-seed-2-1-lite` 公开列表价约输入 ¥0.8 / 百万 tokens、输出 ¥2.7 / 百万 tokens（缓存命中 ¥0.16 / 百万）；默认 `thinking=disabled`。实测含共享记忆上下文（约 1.4k 输入 + 50 输出）约 **¥0.0012/次**；一般短任务约 ¥0.001–0.02 量级，实际以火山方舟账单为准。任务返回 `usage` 与 `cost_estimate_cny`。
  - 旧的消费级豆包桌面端 `doubao`（`doubao_driver.py` GUI 自动化）已从桥注册表移除；`doubao_driver.py` 文件仅作为遗留保留在仓库，不再注册。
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
