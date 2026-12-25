# Agent Bridge Mac 完整使用教程

让 Muse（或任何能发 HTTP 请求的 AI）远程操控你的 Mac：派活给 Codex / WorkBuddy / DeepSeek Harness / Grok / Gemini / Antigravity / 豆包工作桌面端 / Claude Code / Devin CLI、读它们的历史对话、找文件拉回手机、截屏、**鼠标键盘直接操控**、**手机实时看屏幕点哪哪点**、锁屏休眠。手机上发一句话，电脑自己干活。

## 一、它是什么

一个跑在你 Mac 上的小桥（纯 Python 标准库，零依赖起步）：

```
手机 Muse ──HTTPS──> 你的服务器(nginx) ──SSH反向隧道──> Mac 桥(127.0.0.1:8810)
                                                              ├─ 十个 Agent 派发（含豆包工作桌面端 / Claude Code / Devin CLI）
                                                              ├─ 文件查找/读取/上传
                                                              ├─ 截屏 / 鼠标键盘操控 / 实时屏幕页
                                                              └─ 系统控制(音量/锁屏/休眠/剪贴板…)
```

桥只监听本机 127.0.0.1，外网访问靠你自己的服务器做 SSH 反向隧道转发，所有接口要 Bearer token 鉴权。

## 二、准备

- Mac（Apple Silicon/Intel 均可），装好要用的 Agent：Codex、WorkBuddy（codebuddy）、DeepSeek Harness（dsh）、Grok、Gemini CLI、Antigravity（agy）、Claude Code CLI、Devin CLI、豆包工作桌面端（`/Applications/DoubaoWork.app`，需已登录）；装几个用几个
- 一台有公网 IP 的服务器（转发用，1 核 1G 就够），装 nginx
- 鼠标键盘操控与豆包工作 GUI 驱动需要：`python3 -m venv ~/.agent-bridge/venv && ~/.agent-bridge/venv/bin/pip install pyobjc-framework-Quartz pyobjc-framework-Cocoa`
- 系统设置 → 隐私与安全性 → **辅助功能**和**屏幕录制**，给终端/Python 授权（不授权点不动、截不了屏）

## 三、安装（Mac 上）

```bash
git clone https://github.com/luluzuimei/agent-bridge-mac.git
cd agent-bridge-mac
bash install-autostart.sh /Users/你的用户名
```

这一条命令会：把桥装到 `~/.agent-bridge/app/`、生成 token（`~/.agent-bridge/token`，600 权限）、注册 LaunchAgent 开机自启、启动桥+隧道守护。参数是允许访问的根目录，可以传多个；传整个用户目录就是全盘可达（慎重，AI 读到的文件内容会发给模型服务商）。

验证：`curl http://127.0.0.1:8810/health` 返回 `{"ok": true}` 即成功。

## 四、服务器转发（一次性）

1. Mac 生成隧道专用钥匙：`ssh-keygen -t ed25519 -f ~/.ssh/agent-bridge-tunnel -N ""`
2. 把公钥加到服务器 `~/.ssh/authorized_keys`，**务必加限制**，只允许转发指定端口：
   ```
   restrict,port-forwarding,permitlisten="127.0.0.1:18810",command="/bin/false" ssh-ed25519 AAAA...你的公钥
   ```
3. nginx 加转发（在你的域名 server 块里）：
   ```nginx
   location /agent-bridge/ {
       proxy_pass http://127.0.0.1:18810/;
       proxy_set_header Host $host;
       proxy_read_timeout 300s;
   }
   ```
   `nginx -t && nginx -s reload`
4. 改 `run-forever.sh` 里的服务器地址为你自己的，重启桥。外网验证：`curl https://你的域名/agent-bridge/health`

没有服务器也可以用 localtunnel/cloudflared 等隧道工具把 8810 暴露出去，原理一样。

## 五、接入 Muse

在 Muse 里把桥注册成自定义连接器：主机填你的域名，token 通过安全录入填 `~/.agent-bridge/token` 的内容（不要把 token 发在聊天里）。之后直接跟 Muse 说话就行：

- 「让 Codex 把这个项目上传 GitHub」
- 「找一下我电脑上那个剪辑工作台文件发我」
- 「截个屏看看电脑现在什么样」
- 「点一下右上角那个按钮」「帮我把电脑休眠」

## 六、实时屏幕页（手机看+点）

浏览器打开（token 换成你自己的）：

```
https://你的域名/agent-bridge/screen?t=你的token
```

- 实时画面逐帧刷新（约 2-3 帧/秒，iPhone Safari 可用）
- **点一下**=左键单击，**长按**=右键，**滑动**=拖拽，**双击**=双击
- 底部栏：输入文字回车发送、回车/Esc/Tab/退格、⌘C/⌘V、上下滚动
- ⚠️ 这个链接等于你电脑的遥控器，**绝不能发给别人**；泄露了就删 `~/.agent-bridge/token` 重启桥换新 token

## 七、接口一览（自己写脚本也能调）

全部要 `Authorization: Bearer <token>`（屏幕页用 `?t=`）：

| 接口 | 说明 |
|---|---|
| `GET /health` | 健康检查（免鉴权） |
| `GET /status` | 十个 agent 版本/可见性 + 任务列表（doubao-work 给出客户端版本/驱动/Python；devin、bailian 含登录状态） |
| `POST /tasks` | 派发任务 `{agent, cwd, prompt, sandbox}`，sandbox: read-only/workspace-write/full |
| `GET /tasks/<id>` | 查任务状态和回复 |
| `POST /tasks/<id>/reply` | 续同一会话追问 |
| `POST /tasks/<id>/cancel` | 取消任务 |
| `GET /sessions[?agent=]` | 历史对话列表（十个 agent，含 doubao-work/claude/devin/bailian；doubao-work 读豆包工作侧栏） |
| `GET /usage` | 用量 + 可查额度（查不到标注未知） |
| `GET /find?q=关键词` | 按文件名找文件 |
| `GET /file?path=` | 读文件（≤20MB，base64） |
| `POST /admin/mac` | 系统/操控动作，见下 |
| `GET /screen?t=` | 实时屏幕页 |

`/admin/mac` 的 action：`screenshot` 截屏、`click/double_click/right_click/move/drag/scroll` 鼠标（坐标是逻辑像素，Retina 截图像素÷2）、`type` 打字、`key` 按键（keycode+modifiers）、`open` 打开 App/网址/文件、`upload` 上传文件、`sysinfo` 电池/磁盘/负载、`volume/brightness` 音量亮度、`lock` 锁屏、`sleep` 休眠、`kill` 杀进程、`trash` 清废纸篓、`clipboard_get/set` 剪贴板、`notify` 发通知、`exec` 执行 shell 命令。

## 八、使用规矩（血泪经验）

1. **派发烧的是你自己的 agent 额度**。让 AI 助手「你说发才发」，别让它自己乱派探查任务。
2. **完整权限（full）能改整个用户目录**，派发指令里把范围钉死（只改哪个项目、不碰什么）。
3. 桥重启会打断正在跑的任务（标记 interrupted），重派即可；**网络断了隧道会自动重连**，不用手动修。
4. Mac 睡眠/合盖/关机桥就断。想合盖不断：`sudo pmset -a disablesleep 1`（注意散热和电量）；锁屏和息屏不断桥。
5. Codex 如果走 CC Switch 之类的本地代理，代理挂了 Codex 就 502——给代理也加个开机自启。
6. token、API key 不要发在聊天里；发过就轮换。
7. 每个项目干完活自动 commit+push，手机上也能看到最新代码。

## 九、卸载

```bash
launchctl bootout gui/$(id -u)/site.sybst.agent-bridge
rm ~/Library/LaunchAgents/site.sybst.agent-bridge.plist
rm -rf ~/.agent-bridge
```

服务器上删掉 nginx 的 `/agent-bridge/` 段和 authorized_keys 里那把隧道钥匙即可。
