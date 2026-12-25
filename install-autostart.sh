#!/bin/bash
# Usage: ./install-autostart.sh ~/项目目录 [更多目录...]
# Installs a LaunchAgent: starts at login, restarts on crash, fixed tunnel subdomain.
set -e
cd "$(dirname "$0")"
if [ $# -eq 0 ]; then
  echo "用法: ./install-autostart.sh ~/项目目录 [更多项目目录...]"
  exit 1
fi
mkdir -p "$HOME/.agent-bridge/app" "$HOME/.agent-bridge/logs" "$HOME/Library/LaunchAgents"
cp agent_bridge.py doubao_driver.py doubao_work_ark.py run-forever.sh "$HOME/.agent-bridge/app/"
chmod +x "$HOME/.agent-bridge/app/run-forever.sh"
: > "$HOME/.agent-bridge/roots.txt"
for d in "$@"; do
  (cd "$d" && pwd) >> "$HOME/.agent-bridge/roots.txt"
done
python3 - <<'PY'
import os, plistlib
home = os.path.expanduser("~")
plist = {
    "Label": "com.example.agent-bridge",
    "ProgramArguments": ["/bin/bash", f"{home}/.agent-bridge/app/run-forever.sh"],
    "RunAtLoad": True,
    "KeepAlive": True,
    "StandardOutPath": f"{home}/.agent-bridge/logs/launchd.log",
    "StandardErrorPath": f"{home}/.agent-bridge/logs/launchd.log",
}
with open(f"{home}/Library/LaunchAgents/com.example.agent-bridge.plist", "wb") as f:
    plistlib.dump(plist, f)
print("plist written")
PY
launchctl bootout "gui/$(id -u)/com.example.agent-bridge" 2>/dev/null || true
# kill orphans from previous installs so port/subdomain are free
pkill -f "agent_bridge.py --port 8810" 2>/dev/null || true
pkill -f "localtunnel --port 8810" 2>/dev/null || true
pkill -f "lt --port 8810" 2>/dev/null || true
sleep 2
for i in 1 2 3 4 5; do
  if launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.example.agent-bridge.plist" 2>/dev/null; then
    break
  fi
  echo "bootstrap 第 $i 次失败，2 秒后重试"
  sleep 2
done
launchctl print "gui/$(id -u)/com.example.agent-bridge" >/dev/null 2>&1 || { echo "服务没注册上，请把上面输出发给噜妹"; exit 1; }
sleep 6
echo "已安装开机自启。固定地址: https://yczhang-agent-bridge.loca.lt"
echo "日志: ~/.agent-bridge/logs/  卸载: launchctl bootout gui/\$(id -u)/com.example.agent-bridge && rm ~/Library/LaunchAgents/com.example.agent-bridge.plist"
curl -s -m 10 https://yczhang-agent-bridge.loca.lt/health || echo "隧道还没起来，等几秒再 curl 上面地址 /health"
echo ""
