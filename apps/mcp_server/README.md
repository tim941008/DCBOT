# NTUST Campus Read-Only MCP Server

將 DCBOT 的校園查詢功能封裝為標準 **MCP Streamable HTTP Server**（`/mcp`），讓 **ChatGPT 網頁版自訂連接器**、**Claude**、**Gemini** 等 AI 用戶端可以直接查詢你的 Moodle 與課表。

## 安全設計

- **存取金鑰保護**：必須設定 `MCP_API_KEY` 才會啟動；每個 `/mcp` 請求都需要 `Authorization: Bearer <MCP_API_KEY>`（或 `X-API-Key`），以常數時間比對驗證。
- **嚴格唯讀**：所有工具皆標記 `readOnlyHint: true`、`destructiveHint: false`，不提供任何寫入、修改或刪除操作。
- **資料留在手機主機**：與 Discord Bot 跑在同一台 Termux 手機上，直接共用 `.env` 與加密後的 Moodle 綁定資料，且絕不回傳 `wstoken` 或金鑰。
- **僅監聽本機**：預設只綁定 `127.0.0.1:8765`，透過 Cloudflare Tunnel 對外提供 HTTPS。

## 提供的唯讀工具

| 工具名稱 | 功能說明 |
| --- | --- |
| `moodle_assignments` | 查詢 Moodle 作業與近期死線（支援天數、全量、課名篩選） |
| `moodle_assignment_detail` | 取得單份作業說明並下載附件抽成純文字（PDF／DOCX／TXT／程式碼）供 AI 分析 |
| `moodle_grades` | 查詢 Moodle 各修習課程成績與教師回饋（支援課名篩選） |
| `moodle_notifications` | 查詢 Moodle 最新站內通知（支援僅看未讀） |
| `search_courses` | 以自然語言查詢臺科大課程與剩餘名額 |
| `my_timetable` | 查詢個人週課表與依星期排列的上課時間 |

## 快速設定

### 1. 產生存取金鑰並寫入 `.env`

```bash
python apps/mcp_server/server.py --generate-key
```

在 `.env`（本機在專案根目錄或 `apps/dcbot/.env`，手機在 `~/DCBot/.env`）加入：

```env
MCP_API_KEY=剛剛產生的隨機金鑰
MCP_DEFAULT_USER_ID=你的 Discord User ID
# 可選（預設 127.0.0.1 / 8765）
MCP_HOST=127.0.0.1
MCP_PORT=8765
```

### 2. 本機啟動測試

```bash
python apps/mcp_server/server.py
# 健康檢查（免金鑰，不含任何個資）
curl http://127.0.0.1:8765/health
```

### 3. 手機 Termux 部署 + Cloudflare Tunnel

1. 手機更新 `run_host.py` 並從 GitHub 拉取後，`run_host.py` 只要偵測到 `.env` 內有 `MCP_API_KEY`，就會自動隨 Discord Bot 一起啟動 `mcp_server/server.py`。
2. 在 Termux 啟動 Cloudflare Tunnel（建議在 Cloudflare Zero Trust 建立 Named Tunnel 取得固定 HTTPS 網域，並指到 `http://127.0.0.1:8765`）：

```bash
# 固定網域（推薦）
CF_TUNNEL_TOKEN="你的_Cloudflare_Tunnel_Token" bash setup_mcp_tunnel.sh

# 或先快速測試（臨時 trycloudflare.com 網址）
bash setup_mcp_tunnel.sh
```

### 4. 接到 ChatGPT / Claude / Gemini

- **MCP Server URL**：`https://<你的網域>/mcp`
- **Authentication**：Bearer Token（填入你的 `MCP_API_KEY`）

設定完成後，即可直接問 AI：「我這週有什麼作業？」、「我演算法的成績出來了嗎？」、「幫我查週四下午有空位的英文通識」。
