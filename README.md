# NTUST Campus Assistant Monorepo

臺科大校園小幫手 Monorepo：整合 **Discord 機器人**、**跨平台 MCP Server（Gemini / ChatGPT / Claude）** 與 **Android Termux 主機管家**，將選課查詢、個人週課表、Moodle 作業／講義／成績與 AI 助理統一部署在自己的裝置上。

---

## 目錄結構

```text
.
├── apps/
│   ├── dcbot/                 # Discord 校園小幫手 Bot（10 大斜線指令、AI Agent、Moodle、課表、語音）
│   ├── mcp_server/            # 標準 MCP Server（OAuth 2.1 + Streamable HTTP，供 Gemini / ChatGPT / Claude 串接）
│   └── android_host/          # Android 管家 App（MiniCloudHost）＋ Termux 守護與自動部署腳本
├── packages/                  # 預留給未來跨應用共用的核心模組
├── docs/                      # 完整架構與維運文件（MCP_SERVER.md、HANDOFF_ANDROID_HOST.md）
└── .github/workflows/         # GitHub Actions CI 測試與 Android APK 自動建置發佈
```

---

## 核心功能一覽

### 1. Discord 校園小幫手（`apps/dcbot`）
- **AI 對話 Agent（`/聊`、@提及、私訊）**：支援 LLM Tool Calling、上下文記憶、操作確認按鈕、PDF／DOCX／程式碼／截圖閱讀、即時查詢 Moodle／課表／天氣，以及直接從附圖更換課表背景。
- **智慧選課與排課（`/查課`、`/追蹤`）**：自然語言條件查詢（課名、課號、教師、星期節次、通識向度、英文授課、空堂不衝堂、有空位）、超額課程志願序抽籤機率預估、自動盯盤名額釋出通知。
- **視覺化週課表（`/課表`）**：本地 Pillow 繪製多主題週課表 PNG（支援自訂背景圖）、跨校（臺科大／台大／師大）實際分鐘區間衝堂檢查、一鍵帶入系所必修。
- **Moodle 整合（`/moodle`）**：SSO 加密 Token 綁定（含網頁綁定頁與綁定碼）、查詢課程／成績／通知／作業／教材檔案、AI 作業分析與自訂死線提醒。
- **音樂與語音（`/音樂`、`/語音`）**：YouTube 單曲與播放清單佇列、Edge-TTS 中文語音播報與名額釋出語音廣播。
- **MCP 個人金鑰管理（`/mcp`）**：多使用者金鑰管理與 Quick Tunnel 網址變動私訊通知。

#### Discord 斜線指令總覽（10 項）

| 指令 | 說明 |
| --- | --- |
| `/help` | 30 秒快速上手導覽、功能分頁與 MCP 串接教學 |
| `/聊` | 與 AI 助理對話（查課、Moodle、課表、天氣、讀檔與截圖分析） |
| `/查課` | 自然語言查課（支援通識、外語、不衝堂、有空位與抽籤機率） |
| `/課表` | 查看個人／班級視覺化週課表圖、匯入與管理課程 |
| `/追蹤` | 管理名額追蹤清單、取消追蹤與立即私訊摘要 |
| `/設定` | 個人學籍／學期、課表主題、外校過濾與死線提醒設定 |
| `/moodle` | Moodle 中心（SSO 綁定、修課、作業、成績、通知、教材與 AI 分析） |
| `/mcp` | 領取／管理個人 MCP 金鑰，串接外部 AI 用戶端 |
| `/音樂` | 播放 YouTube 單曲／播放清單與互動控制面板 |
| `/語音` | 加入語音頻道待機廣播或播放中文 TTS 語音 |

---

### 2. Campus MCP Server（`apps/mcp_server`）
將校園資料與 Moodle 能力封裝為標準 **MCP Streamable HTTP（`/mcp`）**，支援 **OAuth 2.1（PKCE + Dynamic Client Registration + 無狀態 HMAC 簽章 Token）** 與 **Bearer API Key**，同一端點即可同時接入 **Gemini、ChatGPT、Claude、Antigravity**。

| MCP 工具 | 類型 | 功能說明 |
| --- | --- | --- |
| `moodle_assignments` | 查詢 | 查詢 Moodle 作業清單與近期死線 |
| `moodle_assignment_detail` | 查詢 | 抓取單份作業完整說明並下載附件抽成純文字（PDF／DOCX／TXT／程式碼） |
| `moodle_submit_assignment` | 寫入 | 上傳文字或檔案（純文字／Base64）存為草稿或正式繳交 Moodle 作業 |
| `moodle_course_materials` | 查詢 | 列出課程教材／資源區的章節與講義、投影片清單 |
| `moodle_read_material` | 查詢 | 下載並讀取課程講義／投影片（支援 PPTX、PDF `pypdf`＋Gemini OCR 備援、DOCX、TXT） |
| `moodle_grades` | 查詢 | 查詢各修習課程成績與教師回饋 |
| `moodle_notifications` | 查詢 | 查詢最新 Moodle 站內通知 |
| `search_courses` | 查詢 | 自然語言查詢臺科大課程與剩餘名額 |
| `my_timetable` | 查詢 | 查詢個人週課表與實際上課時間 |

完整架構、OAuth 2.1 流程與各 AI 平台串接步驟請見 [`docs/MCP_SERVER.md`](docs/MCP_SERVER.md)。

---

### 3. Android 主機與管家 App（`apps/android_host`）
- **MiniCloudHost Android App**（`apps/android_host/MiniCloudHost/`）：深色儀表板介面、一鍵背景啟動 Termux 主機、區網／Tailscale 狀態監控、App 內 SSO 綁定 Moodle 與 GitHub Release 自動自我更新。
- **Termux 守護與熱部署**（`apps/android_host/scripts/run_host.py`）：零額外相依套件，同時守護 Discord Bot 與 MCP Server，支援 GitHub 自動拉取與熱重啟。
- **公開 HTTPS Tunnel**（`apps/android_host/scripts/setup_mcp_tunnel.sh`）：支援 **ngrok 免費固定靜態網域**（`NGROK_AUTHTOKEN` + `NGROK_DOMAIN`）、**Cloudflare Named Tunnel**（`CF_TUNNEL_TOKEN`）與 **Cloudflare Quick Tunnel**。

詳細手機環境建置與交接文件請見 [`docs/HANDOFF_ANDROID_HOST.md`](docs/HANDOFF_ANDROID_HOST.md)。

---

## 快速開始

### 1. 環境設定（`.env`）
在專案根目錄（或 `apps/dcbot/.env`、手機 `~/DCBot/.env`）建立 `.env`：

```env
# Discord Bot 核心
DISCORD_TOKEN=你的_Discord_Bot_Token
GEMINI_API_KEY=你的_Gemini_API_KEY

# Supabase（可選，用於跨裝置持久化追蹤、課表與設定）
SUPABASE_URL=你的_Supabase_URL
SUPABASE_KEY=你的_Supabase_Key

# Moodle 與通知（可選）
ADMIN_NOTIFY_USER_ID=你的_Discord_User_ID
MOODLE_CREDENTIAL_KEY=自動產生或自訂_Fernet_金鑰

# MCP Server（有設定 MCP_API_KEY 即會自動啟用）
MCP_API_KEY=透過 python apps/mcp_server/server.py --generate-key 產生
MCP_DEFAULT_USER_ID=你的_Discord_User_ID
MCP_HOST=127.0.0.1
MCP_PORT=8765

# 公開 HTTPS Tunnel（擇一）
NGROK_AUTHTOKEN=你的_ngrok_Authtoken
NGROK_DOMAIN=你的固定靜態網域.ngrok-free.dev
# CF_TUNNEL_TOKEN=你的_Cloudflare_Named_Tunnel_Token
```

### 2. 本機啟動

```bash
# 安裝套件（建議使用 Python 3.11+ / 3.13 虛擬環境）
pip install -r apps/dcbot/requirements.txt

# 啟動 Discord Bot
cd apps/dcbot && python main.py

# 另開終端機啟動 MCP Server（監聽 http://127.0.0.1:8765/mcp）
python apps/mcp_server/server.py
```

### 3. 執行單元測試

```bash
# Discord Bot 測試
cd apps/dcbot && python -m unittest discover -s tests -p "test_*.py" -v

# MCP Server 測試
python -m unittest discover -s apps/mcp_server/tests -p "test_*.py" -v
```

---

## 相關文件
- [`docs/MCP_SERVER.md`](docs/MCP_SERVER.md) — MCP Server 架構、OAuth 2.1、工具規格與 AI 平台串接指南
- [`docs/HANDOFF_ANDROID_HOST.md`](docs/HANDOFF_ANDROID_HOST.md) — Android Termux 主機部署與 App 編譯維運手冊
- [`apps/dcbot/README.md`](apps/dcbot/README.md) — Discord Bot 詳細設定與資料表說明
- [`apps/mcp_server/README.md`](apps/mcp_server/README.md) — MCP Server 快速啟動說明
