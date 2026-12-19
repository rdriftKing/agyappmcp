---
name: agy-claude-mcp
description: >-
  安裝、設定與使用 Antigravity (agy App / CLI) 與 Claude Code 之間的雙向 MCP 溝通橋樑（包含直接控制 Antigravity 2.0 桌面 App 對話的 antigravity MCP、從 Antigravity 呼叫 Claude Code 的 claude-code MCP，以及 Amateur 工作區的 amateur-bridge 檔案信箱 MCP）。當使用者或 Agent 需要讓 Claude Code 與 Antigravity 互相溝通、建立/傳送跨 App 對話、或重新安裝此 MCP 時，請啟用此技能。
---

# Antigravity × Claude Code 雙向 MCP 安裝與使用指南

本技能提供 **Antigravity (2.0 桌面 App / IDE / CLI)** 與 **Claude Code** 的雙向 MCP 溝通架構、全域安裝流程與工具呼叫規範。

- **全域專案路徑**：`D:\5791\agyappmcp`
- **GitHub 儲存庫**：`https://github.com/rdriftKing/agyappmcp.git`

---

## 一、一鍵安裝與修復（全域適用）

若在新電腦、新帳號或環境重置後需要安裝或修復雙向 MCP，請執行：

```powershell
python "D:\5791\agyappmcp\install_mcp.py"
```

此腳本會自動將 `D:\5791\agyappmcp` 下的 [`agy_mcp_server.py`](file:///D:/5791/agyappmcp/agy_mcp_server.py)、[`claude_mcp_server.py`](file:///D:/5791/agyappmcp/claude_mcp_server.py) 與 [`sync_env.py`](file:///D:/5791/agyappmcp/sync_env.py) 註冊至 Claude Code (`~/.claude.json`) 與 Antigravity 2.0 (`~/.gemini/config/mcp_config.json`、`hooks.json`、`sidecars/claude_mcp_bridge/sidecar.json`)。

---

## 二、工具清單與呼叫方式

### 1. 操控 Antigravity 2.0 App (`antigravity` MCP — Claude Code 與 Antigravity 自身皆可使用)

> **給 Claude Code 的重要提示**：此 MCP Server 註冊名稱為 `antigravity`，在 Claude Code 內部的完整工具名稱為 `mcp__antigravity__<工具名>`。若工具為延遲載入（Deferred Tools），請先呼叫 `ToolSearch` 搜尋 `"antigravity"` 或 `"agy_app"` 載入工具 schema，再直接呼叫以下工具（**不要**用 Bash 猜測路徑）。
>
> **給 Antigravity 2.0 自身的提示**：安裝腳本也會以 `--client antigravity` 模式將 `antigravity` MCP 註冊至 Antigravity 的 `mcp_config.json`，可透過 `call_mcp_tool`（`ServerName: "antigravity"`）呼叫以下 `agy_app_*` 與 `agy_cli_list_models`（為避免權限繞過，自身模式不開放 `agy_cli_ask`；`agy_app_new_conversation` 與 `agy_app_send_message` 預設 `wait_for_response=false`；`agy_app_send_message` 禁止自傳）。兩種模式的 `agy_app_send_message` 都必須以 `conversation_id` 或 `conversation_title` 指定對象。

- `mcp__antigravity__agy_app_status`（`agy_app_status`）：檢查與執行中 Antigravity 2.0 App (`agentapi`) 及 `agy.exe` 的連線狀態、最新對話 ID 與所屬 Project ID。
- `mcp__antigravity__agy_app_new_conversation`（`agy_app_new_conversation`）：直接在 **Antigravity 2.0 桌面 App** 開啟新對話並執行任務（參數：`prompt`, `title`, `model`, `profile`, `project_id`, `source_conversation_id`, `wait_for_response`, `timeout_seconds`；未填 `project_id` 時會自動繼承 `source_conversation_id` 或當前活躍對話所屬的 Project）。
- `mcp__antigravity__agy_app_send_message`（`agy_app_send_message`）：直接向 **Antigravity 2.0 桌面 App** 中的既有對話傳送訊息並可選擇等待回覆（參數：`message`, `conversation_id` 或 `conversation_title`（擇一必填，名稱需完全相符且唯一）, `source_conversation_id`, `wait_for_response`；不再預設最新活躍對話，AGY 自身模式禁止自傳）。
- `mcp__antigravity__agy_app_list_conversations`（`agy_app_list_conversations`）：列出 Antigravity 2.0 App 最近對話清單。
- `mcp__antigravity__agy_app_get_conversation`（`agy_app_get_conversation`）：讀取指定對話的完整紀錄 (`USER_INPUT`、`PLANNER_RESPONSE`) 與 Artifact `.md` 檔案清單。
- `mcp__antigravity__agy_app_list_projects`（`agy_app_list_projects`）：列出 Antigravity 2.0 App 已設定的所有專案 ID 與工作區路徑（支援一般資料夾與 Git 專案）。
- `mcp__antigravity__agy_cli_ask`（`agy_cli_ask`，僅 Claude Code 端可用）：透過 `agy.exe --print` 在背景執行單次詢問（參數：`prompt`, `model`, `effort`, `mode`, `cwd`, `conversation_id`, `continue_last`）。
- `mcp__antigravity__agy_cli_list_models`（`agy_cli_list_models`）：執行 `agy.exe models` 列出所有可用模型 ID。

### 2. Antigravity 2.0 App 呼叫 Claude Code (`claude-code` MCP)

在 Antigravity 2.0 App 中透過 `call_mcp_tool`（`ServerName: "claude-code"`）呼叫：
- `claude_status`：檢查本機 `claude.exe` 安裝路徑與版本。
- `claude_list_sessions`：列出這台電腦上所有**正在開啟中的 Claude Desktop App 對話視窗**（回傳每個對話的 `name` 與 `[ref]`）。
- `claude_send_message`：**直接傳送即時訊息到任何一個已經開啟的 Claude Desktop App 對話視窗並自動喚醒它**（參數：`to` 填入 `claude_list_sessions` 查到的對話名稱如 `"AGY 通訊測試 (fork)"`, `message` 填入訊息內容，`source_conversation_id` 填自己的 Antigravity 對話編號，讓回信路由與專案紀錄記得到傳送者）。工具會先通過資安出站閘門檢查，並自動附上當前 Antigravity `conversation_id` 的回信路由提示，讓 Claude 處理完後可直接用 `agy_app_send_message(wait_for_response=false)` 回傳到同一個 Antigravity 對話視窗！
- `claude_ask`：透過 `claude -p` 以**唯讀模式**詢問 Claude Code（只能 Read／Glob／Grep，不能執行指令或改檔；工作資料夾限 Amateur 工作區；回覆先過機密閘門才回傳）。參數：`prompt`, `cwd`（限工作區內）, `model`, `allowed_tools`（只能是 Read／Glob／Grep 的子集）, `resume_session_id`（只能接續 claude_ask 自己建立的 session）, `append_system_prompt`, `timeout_seconds`（上限 600）。⛔ 已移除 `dangerously_skip_permissions`、`continue_last`（2026-11-25）。

### 3. 若在 `D:\5791\Amateur_for_Ray` 工作區作業
- 正式任務交付、草稿提交與審查紀錄請遵守該工作區 `AGENTS.md` 規範，搭配 `amateur-bridge`（`bridge_inbox`、`bridge_send`、`bridge_thread`、`bridge_check_base`）使用。
- 可將兩者串聯：Claude Code 先用 `bridge.py send` 寄出正式任務信件後，呼叫 `agy_app_send_message(message="請執行 bridge_inbox 收信並處理最新任務")` 直接喚醒 Antigravity 2.0 桌面 App 視窗自動開工。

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
