# NTUST Campus 對話 MCP Server

將 DCBOT 的校園功能封裝為標準 **MCP Streamable HTTP Server**（`/mcp`），讓 **ChatGPT 網頁版自訂連接器**、**Claude**、**Gemini** 等 LLM 以自然語言查詢與操作使用者本人的校園資料——使用者不用學 Discord 指令，直接講人話，LLM 自己呼叫工具。

## 安全設計

- **個人 KEY 隔離**：每位使用者在 Discord `/mcp` 領個人 KEY（OAuth 2.1 授權頁輸入），每把 KEY 只能讀寫自己的資料；工具參數中的 `user_id` 一律忽略，無法冒充他人。管理員 `MCP_API_KEY` 相容保留（對應 `MCP_DEFAULT_USER_ID`）。
- **寫入兩段式確認**：MCP 沒有確認按鈕。寫入工具第一次呼叫（不帶 `confirmed`）只回待確認摘要、不執行；LLM 必須把摘要呈現給使用者、等明確同意後，以相同參數加 `confirmed=true` 再呼叫才真正寫入。
- **危險操作不包**：音樂播放、繳交作業、解除 Moodle 綁定、領 KEY、開關 tunnel 不提供，引導到 Discord / Moodle 完成。
- **資料留在手機主機**：與 Discord Bot 跑在同一台 Termux 手機上，共用 `.env` 與加密後的 Moodle 綁定資料，絕不回傳 `wstoken` 或金鑰。
- **僅監聽本機**：預設只綁定 `127.0.0.1:8765`，透過 ngrok 固定網址 Tunnel 對外提供 HTTPS。

## 工具清單（19 個）

唯讀（直接執行）：

| 工具名稱 | 功能說明 |
| --- | --- |
| `moodle_assignments` | 作業摘要＋最急未繳＋繳交狀態（預設最新學期、即時查詢） |
| `moodle_assignment_detail` | 單份作業說明與附件抽文字 |
| `moodle_course_materials` / `moodle_read_material` | 教材清單 / 讀教材內容 |
| `moodle_grades` / `moodle_notifications` | 成績 / 站內通知（摘要優先） |
| `search_courses` | 查課：名額、通識向度、志願序機率估算、與個人課表衝堂 |
| `my_timetable` / `class_timetable` | 個人課表 / 班級課表 |
| `tracking_list` | 追蹤清單與即時名額 |
| `get_weather` | 天氣與預報 |
| `my_settings` | 目前設定（含死線提醒偏好） |
| `schedule_combinations` | 候選排課 Top 組合 |

寫入（兩段式確認）：

| 工具名稱 | 功能說明 |
| --- | --- |
| `add_tracking` / `remove_tracking` | 加／取消追蹤（同步個人課表） |
| `add_to_timetable` / `remove_from_timetable` | 加／移出課表（摘要含衝堂警告） |
| `update_settings` | 學籍、學期、主題、推播、死線提醒偏好 |
| `apply_schedule_combination` | 套用候選排課組合 |

另提供 MCP **prompt**（`campus_assistant`）與 **resource**（`ntust-campus://guide`）使用說明，`initialize` 的 instructions 也帶同一份，讓連接的 LLM 開場就懂回答方式、學期預設與寫入確認規則。未綁 Moodle 時工具會引導使用者到 Discord `/moodle` 完成 SSO 綁定。

## 快速設定

### 1. 產生存取金鑰並寫入 `.env`

```bash
python apps/mcp_server/server.py --generate-key
```

在 `.env`（本機在專案根目錄或 `apps/dcbot/.env`，手機在 `~/DCBot/.env`）加入：

```env
MCP_API_KEY=<產生的金鑰>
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

### 3. 手機 Termux 部署 + Tunnel

手機更新後，`run_host.py` 只要偵測到 `.env` 內有 `MCP_API_KEY`，就會自動隨 Discord Bot 一起啟動 `mcp_server/server.py`。Tunnel 只用 ngrok 固定網址（`.env` 設 `NGROK_AUTHTOKEN` 與 `NGROK_DOMAIN`，例 `https://captive-imperfect-unmarked.ngrok-free.dev/mcp`），host supervisor 自動守護、bot 面板沿用同一條不雙開；缺 token／網域不開 tunnel，面板與 log 會明說缺哪個設定。

### 4. 接到 ChatGPT / Claude / Gemini

- **MCP Server URL**：`https://<你的網域>/mcp`
- **Authentication**：OAuth（授權頁輸入個人 KEY）或 Bearer `MCP_API_KEY`

設定完成後即可直接問 AI：「我這週有什麼作業？」、「幫我找週四下午不衝堂的通識」、「把這門課加追蹤」。
