#!/bin/bash
# Runs bridge + fixed-subdomain tunnel, restarting whichever dies.
# Roots are read from ~/.agent-bridge/roots.txt (one absolute path per line).
export PATH="$HOME/.local/npm-global/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
APP="$HOME/.agent-bridge/app"
SUBDOMAIN="${AGENT_BRIDGE_SUBDOMAIN:-yczhang-agent-bridge}"
mkdir -p "$HOME/.agent-bridge/logs"
BRIDGE_PID=""; TUNNEL_PID=""
cleanup() { kill $BRIDGE_PID $TUNNEL_PID 2>/dev/null; exit 0; }
trap cleanup TERM INT EXIT
while true; do
  ROOTS=()
  while IFS= read -r line; do
    [ -n "$line" ] && ROOTS+=(--root "$line")
  done < "$HOME/.agent-bridge/roots.txt"
  /usr/bin/caffeinate -i python3 "$APP/agent_bridge.py" --port 8810 "${ROOTS[@]}" \
    >> "$HOME/.agent-bridge/logs/bridge.log" 2>&1 &
  BRIDGE_PID=$!
  sleep 2
  if [ -f "$HOME/.ssh/agent-bridge-tunnel" ]; then
    ssh -N -T -i "$HOME/.ssh/agent-bridge-tunnel" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes -R 127.0.0.1:18810:127.0.0.1:8810 -R 127.0.0.1:18803:127.0.0.1:8803 root@YOUR_SERVER_IP >> "$HOME/.agent-bridge/logs/tunnel.log" 2>&1 &
  elif command -v lt >/dev/null; then
    lt --port 8810 --subdomain "$SUBDOMAIN" >> "$HOME/.agent-bridge/logs/tunnel.log" 2>&1 &
  else
    npx -y localtunnel --port 8810 --subdomain "$SUBDOMAIN" >> "$HOME/.agent-bridge/logs/tunnel.log" 2>&1 &
  fi
  TUNNEL_PID=$!
  while kill -0 "$BRIDGE_PID" 2>/dev/null && kill -0 "$TUNNEL_PID" 2>/dev/null; do sleep 3; done
  kill "$BRIDGE_PID" "$TUNNEL_PID" 2>/dev/null
  sleep 5
done
