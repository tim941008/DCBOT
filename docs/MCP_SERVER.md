# NTUST Campus MCP Server 專屬文件

本文件說明 `apps/mcp_server/` 的架構設計、OAuth 2.1 驗證機制、工具規格、手機端部署流程、各 AI 平台串接方式，以及未來擴充寫入能力（含作業繳交）的規劃。

---

## 1. 架構總覽

```text
ChatGPT / Gemini / Claude（外部 AI 用戶端）
        │  HTTPS（OAuth 2.1 + Streamable HTTP /mcp）
        ▼
Cloudflare Tunnel（cloudflared）
        │  本機轉發 http://127.0.0.1:8765
        ▼
手機 Termux 主機（~/DCBot/）
 ├── run_host.py              # 主機守護進程 + GitHub 自動部署
 ├── main.py                  # Discord Bot（/moodle 綁定、/課表、/聊）
 └── mcp_server/
      ├── server.py           # aiohttp MCP Streamable HTTP 伺服器
      ├── oauth.py            # OAuth 2.1（PKCE + DCR + 無狀態簽章 Token）
      └── tools.py            # 工具定義與執行器（共用 apps/dcbot 模組）
```

### 核心優勢
- **資料留在自己主機**：與 Discord Bot 跑在同一台手機，直接共用 `.env`、加密的 Moodle 綁定資料與個人課表，不經由第三方中繼儲存憑證。
- **零額外相依套件**：完全基於既有 `aiohttp` 與 Python 標準函式庫建置，Termux ARM64 免編譯即可執行。
- **跨平台共用單一端點**：同一組 HTTPS 網址與金鑰可同時接給 **Gemini、ChatGPT、Claude、Antigravity** 等支援 Remote MCP 的用戶端。

---

## 2. 驗證與安全機制

### 2.1 雙軌驗證（OAuth 2.1 ＋ Bearer API Key）
- **標準 MCP OAuth 2.1**（適用 Gemini、ChatGPT、Claude 網頁版）：
  - `GET /.well-known/oauth-protected-resource`（RFC 9728）
  - `GET /.well-known/oauth-authorization-server`（RFC 8414）
  - `POST /oauth/register`（RFC 7591 動態用戶端註冊）
  - `GET/POST /oauth/authorize`（授權頁面以 `MCP_API_KEY` 驗證擁有者身分）
  - `POST /oauth/token`（PKCE `S256` 換發 Token ＋ `refresh_token` 更新）
  - 核發的 `access_token`（30 天）與 `refresh_token`（180 天）採 **HMAC-SHA256 無狀態簽章**，手機重啟後已授權連線依然有效。
- **靜態 Bearer / X-API-Key**（適用 CLI、腳本與自訂 MCP 用戶端）：
  - 支援 `Authorization: Bearer <MCP_API_KEY>` 或 `X-API-Key: <MCP_API_KEY>`，以 `hmac.compare_digest` 常數時間比對。

### 2.2 網路與資料隔離
- 預設僅綁定 `127.0.0.1:8765`，對外統一透過 Cloudflare Tunnel 提供 TLS 加密。
- 未設定 `MCP_API_KEY` 時伺服器拒絕啟動。
- 回應與錯誤訊息一律遮罩金鑰，絕不輸出 Moodle `wstoken` 或含 token 的 `fileurl`。
- `GET /health` 免驗證，僅回傳服務狀態與工具名稱清單，不含任何個人資料。

---

## 3. 目前工具清單

| 工具名稱 | 類型 | 說明 | 主要參數 |
| --- | --- | --- | --- |
| `moodle_assignments` | 查詢 | 取得 Moodle 作業清單與近期死線（含 `course_id`、`id`、相對剩餘時間） | `days`（預設 14）、`include_all`、`course_filter` |
| `moodle_assignment_detail` | 查詢 | 抓取單份作業完整說明（`intro`）並下載附件抽成純文字（PDF／DOCX／TXT／程式碼）供 AI 直接分析 | `assignment_id`（必填）、`course_id`（可選，會自動反查）、`include_attachments`、`max_chars_per_file` |
| `moodle_submit_assignment` | 寫入 | 上傳線上文字或檔案（純文字／Base64）並儲存草稿或正式繳交 Moodle 作業 | `assignment_id`（必填）、`text_content`、`filename`、`file_content`、`file_content_base64`、`draft_only`（預設 `true`） |
| `moodle_course_materials` | 查詢 | 列出 Moodle 課程教材／資源區的章節與講義、投影片（PDF／PPTX）、補充檔案清單 | `course_id`、`course_filter` |
| `moodle_read_material` | 查詢 | 下載並讀取課程教材檔案（PPTX／PDF／DOCX／TXT／程式碼）抽成純文字供 AI 分析整理 | `filename`（必填，支援關鍵字如 `Lecture 4`）、`course_id`、`course_filter`、`max_chars` |
| `moodle_grades` | 查詢 | 取得各修習課程的 Moodle 成績、百分比與教師回饋 | `course_filter` |
| `moodle_notifications` | 查詢 | 取得最新站內通知 | `limit`（預設 10）、`unread_only` |
| `search_courses` | 查詢 | 以自然語言查詢臺科大課程與即時剩餘名額 | `query`（必填）、`semester`、`only_available`、`limit` |
| `my_timetable` | 查詢 | 取得個人週課表與依星期排列的實際上課時間 | `semester`、`day`（如 `M` 或 `星期一`） |

---

## 4. 擴充能力與寫入操作（含作業繳交）

本 MCP Server **不限制**僅做唯讀查詢；未來可視需求直接在 `apps/mcp_server/tools.py` 擴充寫入型工具（包含**上傳與繳交 Moodle 作業**、增刪課表、管理追蹤清單等）。

### 擴充「作業繳交」工具的建議設計
Moodle Web Service 支援完整的作業繳交流程，若要啟用 AI 協助繳交作業，可新增以下工具：

1. **`moodle_submit_assignment`（上傳檔案／文字並繳交作業）**
   - **流程**：
     1. 透過 Moodle `webservice/upload.php` 上傳檔案至使用者的 draft area，取得 `itemid`。
     2. 呼叫 `mod_assign_save_submission` 儲存線上文字（`onlinetext_editor`）或檔案附件（`files_filemanager`）。
     3. 視參數決定儲存為草稿，或呼叫 `mod_assign_submit_for_grading` 正式送出評分。
   - **工具註記**：在 MCP Tool Schema 中標記 `readOnlyHint: false`、`destructiveHint: false`、`idempotentHint: false`，讓 Gemini／ChatGPT／Claude 用戶端在執行前自動跳出確認提示。
   - **安全控制建議**：
     - 提供環境變數開關（例如 `MCP_ENABLE_WRITE_TOOLS=true`），讓使用者自由決定何時開放寫入。
     - 預設支援 `draft_only: true`（先存成草稿供人工檢查）或明確帶 `confirm: true` 才正式送出評分。
     - 回傳繳交時間、草稿／正式狀態與上傳檔名，方便 AI 回報結果。

---

## 5. 部署與維運（手機 Termux ＋ Cloudflare Tunnel）

### 5.1 環境變數（`~/DCBot/.env`）
```env
MCP_API_KEY=透過 python mcp_server/server.py --generate-key 產生的金鑰
MCP_DEFAULT_USER_ID=你的 Discord User ID（若只有單一綁定帳號可自動推斷）
MCP_HOST=127.0.0.1
MCP_PORT=8765
# MCP_ENABLED=true          # 設為 false 可暫停隨 run_host.py 自動啟動
```

### 5.2 隨主機常駐與自動熱更新
- `apps/android_host/scripts/run_host.py` 會在偵測到 `.env` 有 `MCP_API_KEY` 時自動啟動並監控 `mcp_server/server.py`。
- 推送新程式到 GitHub `main` 後，可透過區網控制台觸發熱更新（無需 ADB）：
  ```bash
  curl -X POST http://<手機區網IP>:8080/api/github-update
  ```

### 5.3 Cloudflare Tunnel 對外連線
- **快速測試（Quick Tunnel，重開網址會變）**：
  ```bash
  bash ~/DCBot/setup_mcp_tunnel.sh
  ```
- **長期固定網址（Named Tunnel，推薦）**：
  1. 在 Cloudflare Zero Trust → **Networks → Tunnels → Create a tunnel** 建立 Cloudflared Tunnel。
  2. 設定 Public Hostname（如 `mcp.yourdomain.com`）指向 `http://127.0.0.1:8765`。
  3. 在 Termux 啟動並常駐：
     ```bash
     CF_TUNNEL_TOKEN="你的_Tunnel_Token" nohup bash ~/DCBot/setup_mcp_tunnel.sh > /sdcard/DCBot/tunnel.log 2>&1 &
     ```

---

## 6. AI 平台串接方式

| 平台 | 設定位置 | 填寫內容 |
| --- | --- | --- |
| **Gemini 網頁版** | MCP 伺服器設定 | 填入 `https://<你的網域>/mcp` → 系統自動走 OAuth 2.1，於授權頁輸入 `MCP_API_KEY` 即可完成連線 |
| **ChatGPT 網頁版** | 設定 → 連接器（開發者模式）→ 建立 | URL 填 `https://<你的網域>/mcp` → 走 OAuth 2.1 授權（輸入 `MCP_API_KEY`）或 Bearer Token |
| **Claude 網頁版** | Settings → Connectors → Add custom connector | URL 填 `https://<你的網域>/mcp` → 走 OAuth 2.1 授權或 Bearer Token |
| **CLI / Antigravity** | `mcpServers` JSON 設定 | `url` / `httpUrl` 填 `https://<你的網域>/mcp`，Header 帶 `Authorization: Bearer <MCP_API_KEY>` |

---

## 7. 測試與排錯

- **本機執行完整單元測試**：
  ```bash
  python -m unittest discover -s apps/mcp_server/tests -p "test_*.py" -v
  ```
- **確認服務存活**：
  ```bash
  curl https://<你的網域>/health
  ```
- **常見問題**：
  1. **`.env` 沒生效**：確認 `.env` 最後一行有換行符號，避免 `MCP_API_KEY=` 黏在前一行尾端。
  2. **PDF 附件顯示 `unreadable_pdf`**：該 PDF 為純掃描圖片或加密檔，無法直接抽取純文字；一般文字型 PDF／DOCX／TXT／程式碼皆可直接讀取。
  3. **Quick Tunnel 網址失效**：手機重啟或 `cloudflared` 重啟後網址會換，建議長期使用改設 Named Tunnel 固定子網域。


## 多人個人 KEY（/mcp 指令）

每位使用者在 Discord 用 `/mcp` 領取個人 KEY（只顯示一次），伺服器只存 SHA-256 雜湊。
Bearer/OAuth 輸入個人 KEY 後，工具以該 Discord 使用者身分查詢其 Moodle 綁定與課表；
重新產生 KEY 後舊 KEY 與舊 OAuth token 立即失效。`.env` 的 `MCP_API_KEY` 保留為
管理員/相容路徑（對應 `MCP_DEFAULT_USER_ID`），Quick Tunnel URL 只有管理員能在
`/mcp` 面板開/停，一般使用者只看目前 URL。

Supabase 需先建表（未建表時自動退回本機 `.cache/mcp_keys.json`，同樣只存雜湊）：

```sql
CREATE TABLE IF NOT EXISTS mcp_keys (
    user_id text PRIMARY KEY,
    key_hash text NOT NULL,
    key_hint text NOT NULL DEFAULT '',
    updated_at timestamptz NOT NULL DEFAULT now()
);
```

## 手機綁定網頁（/bind）

一般使用者不用裝管理 App：在 Discord `/moodle` 綁定面板點「🌐 手機綁定網頁」，
機器人產生一次性代碼連結 `https://<tunnel網域>/bind?code=...`（綁 Discord
user ID、10 分鐘有效、單次使用、只存雜湊於 `.cache/bind_codes.json`）。
手機點開後照步驟登入學校 SSO，token 連結送回 `/bind/submit` 驗證並加密保存。
前提是管理員已用 `/mcp` 開啟 tunnel；未開時面板會提示。
自動接 token 為漸進增強（registerProtocolHandler 註冊 web+dcbot），
iOS Safari 不支援、Android Chrome 支援有限，不支援時長按複製連結貼回綁定頁。
