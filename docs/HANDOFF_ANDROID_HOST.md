# vivo V30 手機託管 DC 機器人 — 專案交接文件

> 最後更新：2026-12-26  
> 適用專案：`C:\Users\User\Desktop\DC`（GitHub：`tim941008/DCBOT`，已同步至 commit `e95631c`）

---

## 1. 系統架構總覽

本專案採用「**Termux 原生背景執行 + 輕量 Android 遙控 App**」雙層架構，解決 Android 獨立 APK 無法編譯 Rust (`pydantic-core`) 與 `ffmpeg` 的限制，同時避免日常操作需要輸入終端機指令：

```text
[vivo V30 手機]
 ├─ Termux (ARM64 原生 Linux 環境，路徑：~/DCBot)
 │   ├─ python run_host.py   <-- 守護進程 (斷線 5 秒自動重啟) + HTTP 控制台 (Port 8080)
 │   └─ python main.py       <-- 你的 DC 機器人主程式 (嗨嗨#2224)
 │
 └─ DC 機器人管家 App (com.minicloud.host)
     └─ 連線 http://127.0.0.1:8080，提供一鍵啟動 / 重啟 / 停止 / 即時日誌 / 網址複製
```

---

## 2. 目錄與檔案位置

### 電腦端（`C:\Users\User\Desktop\DC`）
- **DC 機器人主程式**：`C:\Users\User\Desktop\DC\apps\dcbot\`（`main.py`、`bot.py`、`config.py`、`.env`、`data/bot.db` 等）
- **Android 管家 App 原始碼**：`C:\Users\User\Desktop\DC\apps\android_host\MiniCloudHost\`
  - 核心介面：`app/src/main/java/com/minicloud/host/MainActivity.kt`
  - 網路 IP 偵測（區網 + Tailscale）：`app/src/main/java/com/minicloud/host/NetworkUtils.kt`
  - 畫面佈局：`app/src/main/res/layout/activity_main.xml`
- **Termux 部署與守護腳本**：`C:\Users\User\Desktop\DC\apps\android_host\scripts\`
  - `run_host.py`：DC 機器人守護進程 + Web API (`GET /api/status`, `POST /api/start|stop|restart|clear`)
  - `setup_termux.sh` / `setup_part2.sh`：Termux 一鍵環境安裝腳本

### 手機端（vivo V30 / 序號 `10AE2X0UTK0019Q` / 型號 `V2318`）
- **實際運行目錄（Termux 內部空間）**：`~/DCBot/`
- **ADB 檔案中繼目錄**：`/sdcard/DCBot/`（含安裝日誌 `setup.log`、`setup2.log`）
- **已安裝 App**：
  - `com.termux`（官方 GitHub `v0.118.3` arm64-v8a）
  - `com.minicloud.host`（「DC 機器人管家」v3.0.0）

---

## 3. 已安裝的開發與執行環境

### 電腦端（Windows）
- **ADB / Platform-Tools**：`winget` 安裝 `Google.PlatformTools`（v37.0.4，已在 `PATH`）
- **JDK 17**：`C:\Program Files\Microsoft\jdk-17*`
- **Android SDK 34**：`C:\Users\User\AppData\Local\Android\Sdk`（含 `platforms;android-34`, `build-tools;34.0.0`）
- **Gradle 8.7**：`C:\Users\User\AppData\Local\Gradle\gradle-8.7\bin\gradle.bat`
- **Android CLI**：`C:\Users\User\AppData\AndroidCLI\android.exe`（v1.1.17205650，支援 Android Device Hub 鏡像）

### 手機端（Termux ARM64）
- **系統原生套件**：`python 3.13.13`、`python-cryptography 48.0.1`、`python-pillow 12.2.0`、`ffmpeg 8.1.2`、`libopus`、`libsodium`、`clang`、`llvm`、`rust 1.96.0`、`binutils`
- **Python 套件**：`discord.py 2.7.1`、`aiohttp 3.14.5`、`audioop-lts 0.3.1`、`pydantic 2.14.4`（含原生編譯 `pydantic-core 2.50.5`）、`supabase 2.34.3`、`google-genai 3.12.0`、`edge-tts 7.4.3`、`yt-dlp`、`PyNaCl 1.6.2`、`python-dotenv`、`requests`

---

## 4. 日常操作與維護 SOP

### A. 平常控制機器人（完全免指令）
1. **手機上**：直接打開 **「DC 機器人管家」** App，點 **啟動 / 重啟 / 停止** 或看即時日誌。
2. **電腦／外網瀏覽器**：打開 App 顯示的區網網址（目前為 `http://192.168.0.82:8080`），或安裝 **Tailscale** 後用 `http://100.x.x.x:8080` 遠端管理。

### B. 手機重開機後如何恢復運行
1. 打開 **「DC 機器人管家」**，會出現黃色提示區塊。
2. 點擊 **「複製指令並開啟 Termux」**，在 Termux 貼上並按 Enter 即可：
   ```bash
   cd ~/DCBot && termux-wake-lock && python run_host.py
   ```

### C. 電腦改完程式後，如何同步最新版到手機
在電腦 PowerShell 執行（將最新 `.py` 推送到手機中繼目錄，再同步到 `~/DCBot`）：
```powershell
adb -s 10AE2X0UTK0019Q push C:\Users\User\Desktop\DC\apps\dcbot\*.py /sdcard/DCBot/
```
接著在 Termux 執行 `cp -rf /sdcard/DCBot/*.py ~/DCBot/`，再到「DC 機器人管家」點 **重啟** 即可套用。

### D. 如何重新編譯並安裝「DC 機器人管家」App
```powershell
$jdk = Get-ChildItem "C:\Program Files\Microsoft\jdk-17*" -Directory | Select-Object -First 1 -ExpandProperty FullName
$env:JAVA_HOME = $jdk
$env:ANDROID_HOME = "$env:LOCALAPPDATA\Android\Sdk"
Set-Location "C:\Users\User\Desktop\DC\apps\android_host\MiniCloudHost"
& "$env:LOCALAPPDATA\Gradle\gradle-8.7\bin\gradle.bat" assembleDebug --no-daemon
adb -s 10AE2X0UTK0019Q install -r ".\app\build\outputs\apk\debug\app-debug.apk"
```

---

## 5. 已知事項與後續建議

1. **vivo 防殺背景設定**：請確認手機「設定 → 電池 → 背景耗電管理 → **Termux**」設為**允許高背景耗電**，並在多工清單鎖定 Termux。
2. **語音功能提醒**：目前啟動日誌顯示 `WARNING davey is not installed, voice will NOT be supported`。文字、斜線指令、Supabase、Moodle、課表圖片與 Gemini 皆正常；若未來需要語音頻道功能，可於 Termux 補裝 `davey`。
3. **Wi-Fi 與打遊戲延遲**：先前實測 vivo V30 連 `Home-AP_2.4G` 時 Ping 最高跳到 `113 ms`，同位置 `Home-AP_5G` 訊號反而更強（`-64 dBm`），建議將手機固定連 **`Home-AP_5G`**。
4. **本地 AI 備援潛力**：電腦配備 **i7-14700F + 32GB RAM + RTX 4060 Ti 8GB** 且已安裝 **LM Studio (`lms`)**，未來可透過區網／Tailscale 串接給手機上的 DC 機器人作為免費離線 AI 備援。
5. **Git 提醒**：`android_host/` 與本文件目前在 `C:\Users\User\Desktop\DC` 內為未追蹤檔案，可依需求決定是否加入 `.gitignore` 或一併 commit。
