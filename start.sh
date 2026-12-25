#!/bin/bash
# Usage: ./start.sh ~/你的项目目录 [更多目录...]
set -e
cd "$(dirname "$0")"
if [ $# -eq 0 ]; then
  echo "用法: ./start.sh ~/你的项目目录 [更多项目目录...]"
  echo "只允许 Muse 派 Codex 在这些目录里干活，别传整个家目录。"
  exit 1
fi
for a in codex codebuddy dsh grok gemini agy claude devin bl; do command -v $a >/dev/null && echo "found: $a" || echo "missing: $a (装了再重启桥即可；dsh 也可走 npx)"; done
[ -d /Applications/DoubaoWork.app ] && echo "found: DoubaoWork.app" || echo "missing: /Applications/DoubaoWork.app (豆包工作桌面端；安装并登录后 doubao-work 可用)"
command -v python3 >/dev/null || { echo "没找到 python3"; exit 1; }
ROOTS=()
for d in "$@"; do ROOTS+=(--root "$d"); done
python3 agent_bridge.py --port 8810 "${ROOTS[@]}" &
BRIDGE_PID=$!
trap "kill $BRIDGE_PID 2>/dev/null" EXIT INT TERM
sleep 1
echo ""
echo "桥已启动。正在开隧道（localtunnel），下面会打印一个 https 地址，把它发给 Muse。"
echo "token 不要发在聊天里：Muse 会给你安全入口，你用这条命令复制后粘贴进去："
echo "  tr -d '\\n' < ~/.agent-bridge/token | pbcopy"
echo ""
if command -v lt >/dev/null; then
  lt --port 8810
else
  npx -y localtunnel --port 8810
fi
