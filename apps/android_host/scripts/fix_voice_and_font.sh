#!/data/data/com.termux/files/usr/bin/bash
set -e

echo "[1/3] 同步最新 timetable_renderer.py（支援 Android 系統中文字型）..."
cp -f /sdcard/DCBot/timetable_renderer.py "$HOME/DCBot/timetable_renderer.py"

echo "[2/3] 安裝語音加密相依 davey..."
export ANDROID_API_LEVEL=30
export CARGO_BUILD_TARGET=aarch64-linux-android
pip install --force-reinstall "davey>=0.1.6,<0.2" || echo "⚠️ davey 安裝失敗，請貼上錯誤訊息以便排查"

echo "[3/3] 通知背景主機重啟 DC 機器人..."
curl -s -X POST http://127.0.0.1:8080/api/restart || true
echo ""
echo "✅ 完成！可回到「DC 機器人管家」查看日誌確認無字型與 davey 警告。"
