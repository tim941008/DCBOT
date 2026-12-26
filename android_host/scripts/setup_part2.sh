#!/data/data/com.termux/files/usr/bin/bash
exec > >(tee /sdcard/DCBot/setup2.log) 2>&1
set -e

termux-wake-lock || true
export DEBIAN_FRONTEND=noninteractive
export ANDROID_API_LEVEL=30
export CARGO_BUILD_TARGET=aarch64-linux-android

echo "[1/3] 安裝 Rust 與 binutils（編譯 pydantic-core 用）..."
pkg install -y rust binutils

echo "[2/3] 同步最新 DC 機器人檔案到 ~/DCBot..."
mkdir -p "$HOME/DCBot"
cp -rf /sdcard/DCBot/. "$HOME/DCBot/"
cd "$HOME/DCBot"

echo "[3/3] 安裝 Python 套件 (discord.py / supabase / google-genai / edge-tts / yt-dlp)..."
pip install --upgrade pip || true
pip install audioop-lts discord.py==2.7.1 aiohttp python-dotenv httpx anyio httpcore h11 h2 hpack hyperframe certifi urllib3 requests
pip install websockets PyJWT StrEnum deprecation typing-extensions typing-inspection annotated-types packaging
pip install pydantic postgrest realtime storage3 supabase-auth supabase-functions supabase
pip install google-genai edge-tts yt-dlp
SODIUM_INSTALL=system pip install PyNaCl || echo "PyNaCl 略過"

echo "=========================================="
echo "✅ 全部安裝完成！正在啟動 DC 機器人與網頁控制台..."
echo "=========================================="
exec python "$HOME/DCBot/run_host.py"