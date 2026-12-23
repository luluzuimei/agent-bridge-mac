# Agent Bridge Mac — 手机远程控制 Mac + 三 Agent 派发桥

用手机（或任何能发 HTTP 请求的 AI 助手）远程控制你的 Mac，并把任务派发给本机运行的三个 AI 编程 Agent：**Codex、WorkBuddy（CodeBuddy）、DeepSeek Harness（dsh）**。派发的对话会真实出现在每个 Agent 自己的 App 里，可以续聊。

## 功能

- **Agent 派发**：派任务、续聊同一会话、取消、查看历史对话、额度/用量（Codex 官方 rate_limits）
- **手机遥控 Mac**：截屏、打开 App/网址/文件、查电量/磁盘/进程、音量/亮度/锁屏/休眠、剪贴板读写、弹通知、任意终端命令
- **文件**：按文件名查找、拉文件到手机（≤20MB）、上传文件到 Mac
- **合盖不睡开关**：配合 `sudo pmset -a disablesleep` 免密授权，远程开关合盖模式
- **开机自启 + 断线重连**：LaunchAgent 常驻，SSH 反向隧道穿透到你的服务器，公网 HTTPS 访问

## 架构

```
手机 / AI 助手 ──HTTPS──> 你的服务器 nginx /agent-bridge/ ──SSH反向隧道──> Mac 127.0.0.1:8810 桥服务 ──> Codex / WorkBuddy / dsh
```

桥服务是零依赖 Python 标准库实现，Bearer Token 鉴权，任务记录落盘，重启自动恢复。

## 快速开始

```bash
git clone https://github.com/zyc18359076247-collab/agent-bridge-mac.git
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
| `GET /status` | Agent 版本、根目录、任务列表 |
| `POST /tasks` | 派发任务 `{agent, cwd, prompt, sandbox}` |
| `GET /tasks/<id>` | 查任务状态与回复 |
| `POST /tasks/<id>/reply` | 续聊同一会话 |
| `POST /tasks/<id>/cancel` | 取消任务 |
| `GET /sessions?agent=codex` | 历史对话列表 |
| `GET /usage` | 用量与 Codex 剩余额度 |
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

## License

MIT
