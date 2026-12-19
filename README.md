# agyappmcp — Antigravity 2.0 Desktop App ↔ Claude Code 雙向 MCP Bridge

一套**零第三方套件相依（100% Python 標準函式庫）**的雙向 Model Context Protocol (MCP) 橋樑，讓 **Claude Code** 與 **Google Antigravity 2.0 桌面版 App / `agy` CLI** 可以直接互相呼叫與操控對話視窗。

---

## 核心特色

1. **直接操控 Antigravity 2.0 桌面版 App 原生介面 (`agentapi`)**：
   - 不需依賴 Chrome DevTools Protocol (CDP) 注入，也不需安裝 Node.js / Bun。
   - 直接串接 Antigravity 2.0 官方內建的 `language_server.exe agentapi` 與本機 `transcript.jsonl`，支援在桌面 App 視窗中**開新對話、向既有對話傳送訊息、同步等待 Agent 回覆完成、讀取完整對話紀錄與 Artifacts**。
2. **自動連線環境同步 (Global Sidecar + Lifecycle Hook)**：
   - 透過 [`sync_env.py`](./sync_env.py) 自動在 Antigravity 2.0 啟動或執行對話時，將最新的 `ANTIGRAVITY_LS_ADDRESS` 與 `ANTIGRAVITY_CSRF_TOKEN` 同步至本機 `bridge_env.json`（已列入 `.gitignore`，絕不外洩權杖）。
3. **雙向互通與 Antigravity 自身 Session 管理**：
   - **Claude Code → Antigravity (`antigravity` MCP)**：在 Claude Code 中直接呼叫 Antigravity 2.0 桌面 App 或 `agy.exe --print`。
   - **Antigravity → Antigravity (`antigravity` MCP, `--client antigravity`)**：讓 Antigravity 2.0 自身也能在同一個或指定 Project 中建立新 Session (`agy_app_new_conversation`)、列出專案與對話、或傳送訊息給其他 Session（自動排除 `agy_cli_ask` 權限繞過風險，並內建自我傳訊防死鎖檢查）。
   - **Antigravity → Claude Code (`claude-code` MCP)**：在 Antigravity 2.0 中直接呼叫 `claude.exe -p` 或即時傳訊至已開啟的 Claude Desktop 對話視窗。

---

## 快速安裝（全域適用）

將本專案 Clone 至本機固定目錄（例如 `D:\5791\agyappmcp`）後，執行一鍵安裝腳本：

```powershell
git clone https://github.com/rdriftKing/agyappmcp.git D:\5791\agyappmcp
cd D:\5791\agyappmcp
python install_mcp.py
```

`install_mcp.py` 會自動完成：
- 設定 Antigravity 2.0 全域 Sidecar (`~/.gemini/config/sidecars/claude_mcp_bridge/sidecar.json`) 與 Lifecycle Hook (`~/.gemini/config/hooks.json`)。
- 將 `antigravity` MCP（完整模式）註冊至 Claude Code 全域設定 (`~/.claude.json`, Scope: `user`)。
- 將 `claude-code` 與 `antigravity`（`--client antigravity` 自身管理模式）註冊至 Antigravity 全域設定 (`~/.gemini/config/mcp_config.json`) 並熱載入。
- 將 `agy-claude-mcp` 技能安裝至全域技能目錄 (`~/.gemini/config/skills/agy-claude-mcp/SKILL.md`、`~/.claude/skills/agy-claude-mcp/SKILL.md`)。

---

## MCP 工具清單

### 1. Antigravity App 控制工具 (`antigravity` MCP)

> **說明**：Claude Code 端註冊為完整模式（全部 8 個工具）；Antigravity 2.0 自身註冊為 `--client antigravity` 模式（開放以下 7 個 App／模型工具，**不暴露** `agy_cli_ask`，且 `agy_app_new_conversation` / `agy_app_send_message` 預設 `wait_for_response=false`、`agy_app_send_message` 阻擋對自己傳訊）。兩種模式的 `agy_app_send_message` 都必須以 `conversation_id` 或 `conversation_title` 明確指定對象。

| 工具名稱 | 功能說明 |
| :--- | :--- |
| `agy_app_status` | 檢查與執行中 **Antigravity 2.0 桌面 App** (`agentapi`) 及 `agy.exe` CLI 的連線狀態、最新對話 ID 與所屬 Project ID。 |
| `agy_app_new_conversation` | 直接在 **Antigravity 2.0 桌面 App** 建立新對話並發送 Prompt（支援 `title`、`project_id`、`source_conversation_id`、`model`、`profile`；未填 `project_id` 時自動繼承當前／來源對話所屬 Project）。 |
| `agy_app_send_message` | 直接傳送訊息至 **Antigravity 2.0 桌面 App** 中的既有對話（必須以 `conversation_id` 或 `conversation_title` 指定對象，不再預設最新活躍對話；AGY 自身模式阻擋自傳）。 |
| `agy_app_list_conversations` | 列出 Antigravity 2.0 桌面 App 中最近的對話清單（含標題、`conversation_id`、`idle`/`working` 狀態與最後訊息摘要）。 |
| `agy_app_get_conversation` | 讀取指定對話的完整對話紀錄（`USER_INPUT`、`PLANNER_RESPONSE`、思考過程與 Artifact `.md` 檔案清單）。 |
| `agy_app_list_projects` | 列出 Antigravity 2.0 桌面 App 中設定的所有專案 ID 與資料夾路徑（支援一般資料夾與 Git 專案）。 |
| `agy_cli_ask` | （僅 Claude Code 端）透過 `agy.exe --print` 在背景執行單次詢問或委派任務（支援指定 `model`、`effort`、`mode`、`conversation_id`）。 |
| `agy_cli_list_models` | 列出 Antigravity 支援的所有模型清單（如 `gemini-4-argon-high`、`gemini-4-neon-xhigh` 等）。 |

### 2. Antigravity 2.0 端可用工具 (`claude-code` MCP)

| 工具名稱 | 功能說明 |
| :--- | :--- |
| `claude_status` | 檢查本機 `claude.exe` 安裝路徑與版本。 |
| `claude_list_sessions` | 列出本機目前所有**正在開啟中的 Claude Desktop App 對話分頁**（名稱、`[ref]` 與 `idle`/`busy` 狀態）。 |
| `claude_send_message` | 經過出站資安閘門檢查後，**直接將訊息傳送到已開啟的 Claude Desktop App 對話視窗並自動喚醒它**（自動附帶 Antigravity `conversation_id` 回信指引，讓 Claude 可直接透過 `agy_app_send_message` 回傳至原視窗）。 |
| `claude_ask` | 透過 `claude.exe -p` 在背景唯讀模式向 Claude Code 發送詢問或請求第二意見，並取回 Claude Code 的回覆。 |

---

## Prompt 使用範例

### 在 Claude Code 裡下 Prompt：
- *「請用 `antigravity` MCP 的 `agy_app_send_message` 傳訊息給名稱為 `Amateur_Worker_high_01` 的 Antigravity 對話，請它幫我分析這段邏輯並等待它回覆。」*
- *「請用 `agy_app_new_conversation` 在 Antigravity App 開一個新對話執行 Architecture Review。」*
- *「請用 `agy_app_list_conversations` 與 `agy_app_get_conversation` 讀取剛剛 Antigravity 對話的最新結果與產出的 Artifacts。」*

### 在 Antigravity 2.0 App 裡下 Prompt：
- *「請用 `antigravity` MCP 的 `agy_app_new_conversation` 在同一個 Project 中建立一個名為 `Test_session_A` 的新 Session。」*
- *「請用 `claude-code` MCP 的 `claude_ask` 詢問 Claude Code 對這個架構的看法，並把它的回覆整理給我。」*

## 全專案紀錄（agent_logs）

`agy_app_new_conversation`、`agy_app_send_message`、`claude_send_message` 每次傳訊都會自動寫一筆紀錄（`agent_log.py`），規則依 Agent Build 資料夾的 Agent principles.md 第五條：

- **位置**：`<專案資料夾>\agent_logs\<年-月>.jsonl`，每行一筆，只往後加。專案資料夾取自 Antigravity 對話的工作區；送往 Claude 時取自接收端 Claude Code 對話的工作資料夾。找不到時寫到本 repo 的 `agent_logs_unassigned\`（不進 git）。
- **欄位**：時間、事件（開新對話／傳送／傳送失敗／回覆（同步等待）／等待回覆逾時／實際模型與要求不符）、傳送者與接收者（app、對話編號、名稱、角色）、訊息開頭固定欄位（訊息類型、問題編號、第幾次退回、退件者、此問題上次由誰放行）、要求的模型與實際模型、完整內容。
- **角色**：從對話名稱「專案名稱_角色_模型等級_序號」解析。
- **紀錄失敗不會擋下傳訊**，但工具結果會附上 `log_error`。
- **實際模型檢查**：`agy_app_new_conversation` 指定具體模型代號時，會讀 `conversations\<對話編號>.db` 確認實際模型；不符時結果帶 `model_mismatch: true`，代表被自動退回 flash 層級。
- **傳送對象必須明確指定**：`agy_app_send_message` 需給 `conversation_id` 或 `conversation_title`（名稱需完全相符且唯一），不再預設送到最近使用的對話。Antigravity 角色呼叫時請帶 `source_conversation_id`（自己的對話編號），紀錄才記得到傳送者。

### Claude Code 內部的訊息（claude_hook_log.py）

Manager 開 Claude Code 子代理（例如 Sonnet 階段的 Worker）、或用 SendMessage 傳訊給子代理時，不經過 MCP 工具，改由 Claude Code 的 Hook 記錄，寫入同一份 `agent_logs`、同樣的格式。在專案資料夾的 `.claude/settings.json` 加上：

```json
{
  "hooks": {
    "PostToolUse": [
      {"matcher": "Agent|SendMessage",
       "hooks": [{"type": "command", "command": "python \"D:\\5791\\agyappmcp\\claude_hook_log.py\""}]}
    ],
    "SubagentStop": [
      {"hooks": [{"type": "command", "command": "python \"D:\\5791\\agyappmcp\\claude_hook_log.py\""}]}
    ]
  }
}
```

- 開子代理時，`description` 請照命名規則填對話名稱（例如 `Amateur_Worker_sonnet-max_03`），紀錄靠它辨識角色與要求的模型。
- Hook 會比對子代理回傳的 `resolvedModel`；與名稱中的模型不符（例如被 fork 模式蓋成 Opus）時另記「實際模型與要求不符」。
- 子代理在背景執行時，回覆不在 Agent 工具的結果裡，由 SubagentStop 記錄；兩邊都拿到同一則回覆時只記一次。
- 只記錄角色子代理（description 符合命名規則，或類型為 worker-sonnet）；Manager 自己的輔助子代理（例如 Explore）不記錄。
- 2026-12-19 在 Claude Code 桌面版實測：worker-sonnet 子代理實際以 claude-sonnet-5-5、Effort max 執行，未被預設的 fork 模式蓋掉。
- Hook 出任何錯都不會擋下 Claude Code 的動作。自我測試：`python claude_hook_log.py --selftest`。

### 實際模型的判斷方式

先讀 Antigravity 對話紀錄裡每則回覆的 `model` 欄位（Antigravity 2.39 起提供，最準確）；對話還沒有回覆時，改讀 `conversations\<對話編號>.db` 的執行設定。
