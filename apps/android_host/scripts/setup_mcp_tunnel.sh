#!/data/data/com.termux/files/usr/bin/bash
# 在 Termux 安裝並啟動 Cloudflare Tunnel，將本機 127.0.0.1:8765 的唯讀 MCP Server 暴露為公開 HTTPS 端點。
set -euo pipefail

MCP_PORT="${MCP_PORT:-8765}"
LOCAL_URL="http://127.0.0.1:${MCP_PORT}"

if ! command -v cloudflared >/dev/null 2>&1; then
  echo ">>> 安裝 cloudflared..."
  pkg update -y
  pkg install -y cloudflared
fi

if [ -n "${CF_TUNNEL_TOKEN:-}" ]; then
  echo ">>> 使用 Named Tunnel（固定自訂網域）啟動 Cloudflare Tunnel..."
  exec cloudflared tunnel run --token "${CF_TUNNEL_TOKEN}"
else
  echo ">>> 未設定 CF_TUNNEL_TOKEN，啟動 Quick Tunnel（臨時 trycloudflare.com 網址）..."
  echo ">>> 提示：正式長期使用建議在 Cloudflare Zero Trust 建立 Named Tunnel 並設定 CF_TUNNEL_TOKEN。"
  exec cloudflared tunnel --url "${LOCAL_URL}"
fi
