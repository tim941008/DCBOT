# NTUST Campus Assistant Monorepo

本儲存庫採用 Monorepo 架構管理多個應用程式與未來共用模組，避免專案侷限於單一平台。

## 目錄結構

```text
.
├── apps/
│   ├── dcbot/             # Discord 校園小幫手 Bot（查課、課表、排課、Moodle、語音、AI）
│   ├── mcp_server/        # 唯讀 MCP Server（供 ChatGPT / Claude / Gemini 查詢 Moodle、查課、課表）
│   └── android_host/      # Android 管家 App（MiniCloudHost）與 Termux 守護進程
├── packages/              # 預留給未來跨應用共用的核心模組
├── docs/                  # 專案設計與交接文件
└── .github/workflows/     # CI 測試與 Android APK 自動建置發佈
```

## 快速開始

### 1. Discord Bot（`apps/dcbot`）

詳見 [`apps/dcbot/README.md`](apps/dcbot/README.md)。

```bash
cd apps/dcbot
pip install -r requirements.txt
python main.py
```

執行單元測試：

```bash
cd apps/dcbot
python -m unittest discover -s tests -p "test_*.py" -v
```

### 2. Campus MCP Server（`apps/mcp_server`）

供 Gemini、ChatGPT、Claude 透過標準 OAuth 2.1 + Streamable HTTP（`/mcp`）存取 Moodle、查課與個人課表，並支援擴充作業繳交等進階工具。完整架構與部署文件見 [`docs/MCP_SERVER.md`](docs/MCP_SERVER.md)（快速啟動見 [`apps/mcp_server/README.md`](apps/mcp_server/README.md)）。

```bash
python apps/mcp_server/server.py --generate-key
python apps/mcp_server/server.py
```

### 3. Android Host（`apps/android_host`）

- Android 管家 App 原始碼位於 `apps/android_host/MiniCloudHost/`
- Termux 守護與自動部署腳本位於 `apps/android_host/scripts/run_host.py`
- 詳細部署與交接說明請見 [`docs/HANDOFF_ANDROID_HOST.md`](docs/HANDOFF_ANDROID_HOST.md)
