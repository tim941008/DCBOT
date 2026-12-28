#!/data/data/com.termux/files/usr/bin/bash
exec > >(tee /sdcard/DCBot/setup.log) 2>&1
set -e

echo "=========================================="
echo "  vivo V30 口袋 DC 機器人主機 - 一鍵部署"
echo "=========================================="

termux-wake-lock || true
export DEBIAN_FRONTEND=noninteractive

echo "[1/5] 更新 Termux 套件庫..."
pkg update -y
pkg install -y tur-repo || true
pkg update -y || true

echo "[2/5] 安裝原生 Python 與基礎系統套件..."
pkg install -y python python-pip python-cryptography python-pillow ffmpeg libopus libsodium

echo "[3/5] 嘗試安裝預編譯 python-pydantic-core（若無則安裝 Rust 編譯環境）..."
if ! pkg install -y python-pydantic-core; then
  echo "改用 Rust 原生編譯環境支援 pydantic-core..."
  pkg install -y rust clang binutils maturin
fi

echo "[4/5] 同步最新 DC 機器人檔案到 ~/DCBot..."
mkdir -p "$HOME/DCBot"
cp -rf /sdcard/DCBot/. "$HOME/DCBot/"
cd "$HOME/DCBot"

echo "[5/5] 安裝 Python 套件 (discord.py / supabase / google-genai / edge-tts / yt-dlp)..."
pip install --upgrade pip || true
pip install --no-deps discord.py==2.7.1 || pip install discord.py
pip install aiohttp python-dotenv httpx anyio httpcore h11 h2 hpack hyperframe certifi urllib3 requests
pip install websockets PyJWT StrEnum deprecation typing-extensions typing-inspection annotated-types packaging
pip install pydantic postgrest realtime storage3 supabase-auth supabase-functions supabase
pip install google-genai edge-tts yt-dlp
pip install PyNaCl || echo "PyNaCl 略過（不影響非語音功能）"

echo "=========================================="
echo "✅ 全部安裝完成！正在啟動 DC 機器人與網頁控制台..."
echo "=========================================="
exec python "$HOME/DCBot/run_host.py"