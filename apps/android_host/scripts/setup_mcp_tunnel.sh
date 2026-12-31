#!/data/data/com.termux/files/usr/bin/bash
# 在 Termux 啟動公開 HTTPS Tunnel，將本機 127.0.0.1:8765 的 MCP Server 對外暴露。
# 支援順序：
#   1) NGROK_AUTHTOKEN（可選 NGROK_DOMAIN 固定免費靜態網域）
#   2) CF_TUNNEL_TOKEN（Cloudflare Named Tunnel）
#   3) 預設 Cloudflare Quick Tunnel（臨時 trycloudflare.com 網址）
set -euo pipefail

ENV_FILE="${ENV_FILE:-$HOME/DCBot/.env}"
if [ -f "$ENV_FILE" ]; then
  while IFS='=' read -r k v; do
    k="$(printf '%s' "$k" | tr -d ' \r')"
    [ -z "$k" ] && continue
    case "$k" in \#*) continue ;; esac
    v="$(printf '%s' "$v" | tr -d '\r' | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")"
    case "$k" in
      MCP_PORT|NGROK_AUTHTOKEN|NGROK_DOMAIN|CF_TUNNEL_TOKEN)
        if [ -z "${!k:-}" ] && [ -n "$v" ]; then
          export "$k=$v"
        fi
        ;;
    esac
  done < "$ENV_FILE"
fi

MCP_PORT="${MCP_PORT:-8765}"
LOCAL_URL="http://127.0.0.1:${MCP_PORT}"

if [ -n "${NGROK_AUTHTOKEN:-}" ]; then
  if ! command -v ngrok >/dev/null 2>&1; then
    echo ">>> 安裝 ngrok (linux-arm64)..."
    mkdir -p "$HOME/.local/bin"
    curl -fsSL https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-arm64.tgz | tar -xz -C "$HOME/.local/bin"
    chmod +x "$HOME/.local/bin/ngrok"
    export PATH="$HOME/.local/bin:$PATH"
  fi
  ngrok config add-authtoken "${NGROK_AUTHTOKEN}" >/dev/null
  if [ -n "${NGROK_DOMAIN:-}" ]; then
    echo ">>> 使用 ngrok 固定靜態網域（${NGROK_DOMAIN}）啟動 Tunnel..."
    exec ngrok http --domain="${NGROK_DOMAIN}" "${MCP_PORT}"
  else
    echo ">>> 使用 ngrok 啟動 Tunnel（可在 .env 加 NGROK_DOMAIN=你的靜態網域 固定網址）..."
    exec ngrok http "${MCP_PORT}"
  fi
fi

if ! command -v cloudflared >/dev/null 2>&1; then
  echo ">>> 安裝 cloudflared..."
  pkg update -y
  pkg install -y cloudflared
fi

if [ -n "${CF_TUNNEL_TOKEN:-}" ]; then
  echo ">>> 使用 Named Tunnel（固定自訂網域）啟動 Cloudflare Tunnel..."
  exec cloudflared tunnel run --token "${CF_TUNNEL_TOKEN}"
else
  echo ">>> 未設定 CF_TUNNEL_TOKEN / NGROK_AUTHTOKEN，啟動 Cloudflare Quick Tunnel..."
  exec cloudflared tunnel --url "${LOCAL_URL}"
fi
