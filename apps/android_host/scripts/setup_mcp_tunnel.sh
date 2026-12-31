#!/data/data/com.termux/files/usr/bin/bash
# 在 Termux 啟動公開 HTTPS Tunnel，將本機 127.0.0.1:8765 的 MCP Server 對外暴露。
# 只用 ngrok 固定網址：需 .env 設 NGROK_AUTHTOKEN + NGROK_DOMAIN，缺任一不開 tunnel。
set -euo pipefail

ENV_FILE="${ENV_FILE:-$HOME/DCBot/.env}"
if [ -f "$ENV_FILE" ]; then
  while IFS='=' read -r k v; do
    k="$(printf '%s' "$k" | tr -d ' \r')"
    [ -z "$k" ] && continue
    case "$k" in \#*) continue ;; esac
    v="$(printf '%s' "$v" | tr -d '\r' | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")"
    case "$k" in
      MCP_PORT|NGROK_AUTHTOKEN|NGROK_DOMAIN)
        if [ -z "${!k:-}" ] && [ -n "$v" ]; then
          export "$k=$v"
        fi
        ;;
    esac
  done < "$ENV_FILE"
fi

MCP_PORT="${MCP_PORT:-8765}"

missing=""
[ -z "${NGROK_AUTHTOKEN:-}" ] && missing="${missing}NGROK_AUTHTOKEN "
[ -z "${NGROK_DOMAIN:-}" ] && missing="${missing}NGROK_DOMAIN "
if [ -n "$missing" ]; then
  echo ">>> 未設定 ${missing}，無法啟動 ngrok 固定網址 tunnel，不開 tunnel；請在 .env 補上後再跑。"
  exit 1
fi

# 防雙開：host supervisor / bot 已開同一條固定網址就不要再開第二條
if curl -fsS -m 3 -H "ngrok-skip-browser-warning: true" "https://${NGROK_DOMAIN}/health" >/dev/null 2>&1; then
  echo ">>> ngrok 固定網址 https://${NGROK_DOMAIN}/mcp 已在運行（host supervisor/bot），不重複啟動。"
  exit 0
fi

export PATH="$HOME/.local/bin:$PATH"
if ! command -v ngrok >/dev/null 2>&1; then
  echo ">>> 安裝 ngrok (linux-arm64)..."
  mkdir -p "$HOME/.local/bin"
  curl -fsSL https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-arm64.tgz | tar -xz -C "$HOME/.local/bin"
  chmod +x "$HOME/.local/bin/ngrok"
fi
env -u LD_PRELOAD ngrok config add-authtoken "${NGROK_AUTHTOKEN}" >/dev/null
echo ">>> 使用 ngrok 固定網址（https://${NGROK_DOMAIN}/mcp）啟動 Tunnel..."
exec env -u LD_PRELOAD ngrok http --log=stdout --url="https://${NGROK_DOMAIN}" "${MCP_PORT}"
