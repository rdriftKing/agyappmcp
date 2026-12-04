#!/usr/bin/env python3
"""
Antigravity <-> Claude Code MCP Server (agy_mcp_server.py)

Provides Model Context Protocol (MCP) tools that allow Claude Code AND
Antigravity 2.0 itself (`--client antigravity`) to:
1. Directly interact with the running Antigravity 2.0 Desktop App via `agentapi`:
   - Start new conversations in the Antigravity 2.0 UI (`agy_app_new_conversation`)
   - Send messages to existing conversations in the Antigravity 2.0 UI (`agy_app_send_message`)
   - List recent conversations and their live status (`agy_app_list_conversations`)
   - Read full conversation transcripts & artifacts (`agy_app_get_conversation`)
   - List configured Antigravity 2.0 projects (`agy_app_list_projects`)
   - Check live connection status (`agy_app_status`)
2. Directly invoke the Antigravity CLI (`agy.exe`):
   - List all available AI models (`agy_cli_list_models`)
   - Run non-interactive prompts with model/effort/mode selection (`agy_cli_ask`, Claude Code client only)

Client modes:
  - Default (`--client claude`): full toolset for Claude Code.
  - Self mode (`--client antigravity` or `--self`): registered inside Antigravity 2.0's
    `mcp_config.json`; omits `agy_cli_ask` (no permission-bypass vector), requires explicit
    `conversation_id` on `agy_app_send_message` with self-send deadlock protection, and
    inherits the active conversation's project when `project_id` is omitted.

Self-test (no live sessions created):  python agy_mcp_server.py --selftest
"""

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SERVER_NAME = "antigravity"
SERVER_VERSION = "1.2.0"

ANTIGRAVITY_CLIENT_TOOLS = frozenset({
    "agy_app_status",
    "agy_app_new_conversation",
    "agy_app_send_message",
    "agy_app_list_conversations",
    "agy_app_get_conversation",
    "agy_app_list_projects",
    "agy_cli_list_models",
})

_CLIENT_MODE_OVERRIDE: str | None = None


def _parse_client_mode(argv: list[str] | None = None) -> str:
    args = sys.argv[1:] if argv is None else argv
    for i, tok in enumerate(args):
        if tok in ("--self", "--antigravity-client"):
            return "antigravity"
        if tok == "--client" and i + 1 < len(args):
            val = args[i + 1].strip().lower()
            return "antigravity" if val in ("antigravity", "agy", "self") else val
        if tok.startswith("--client="):
            val = tok.split("=", 1)[1].strip().lower()
            return "antigravity" if val in ("antigravity", "agy", "self") else val
    env_mode = os.environ.get("AGY_MCP_CLIENT", "").strip().lower()
    if env_mode in ("antigravity", "agy", "self"):
        return "antigravity"
    return "claude"


def get_client_mode() -> str:
    if _CLIENT_MODE_OVERRIDE is not None:
        return _CLIENT_MODE_OVERRIDE
    return _parse_client_mode()

BRIDGE_DIR = Path(__file__).resolve().parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))
import agent_log  # noqa: E402  全專案紀錄（Agent principles.md 第五條）
BRIDGE_ENV_FILE = BRIDGE_DIR / "bridge_env.json"

HOME = Path.home()
LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA", str(HOME / "AppData" / "Local")))
DEFAULT_AGENTAPI_EXE = str(LOCAL_APPDATA / "Programs" / "antigravity" / "resources" / "bin" / "language_server.exe")
DEFAULT_APP_DATA_DIR = str(HOME / ".gemini" / "antigravity")
DEFAULT_CONFIG_DIR = str(HOME / ".gemini" / "config")
DEFAULT_AGY_CLI_EXE = str(LOCAL_APPDATA / "agy" / "bin" / "agy.exe")

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
UUID_SEARCH_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
TITLE_PBTXT_RE = re.compile(r'title:\s*"((?:[^"\\]|\\.)*)"')


def get_caller_claude_session() -> dict[str, Any] | None:
    """Identify the calling Claude Code session by matching os.getppid() against ~/.claude/sessions/<pid>.json."""
    sessions_dir = HOME / ".claude" / "sessions"
    if not sessions_dir.exists():
        return None
    ppid = os.getppid()
    direct_file = sessions_dir / f"{ppid}.json"
    if direct_file.exists():
        try:
            data = json.loads(direct_file.read_text(encoding="utf-8", errors="replace"))
            return {
                "pid": data.get("pid", ppid),
                "session_id": data.get("sessionId", ""),
                "name": data.get("name", ""),
                "cwd": data.get("cwd", ""),
                "entrypoint": data.get("entrypoint", ""),
            }
        except Exception:
            pass
    return None


def format_claude_sender_footer() -> str:
    info = get_caller_claude_session()
    if not info:
        return ""
    sid = info.get("session_id") or "unknown"
    name = info.get("name") or sid
    pid = info.get("pid") or ""
    return (
        f"\n\n[Sender routing: Sent from Claude Code session \"{name}\" "
        f"(session_id: {sid}, pid: {pid}). "
        f"To message this Claude session directly from Antigravity, call claude_send_message(to=\"{name}\", message=\"...\").]"
    )


def load_bridge_env() -> dict[str, Any]:
    data: dict[str, Any] = {}
    if BRIDGE_ENV_FILE.exists():
        try:
            data = json.loads(BRIDGE_ENV_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    for k in [
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_AGENTAPI_EXE",
        "ANTIGRAVITY_APP_DATA_DIR",
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    ]:
        if os.environ.get(k):
            data[k] = os.environ[k]

    if not data.get("ANTIGRAVITY_AGENTAPI_EXE"):
        data["ANTIGRAVITY_AGENTAPI_EXE"] = DEFAULT_AGENTAPI_EXE
    if not data.get("ANTIGRAVITY_APP_DATA_DIR"):
        data["ANTIGRAVITY_APP_DATA_DIR"] = DEFAULT_APP_DATA_DIR
    if not data.get("AGY_CLI_EXE"):
        if os.path.exists(DEFAULT_AGY_CLI_EXE):
            data["AGY_CLI_EXE"] = DEFAULT_AGY_CLI_EXE
        else:
            which_agy = shutil.which("agy")
            data["AGY_CLI_EXE"] = which_agy or DEFAULT_AGY_CLI_EXE
    return data


def get_app_data_dir() -> Path:
    b = load_bridge_env()
    return Path(b.get("ANTIGRAVITY_APP_DATA_DIR", DEFAULT_APP_DATA_DIR))


def _decode_folder_uri(uri: str) -> str:
    if not uri:
        return ""
    if uri.startswith("file:///"):
        return urllib.parse.unquote(uri[len("file:///"):])
    return urllib.parse.unquote(uri)


def _norm_path(path_str: str) -> str:
    return path_str.replace("\\", "/").rstrip("/").lower()


def _extract_project_folders(data: dict[str, Any]) -> list[str]:
    resources = (data.get("projectResources") or {}).get("resources") or []
    folders: list[str] = []
    for r in resources:
        if not isinstance(r, dict):
            continue
        direct = r.get("folderUri")
        if isinstance(direct, str) and direct:
            decoded = _decode_folder_uri(direct)
            if decoded and decoded not in folders:
                folders.append(decoded)
        for v in r.values():
            if isinstance(v, dict):
                nested = v.get("folderUri")
                if isinstance(nested, str) and nested:
                    decoded = _decode_folder_uri(nested)
                    if decoded and decoded not in folders:
                        folders.append(decoded)
    return folders


def resolve_project_id(project_id_or_name: str | None, projects_dir: Path | None = None) -> str | None:
    if not project_id_or_name:
        return None
    val = project_id_or_name.strip()
    if not val:
        return None
    if UUID_RE.match(val) or val in ("outside-of-project", "default-cli-project"):
        return val
    # Try matching project name, ID, full folder path, or folder basename from ~/.gemini/config/projects/*.json
    pdir = projects_dir if projects_dir is not None else (Path(DEFAULT_CONFIG_DIR) / "projects")
    if pdir.exists():
        val_lower = val.lower()
        val_norm = _norm_path(val)
        for p in sorted(pdir.glob("*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                pid = data.get("id", p.stem)
                pname = str(data.get("name", "")).strip()
                if pname.lower() == val_lower or str(pid).lower() == val_lower:
                    return pid
                for folder in _extract_project_folders(data):
                    fnorm = _norm_path(folder)
                    if fnorm == val_norm or fnorm.endswith("/" + val_norm):
                        return pid
            except Exception:
                pass
    return val


def get_conversation_project_id(conv_id: str) -> str | None:
    if not conv_id:
        return None
    try:
        meta = run_agentapi(["get-conversation-metadata", conv_id], timeout=5)
    except Exception:
        return None
    if isinstance(meta, dict):
        pid = (
            ((meta.get("response") or {}).get("conversationMetadata") or {})
            .get("metadata", {})
            .get("projectId")
        )
        if isinstance(pid, str) and pid.strip():
            return pid.strip()
    return None


def resolve_effective_project_id(
    project_id: str | None = None,
    source_conversation_id: str | None = None,
    app_data: Path | None = None,
) -> str | None:
    resolved = resolve_project_id(project_id)
    if resolved:
        return resolved

    if source_conversation_id and source_conversation_id.strip():
        pid = get_conversation_project_id(source_conversation_id.strip())
        if pid:
            return pid

    data_dir = app_data or get_app_data_dir()
    latest_conv = get_most_recent_conversation_id(data_dir)
    if latest_conv:
        pid = get_conversation_project_id(latest_conv)
        if pid:
            return pid

    b = load_bridge_env()
    fallback = str(b.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
    return fallback or None


def _is_conversation_executing_tool(app_data: Path, conv_id: str, tool_name: str) -> bool:
    steps, _, _ = read_transcript_lines(app_data, conv_id)
    for s in reversed(steps):
        stype = s.get("type", "")
        if stype == "PLANNER_RESPONSE":
            if s.get("status") == "DONE":
                return False
            for c in s.get("tool_calls") or []:
                if not isinstance(c, dict):
                    continue
                cname = str(c.get("name") or "")
                cargs = c.get("args") or {}
                if cname == tool_name or cname.endswith(f"_{tool_name}"):
                    return True
                if isinstance(cargs, dict) and str(cargs.get("ToolName") or "") == tool_name:
                    return True
            return False
        if stype in ("USER_INPUT", "ERROR_MESSAGE"):
            return False
    return False


def run_agentapi(args: list[str], project_id: str | None = None, timeout: int = 30) -> dict[str, Any]:
    b = load_bridge_env()
    exe = b.get("ANTIGRAVITY_AGENTAPI_EXE", DEFAULT_AGENTAPI_EXE)
    if not os.path.exists(exe):
        raise RuntimeError(f"Antigravity language_server executable not found at: {exe}")

    ls_addr = b.get("ANTIGRAVITY_LS_ADDRESS")
    csrf = b.get("ANTIGRAVITY_CSRF_TOKEN")
    if not ls_addr or not csrf:
        raise RuntimeError(
            "Missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN in bridge_env.json. "
            "Please open or run a prompt in the Antigravity 2.0 Desktop App so the session hook syncs the token."
        )

    env = os.environ.copy()
    env["ANTIGRAVITY_LS_ADDRESS"] = str(ls_addr)
    env["ANTIGRAVITY_CSRF_TOKEN"] = str(csrf)
    env["ANTIGRAVITY_AGENTAPI_EXE"] = str(exe)
    resolved_pid = resolve_project_id(project_id)
    if resolved_pid:
        env["ANTIGRAVITY_PROJECT_ID"] = str(resolved_pid)
    elif b.get("ANTIGRAVITY_PROJECT_ID"):
        env["ANTIGRAVITY_PROJECT_ID"] = str(b["ANTIGRAVITY_PROJECT_ID"])

    cmd = [exe, "agentapi", *args]
    proc = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"agentapi failed (exit {proc.returncode}): {err_msg}")

    out = (proc.stdout or "").strip()
    if not out:
        return {}
    try:
        return json.loads(out)
    except Exception:
        return {"raw_output": out}


def extract_conversation_id(obj: Any) -> str | None:
    if isinstance(obj, dict):
        for k in ("conversationId", "conversation_id", "id"):
            val = obj.get(k)
            if isinstance(val, str) and UUID_RE.match(val):
                return val
        for v in obj.values():
            found = extract_conversation_id(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = extract_conversation_id(item)
            if found:
                return found
    elif isinstance(obj, str):
        m = UUID_SEARCH_RE.search(obj)
        if m:
            return m.group(0)
    return None


def get_conversation_title(app_data: Path, conv_id: str) -> str:
    pbtxt = app_data / "annotations" / f"{conv_id}.pbtxt"
    if pbtxt.exists():
        try:
            text = pbtxt.read_text(encoding="utf-8", errors="replace")
            m = TITLE_PBTXT_RE.search(text)
            if m:
                return m.group(1).encode("utf-8").decode("unicode_escape", errors="replace")
        except Exception:
            pass
    return ""


def read_transcript_lines(app_data: Path, conv_id: str) -> tuple[list[dict[str, Any]], Path, Path]:
    logs_dir = app_data / "brain" / conv_id / ".system_generated" / "logs"
    compact_path = logs_dir / "transcript.jsonl"
    full_path = logs_dir / "transcript_full.jsonl"
    if not compact_path.exists():
        return [], compact_path, full_path

    steps: list[dict[str, Any]] = []
    try:
        raw_lines = compact_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return [], compact_path, full_path

    full_lines: list[str] | None = None

    for idx, line in enumerate(raw_lines):
        line = line.strip()
        if not line:
            continue
        try:
            step = json.loads(line)
        except Exception:
            continue
        if not isinstance(step, dict):
            continue

        trunc = step.get("truncated_fields")
        if isinstance(trunc, list) and ("content" in trunc or "thinking" in trunc) and full_path.exists():
            if full_lines is None:
                try:
                    full_lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
                except Exception:
                    full_lines = []
            if idx < len(full_lines):
                try:
                    full_step = json.loads(full_lines[idx])
                    if isinstance(full_step, dict):
                        step = full_step
                except Exception:
                    pass
        steps.append(step)
    return steps, compact_path, full_path


def is_turn_idle(steps: list[dict[str, Any]]) -> tuple[bool, str, str]:
    if not steps:
        return False, "", ""

    for i in range(len(steps) - 1, -1, -1):
        step = steps[i]
        stype = step.get("type", "")
        status = step.get("status", "")
        if stype == "ERROR_MESSAGE":
            return True, "", str(step.get("error") or step.get("content") or "Model error")
        if stype == "GENERIC":
            return False, "", ""
        if stype == "USER_INPUT":
            return False, "", ""
        if stype == "PLANNER_RESPONSE":
            calls = step.get("tool_calls") or []
            if len(calls) == 0 and status == "DONE":
                return True, str(step.get("content") or ""), ""
            return False, "", ""
    return False, "", ""


def wait_for_conversation_turn(
    app_data: Path,
    conv_id: str,
    baseline_step_count: int,
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    deadline = time.time() + timeout_seconds
    saw_new_step = False

    while time.time() < deadline:
        steps, _, _ = read_transcript_lines(app_data, conv_id)
        if len(steps) > baseline_step_count:
            saw_new_step = True
            new_steps = steps[baseline_step_count:]
            has_planner = any(s.get("type") == "PLANNER_RESPONSE" for s in new_steps)
            if has_planner:
                idle, reply, err = is_turn_idle(steps)
                if idle:
                    return {
                        "completed": True,
                        "conversation_id": conv_id,
                        "reply": reply,
                        "error": err,
                        "total_steps": len(steps),
                    }
        time.sleep(1.0)

    steps, _, _ = read_transcript_lines(app_data, conv_id)
    _, partial_reply, err = is_turn_idle(steps)
    return {
        "completed": False,
        "timed_out": True,
        "saw_new_step": saw_new_step,
        "conversation_id": conv_id,
        "partial_reply": partial_reply,
        "error": err,
        "total_steps": len(steps),
        "note": f"Turn still running after {timeout_seconds}s. Use agy_app_get_conversation with conversation_id='{conv_id}' to fetch the result.",
    }


def find_newest_conversation_since(app_data: Path, before_ids: set[str], start_time: float, timeout: float = 10.0) -> str | None:
    brain_dir = app_data / "brain"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if brain_dir.exists():
            candidates: list[tuple[float, str]] = []
            for d in brain_dir.iterdir():
                if d.is_dir() and UUID_RE.match(d.name):
                    if d.name not in before_ids:
                        candidates.append((d.stat().st_mtime, d.name))
            if candidates:
                candidates.sort(reverse=True)
                return candidates[0][1]
        time.sleep(0.4)
    return None


def get_most_recent_conversation_id(app_data: Path) -> str | None:
    b = load_bridge_env()
    brain_dir = app_data / "brain"
    if brain_dir.exists():
        candidates: list[tuple[float, str]] = []
        for d in brain_dir.iterdir():
            if not (d.is_dir() and UUID_RE.match(d.name)):
                continue
            tr = d / ".system_generated" / "logs" / "transcript.jsonl"
            mtime = tr.stat().st_mtime if tr.exists() else d.stat().st_mtime
            candidates.append((mtime, d.name))
        if candidates:
            candidates.sort(reverse=True)
            return candidates[0][1]
    return b.get("ANTIGRAVITY_CONVERSATION_ID")


# ============================================================================
# 傳送對象解析與全專案紀錄
# ============================================================================

def resolve_conversation_by_title(app_data: Path, title: str) -> str:
    """用對話名稱找對話編號：必須剛好一個完全相符，否則報錯（避免送錯角色）。"""
    want = (title or "").strip()
    brain_dir = app_data / "brain"
    matches: list[str] = []
    if brain_dir.exists():
        for d in brain_dir.iterdir():
            if d.is_dir() and UUID_RE.match(d.name) and agent_log.get_agy_title(app_data, d.name).strip() == want:
                matches.append(d.name)
    if not matches:
        raise ValueError(
            f"找不到名稱為 '{want}' 的 Antigravity 對話（名稱須完全相符）。可用 agy_app_list_conversations 查詢。"
        )
    if len(matches) > 1:
        raise ValueError(
            f"名稱 '{want}' 對應到 {len(matches)} 個對話：{', '.join(sorted(matches))}。"
            "請改用 conversation_id 指定，並依命名規則讓名稱不重複。"
        )
    return matches[0]


def resolve_target_conversation(app_data: Path, args: dict[str, Any]) -> str:
    """傳送對象必須明確指定（conversation_id 或 conversation_title），不再預設送到最近使用的對話。"""
    conv_id = str(args.get("conversation_id") or "").strip()
    title = str(args.get("conversation_title") or "").strip()
    if conv_id and title:
        by_title = resolve_conversation_by_title(app_data, title)
        if by_title != conv_id:
            raise ValueError(
                f"conversation_id '{conv_id}' 與 conversation_title '{title}'（{by_title}）不是同一個對話。"
            )
        return conv_id
    if conv_id:
        return conv_id
    if title:
        return resolve_conversation_by_title(app_data, title)
    raise ValueError(
        "必須指定傳送對象：conversation_id 或 conversation_title 擇一。"
        "不指定時不再預設送到最近使用的對話，以免同時開多個角色時送錯對象。"
    )


def _workspace_folder(uri: str) -> str:
    folder = _decode_folder_uri(uri)
    # Windows 為 file:///d:/... → d:/...；POSIX 為 file:///home/... → 需補回開頭的 /
    if folder and not re.match(r"^[A-Za-z]:", folder) and not folder.startswith("/") and uri.startswith("file:///"):
        folder = "/" + folder
    return folder


def get_conversation_workspace(conv_id: str) -> str | None:
    """對話所屬的工作區資料夾＝專案資料夾，紀錄寫在這裡的 agent_logs/。"""
    if not conv_id:
        return None
    try:
        meta = run_agentapi(["get-conversation-metadata", conv_id], timeout=5)
    except Exception:
        return None
    md = (((meta or {}).get("response") or {}).get("conversationMetadata") or {}).get("metadata") or {}
    for ws in md.get("workspaces") or []:
        if isinstance(ws, dict):
            folder = _workspace_folder(str(ws.get("workspaceFolderAbsoluteUri") or ""))
            if folder:
                return folder
    for uri in md.get("workspaceUris") or []:
        folder = _workspace_folder(str(uri))
        if folder:
            return folder
    return None


def find_calling_conversation(app_data: Path, tool_name: str, exclude: str = "", scan_limit: int = 30) -> str:
    """Antigravity 自身呼叫時，找出「正在執行這個工具」的對話＝傳送者；不是剛好一個就回傳空字串。"""
    brain_dir = app_data / "brain"
    if not brain_dir.exists():
        return ""
    entries: list[tuple[float, str]] = []
    for d in brain_dir.iterdir():
        if d.is_dir() and UUID_RE.match(d.name) and d.name != exclude:
            tr = d / ".system_generated" / "logs" / "transcript.jsonl"
            entries.append(((tr.stat().st_mtime if tr.exists() else d.stat().st_mtime), d.name))
    entries.sort(reverse=True)
    hits = [cid for _, cid in entries[:scan_limit] if _is_conversation_executing_tool(app_data, cid, tool_name)]
    return hits[0] if len(hits) == 1 else ""


def describe_sender(app_data: Path, args: dict[str, Any], tool_name: str, exclude: str = "") -> dict[str, Any]:
    """傳送者資訊：Claude 端為 Claude Code 對話；Antigravity 端為來源對話。"""
    if get_client_mode() == "antigravity":
        cid = str(args.get("source_conversation_id") or "").strip() or find_calling_conversation(app_data, tool_name, exclude)
        title = agent_log.get_agy_title(app_data, cid) if cid else ""
        return {"app": "antigravity", "conversation_id": cid or "unknown", "name": title,
                "role": agent_log.parse_role(title)}
    info = get_caller_claude_session() or {}
    name = str(info.get("name") or "")
    return {"app": "claude", "conversation_id": str(info.get("session_id") or "unknown"), "name": name,
            "role": agent_log.parse_role(name) or ("Manager" if not name else "")}


def log_message(project_dir: str | None, sender: dict[str, Any], receiver: dict[str, Any],
                content: str, event: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    rec: dict[str, Any] = {"event": event, "project_dir": project_dir or "", "from": sender, "to": receiver}
    rec.update(agent_log.parse_header(content))
    if extra:
        rec.update(extra)
    rec["content"] = content
    return agent_log.append_record(project_dir, rec)


# ============================================================================
# Tool Implementations
# ============================================================================

def tool_agy_app_status(_args: dict[str, Any]) -> dict[str, Any]:
    b = load_bridge_env()
    app_data = get_app_data_dir()
    latest_conv = get_most_recent_conversation_id(app_data)
    client_mode = get_client_mode()

    agentapi_ok = False
    agentapi_detail = ""
    latest_project_id = None
    if latest_conv and b.get("ANTIGRAVITY_LS_ADDRESS") and b.get("ANTIGRAVITY_CSRF_TOKEN"):
        try:
            res = run_agentapi(["get-conversation-metadata", latest_conv], timeout=10)
            agentapi_ok = bool(res)
            agentapi_detail = "Connected to running Antigravity 2.0 language_server via agentapi."
            if isinstance(res, dict):
                latest_project_id = (
                    ((res.get("response") or {}).get("conversationMetadata") or {})
                    .get("metadata", {})
                    .get("projectId")
                ) or None
        except Exception as e:
            agentapi_detail = str(e)
    else:
        agentapi_detail = "Bridge environment not yet populated or no recent conversation found."

    agy_cli = b.get("AGY_CLI_EXE", DEFAULT_AGY_CLI_EXE)
    cli_exists = os.path.exists(agy_cli) or bool(shutil.which(agy_cli))

    return {
        "client_mode": client_mode,
        "antigravity_app_connected": agentapi_ok,
        "agentapi_status": agentapi_detail,
        "ls_address": b.get("ANTIGRAVITY_LS_ADDRESS"),
        "app_data_dir": str(app_data),
        "latest_conversation_id": latest_conv,
        "latest_conversation_title": get_conversation_title(app_data, latest_conv) if latest_conv else "",
        "latest_conversation_project_id": latest_project_id,
        "bridge_env_project_id": b.get("ANTIGRAVITY_PROJECT_ID"),
        "bridge_env_updated_at": b.get("updated_at"),
        "agy_cli_installed": cli_exists,
        "agy_cli_path": agy_cli,
        "caller_claude_session": None if client_mode == "antigravity" else get_caller_claude_session(),
    }


def tool_agy_app_new_conversation(args: dict[str, Any]) -> dict[str, Any]:
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("'prompt' is required.")

    client_mode = get_client_mode()
    default_wait = False if client_mode == "antigravity" else True

    model = str(args.get("model") or "pro").strip() or "pro"
    title = str(args.get("title") or "").strip()
    profile = str(args.get("profile") or "").strip()
    project_id = str(args.get("project_id") or "").strip() or None
    source_conv_id = str(args.get("source_conversation_id") or "").strip() or None
    wait_for_response = bool(args.get("wait_for_response", default_wait))
    timeout_seconds = int(args.get("timeout_seconds", 120))

    app_data = get_app_data_dir()
    effective_project_id = resolve_effective_project_id(
        project_id=project_id,
        source_conversation_id=source_conv_id,
        app_data=app_data,
    )

    brain_dir = app_data / "brain"
    before_ids = {d.name for d in brain_dir.iterdir() if d.is_dir()} if brain_dir.exists() else set()
    start_ts = time.time()

    footer = "" if client_mode == "antigravity" else format_claude_sender_footer()
    full_prompt = prompt + footer
    cmd_args = ["new-conversation", f"--model={model}"]
    if title:
        cmd_args.append(f"--title={title}")
    if profile:
        cmd_args.append(f"--profile={profile}")
    cmd_args.append(full_prompt)

    api_res = run_agentapi(cmd_args, project_id=effective_project_id, timeout=30)
    conv_id = extract_conversation_id(api_res)
    if not conv_id:
        conv_id = find_newest_conversation_since(app_data, before_ids, start_ts, timeout=8.0)

    resolved_title = title or (get_conversation_title(app_data, conv_id) if conv_id else "")
    result: dict[str, Any] = {
        "status": "started",
        "client_mode": client_mode,
        "conversation_id": conv_id,
        "project_id": effective_project_id,
        "model": model,
        "title": resolved_title,
        "caller_claude_session": None if client_mode == "antigravity" else get_caller_claude_session(),
        "agentapi_response": api_res,
    }

    # 確認實際模型：指定的代號不能用時，Antigravity 會悄悄改用 flash 層級，不會報錯
    actual_model = None
    if conv_id and agent_log.is_specific_model(model):
        actual_model = agent_log.detect_actual_model(app_data, conv_id, wait_seconds=15)
        result["actual_model"] = actual_model
        if actual_model is None:
            result["model_check"] = "無法讀取實際模型，請手動確認。"
        elif actual_model != model:
            result["model_mismatch"] = True
            result["model_check"] = f"實際模型 {actual_model} 與要求的 {model} 不符（可能被退回 flash 層級），不可繼續使用此對話。"
        else:
            result["model_check"] = "實際模型與要求相符。"

    project_dir = get_conversation_workspace(conv_id) if conv_id else None
    sender = describe_sender(app_data, args, "agy_app_new_conversation", exclude=conv_id or "")
    receiver = {"app": "antigravity", "conversation_id": conv_id or "unknown", "name": resolved_title,
                "role": agent_log.parse_role(resolved_title)}
    log_extra = {"requested_model": model, "actual_model": actual_model, "profile": profile}
    result.update(log_message(project_dir, sender, receiver, prompt, "開新對話", log_extra))
    if result.get("model_mismatch"):
        agent_log.append_record(project_dir, {"event": "實際模型與要求不符", "project_dir": project_dir or "",
                                              "to": receiver, "requested_model": model, "actual_model": actual_model})

    if wait_for_response and conv_id:
        wait_res = wait_for_conversation_turn(
            app_data=app_data,
            conv_id=conv_id,
            baseline_step_count=0,
            timeout_seconds=timeout_seconds,
        )
        result.update(wait_res)
        _log_sync_reply(project_dir, receiver, sender, wait_res)

    return result


def _log_sync_reply(project_dir: str | None, replier: dict[str, Any], to: dict[str, Any], wait_res: dict[str, Any]) -> None:
    """呼叫端等待回覆時，對方的回覆也是一則角色之間的訊息，要一併記錄。"""
    reply = str(wait_res.get("reply") or "")
    partial = str(wait_res.get("partial_reply") or "")
    err = str(wait_res.get("error") or "")
    if reply:
        log_message(project_dir, replier, to, reply, "回覆（同步等待）")
    elif wait_res.get("timed_out"):
        agent_log.append_record(project_dir, {"event": "等待回覆逾時", "project_dir": project_dir or "",
                                              "from": replier, "to": to, "partial_reply": partial, "error": err})
    elif err:
        agent_log.append_record(project_dir, {"event": "等待回覆失敗", "project_dir": project_dir or "",
                                              "from": replier, "to": to, "error": err})


def tool_agy_app_send_message(args: dict[str, Any]) -> dict[str, Any]:
    message = str(args.get("message") or "").strip()
    if not message:
        raise ValueError("'message' is required.")

    client_mode = get_client_mode()
    default_wait = False if client_mode == "antigravity" else True

    app_data = get_app_data_dir()
    source_conv_id = str(args.get("source_conversation_id") or "").strip() or None
    # 必須明確指定對象（conversation_id 或 conversation_title），錯誤訊息含 'conversation_id' 字樣
    conv_id = resolve_target_conversation(app_data, args)

    if client_mode == "antigravity":
        if source_conv_id and source_conv_id == conv_id:
            raise ValueError("Cannot send a message to the calling conversation itself.")
        if _is_conversation_executing_tool(app_data, conv_id, "agy_app_send_message"):
            raise ValueError(
                f"Refused self-send: target conversation '{conv_id}' is currently executing agy_app_send_message."
            )

    title = str(args.get("title") or "").strip()
    project_id = str(args.get("project_id") or "").strip() or None
    wait_for_response = bool(args.get("wait_for_response", default_wait))
    timeout_seconds = int(args.get("timeout_seconds", 120))

    steps_before, _, _ = read_transcript_lines(app_data, conv_id)
    baseline_count = len(steps_before)

    footer = "" if client_mode == "antigravity" else format_claude_sender_footer()
    full_message = message + footer
    cmd_args = ["send-message"]
    if title:
        cmd_args.extend(["--title", title])
    cmd_args.extend([conv_id, full_message])

    project_dir = get_conversation_workspace(conv_id)
    target_title = agent_log.get_agy_title(app_data, conv_id)
    sender = describe_sender(app_data, args, "agy_app_send_message", exclude=conv_id)
    receiver = {"app": "antigravity", "conversation_id": conv_id, "name": target_title,
                "role": agent_log.parse_role(target_title)}
    target_model = agent_log.detect_actual_model(app_data, conv_id)
    try:
        api_res = run_agentapi(cmd_args, project_id=project_id, timeout=30)
    except Exception as e:
        log_message(project_dir, sender, receiver, message, "傳送失敗",
                    {"error": f"{type(e).__name__}: {e}", "actual_model": target_model})
        raise
    log_info = log_message(project_dir, sender, receiver, message, "傳送", {"actual_model": target_model})
    result: dict[str, Any] = {
        "status": "sent",
        "client_mode": client_mode,
        "conversation_id": conv_id,
        "conversation_title": get_conversation_title(app_data, conv_id),
        "baseline_steps": baseline_count,
        "caller_claude_session": None if client_mode == "antigravity" else get_caller_claude_session(),
        "agentapi_response": api_res,
    }
    result.update(log_info)

    if wait_for_response:
        wait_res = wait_for_conversation_turn(
            app_data=app_data,
            conv_id=conv_id,
            baseline_step_count=baseline_count,
            timeout_seconds=timeout_seconds,
        )
        result.update(wait_res)
        _log_sync_reply(project_dir, receiver, sender, wait_res)

    return result


def tool_agy_app_list_conversations(args: dict[str, Any]) -> dict[str, Any]:
    limit = max(1, min(50, int(args.get("limit", 10))))
    app_data = get_app_data_dir()
    brain_dir = app_data / "brain"
    if not brain_dir.exists():
        return {"conversations": []}

    entries: list[tuple[float, Path]] = []
    for d in brain_dir.iterdir():
        if not (d.is_dir() and UUID_RE.match(d.name)):
            continue
        tr = d / ".system_generated" / "logs" / "transcript.jsonl"
        mtime = tr.stat().st_mtime if tr.exists() else d.stat().st_mtime
        entries.append((mtime, d))

    entries.sort(key=lambda x: x[0], reverse=True)
    conversations = []
    for mtime, d in entries[:limit]:
        conv_id = d.name
        title = get_conversation_title(app_data, conv_id)
        steps, _, _ = read_transcript_lines(app_data, conv_id)
        idle, last_reply, err = is_turn_idle(steps)

        last_user = ""
        for s in reversed(steps):
            if s.get("type") == "USER_INPUT" and s.get("content"):
                last_user = str(s.get("content"))[:200]
                break

        if not last_reply:
            for s in reversed(steps):
                if s.get("type") == "PLANNER_RESPONSE" and s.get("content"):
                    last_reply = str(s.get("content"))
                    break

        conversations.append({
            "conversation_id": conv_id,
            "title": title or (last_user[:60] if last_user else "(Untitled)"),
            "status": "idle" if idle else ("empty" if not steps else "working"),
            "steps_count": len(steps),
            "last_updated": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
            "last_user_input": last_user,
            "last_agent_reply_preview": (last_reply[:300] + "…") if len(last_reply) > 300 else last_reply,
            "error": err,
        })

    return {"conversations": conversations, "total_found": len(entries)}


def tool_agy_app_get_conversation(args: dict[str, Any]) -> dict[str, Any]:
    app_data = get_app_data_dir()
    conv_id = args.get("conversation_id", "").strip()
    if not conv_id:
        conv_id = get_most_recent_conversation_id(app_data) or ""
    if not conv_id:
        raise ValueError("No conversation_id provided and could not determine most recent conversation.")

    max_turns = max(1, min(100, int(args.get("max_turns", 15))))
    include_thinking = bool(args.get("include_thinking", False))

    steps, _, _ = read_transcript_lines(app_data, conv_id)
    idle, _, err = is_turn_idle(steps)

    turns = []
    for s in steps:
        stype = s.get("type")
        if stype in ("USER_INPUT", "PLANNER_RESPONSE", "ERROR_MESSAGE"):
            item: dict[str, Any] = {
                "step_index": s.get("step_index"),
                "type": stype,
                "status": s.get("status"),
                "created_at": s.get("created_at"),
                "content": s.get("content", ""),
            }
            if include_thinking and s.get("thinking"):
                item["thinking"] = s.get("thinking")
            calls = s.get("tool_calls")
            if isinstance(calls, list) and calls:
                item["tool_calls"] = [
                    {"name": c.get("name"), "toolSummary": (c.get("args") or {}).get("toolSummary", "")}
                    for c in calls if isinstance(c, dict)
                ]
            if s.get("error"):
                item["error"] = s.get("error")
            turns.append(item)

    conv_dir = app_data / "brain" / conv_id
    artifacts = []
    if conv_dir.exists():
        for f in conv_dir.glob("*.md"):
            artifacts.append({
                "name": f.name,
                "path": str(f),
                "size_bytes": f.stat().st_size,
            })

    metadata = {}
    try:
        metadata = run_agentapi(["get-conversation-metadata", conv_id], timeout=5)
    except Exception:
        pass

    return {
        "conversation_id": conv_id,
        "title": get_conversation_title(app_data, conv_id),
        "status": "idle" if idle else ("empty" if not steps else "working"),
        "total_steps": len(steps),
        "error": err,
        "artifacts": artifacts,
        "recent_turns": turns[-max_turns:],
        "metadata": metadata,
    }


def tool_agy_app_list_projects(_args: dict[str, Any], projects_dir: Path | None = None) -> dict[str, Any]:
    pdir = projects_dir if projects_dir is not None else (Path(DEFAULT_CONFIG_DIR) / "projects")
    projects = []
    if pdir.exists():
        for p in sorted(pdir.glob("*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                projects.append({
                    "project_id": data.get("id", p.stem),
                    "name": data.get("name", p.stem),
                    "folders": _extract_project_folders(data),
                })
            except Exception:
                pass
    return {"projects": projects}


def tool_agy_cli_ask(args: dict[str, Any]) -> dict[str, Any]:
    prompt = args.get("prompt", "").strip()
    if not prompt:
        raise ValueError("'prompt' is required.")

    b = load_bridge_env()
    agy_exe = b.get("AGY_CLI_EXE", DEFAULT_AGY_CLI_EXE)
    if not os.path.exists(agy_exe) and not shutil.which(agy_exe):
        raise RuntimeError(f"Antigravity CLI executable (agy.exe) not found at: {agy_exe}")

    cmd = [agy_exe, "--print"]
    if args.get("model"):
        cmd.extend(["--model", str(args["model"]).strip()])
    if args.get("conversation_id"):
        cmd.extend(["--conversation", str(args["conversation_id"]).strip()])
    elif args.get("continue_last"):
        cmd.append("--continue")
    if args.get("mode"):
        cmd.extend(["--mode", str(args["mode"]).strip()])
    if args.get("effort"):
        cmd.extend(["--effort", str(args["effort"]).strip()])
    if args.get("dangerously_skip_permissions"):
        cmd.append("--dangerously-skip-permissions")

    cmd.append(prompt)
    cwd = args.get("cwd") or None
    timeout_seconds = int(args.get("timeout_seconds", 180))

    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
    )
    return {
        "exit_code": proc.returncode,
        "response": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "command": cmd,
    }


def tool_agy_cli_list_models(_args: dict[str, Any]) -> dict[str, Any]:
    b = load_bridge_env()
    agy_exe = b.get("AGY_CLI_EXE", DEFAULT_AGY_CLI_EXE)
    if not os.path.exists(agy_exe) and not shutil.which(agy_exe):
        raise RuntimeError(f"Antigravity CLI executable (agy.exe) not found at: {agy_exe}")

    proc = subprocess.run(
        [agy_exe, "models"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    models = []
    for line in (proc.stdout or "").splitlines():
        if "\t" in line:
            mid, display = line.split("\t", 1)
            models.append({"id": mid.strip(), "display_name": display.strip()})
    return {"models": models, "raw_output": (proc.stdout or "").strip()}


# ============================================================================
# MCP Tool Registry
# ============================================================================

TOOLS = [
    {
        "name": "agy_app_status",
        "description": "Check live connection status to the running Antigravity 2.0 Desktop App (via agentapi) and Antigravity CLI (agy.exe).",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "agy_app_new_conversation",
        "description": "Start a new live conversation inside the Antigravity 2.0 Desktop App UI and optionally wait for the agent's full reply.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "The prompt or task to send to the new Antigravity 2.0 conversation.",
                },
                "title": {
                    "type": "string",
                    "description": "Optional conversation title shown in the Antigravity 2.0 sidebar.",
                },
                "model": {
                    "type": "string",
                    "description": "Model tier ('flash_lite', 'flash', 'pro') or specific model ID (e.g. 'gemini-4-argon-high'). Defaults to 'pro'.",
                    "default": "pro",
                },
                "project_id": {
                    "type": "string",
                    "description": "Optional Antigravity 2.0 project ID, project name, or workspace folder path (see agy_app_list_projects). If omitted, automatically inherits the active/source conversation's project.",
                },
                "source_conversation_id": {
                    "type": "string",
                    "description": "Optional calling Antigravity conversation UUID; used to deterministically inherit the same project when project_id is omitted.",
                },
                "profile": {
                    "type": "string",
                    "description": "Optional agent profile name (--profile).",
                },
                "wait_for_response": {
                    "type": "boolean",
                    "description": "Wait for the Antigravity 2.0 agent to complete its turn and return its reply. Defaults to true for Claude Code, false for Antigravity self-calls.",
                    "default": True,
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Maximum seconds to wait when wait_for_response is true. Defaults to 120.",
                    "default": 120,
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "agy_app_send_message",
        "description": "Send a message to an existing conversation inside the Antigravity 2.0 Desktop App and optionally wait for the agent's reply. The target MUST be given explicitly: conversation_id or conversation_title (exact, unique match). The message is recorded in the project's agent_logs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "The message content to send to the Antigravity 2.0 conversation.",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Target conversation UUID in Antigravity 2.0. Give this or conversation_title (one is required).",
                },
                "conversation_title": {
                    "type": "string",
                    "description": "Target conversation title, e.g. 'Amateur_Worker_high_01'. Must match exactly one conversation. Give this or conversation_id.",
                },
                "title": {
                    "type": "string",
                    "description": "Optional title/label for the sent message.",
                },
                "project_id": {
                    "type": "string",
                    "description": "Optional project ID.",
                },
                "source_conversation_id": {
                    "type": "string",
                    "description": "Optional calling Antigravity conversation UUID (used to guard against accidental self-send).",
                },
                "wait_for_response": {
                    "type": "boolean",
                    "description": "Wait for the Antigravity 2.0 agent to complete its reply and return it. Defaults to true for Claude Code, false for Antigravity self-calls.",
                    "default": True,
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Maximum seconds to wait when wait_for_response is true. Defaults to 120.",
                    "default": 120,
                },
            },
            "required": ["message"],
        },
    },
    {
        "name": "agy_app_list_conversations",
        "description": "List recent conversations in the Antigravity 2.0 Desktop App with their conversation_id, title, status (idle/working), step count, and latest message preview.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of recent conversations to return (1-50). Defaults to 10.",
                    "default": 10,
                },
            },
        },
    },
    {
        "name": "agy_app_get_conversation",
        "description": "Read the transcript turns (user inputs and agent responses), artifacts, and metadata of a conversation in the Antigravity 2.0 Desktop App.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Conversation UUID to read. If omitted, reads the most recently active conversation.",
                },
                "max_turns": {
                    "type": "integer",
                    "description": "Maximum number of recent turns to return. Defaults to 15.",
                    "default": 15,
                },
                "include_thinking": {
                    "type": "boolean",
                    "description": "Include the agent's internal thinking/reasoning blocks. Defaults to false.",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "agy_app_list_projects",
        "description": "List all configured projects and workspace paths in the Antigravity 2.0 Desktop App.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "agy_cli_ask",
        "description": "Run a prompt non-interactively through the Antigravity CLI (agy.exe --print) and return the response.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Prompt or question to send to agy.exe.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model ID (e.g. 'gemini-4-argon-high', 'gemini-4-neon-high', 'gemini-3.8-flash-high').",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Optional CLI conversation ID to resume (--conversation).",
                },
                "continue_last": {
                    "type": "boolean",
                    "description": "Continue the most recent CLI conversation (--continue). Defaults to false.",
                    "default": False,
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional working directory path.",
                },
                "mode": {
                    "type": "string",
                    "description": "Optional execution mode: 'plan', 'accept-edits', or 'auto'.",
                },
                "effort": {
                    "type": "string",
                    "description": "Optional reasoning effort: 'low', 'medium', 'high', 'xhigh', or 'max'.",
                },
                "dangerously_skip_permissions": {
                    "type": "boolean",
                    "description": "Auto-approve tool permission requests in CLI mode. Defaults to false.",
                    "default": False,
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Timeout in seconds. Defaults to 180.",
                    "default": 180,
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "agy_cli_list_models",
        "description": "List all AI models available in Antigravity (via agy.exe models).",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]

TOOL_HANDLERS = {
    "agy_app_status": tool_agy_app_status,
    "agy_app_new_conversation": tool_agy_app_new_conversation,
    "agy_app_send_message": tool_agy_app_send_message,
    "agy_app_list_conversations": tool_agy_app_list_conversations,
    "agy_app_get_conversation": tool_agy_app_get_conversation,
    "agy_app_list_projects": tool_agy_app_list_projects,
    "agy_cli_ask": tool_agy_cli_ask,
    "agy_cli_list_models": tool_agy_cli_list_models,
}


def is_tool_allowed(tool_name: str, client_mode: str | None = None) -> bool:
    mode = client_mode if client_mode is not None else get_client_mode()
    if mode == "antigravity":
        return tool_name in ANTIGRAVITY_CLIENT_TOOLS
    return tool_name in TOOL_HANDLERS


def get_tools_for_client(client_mode: str | None = None) -> list[dict[str, Any]]:
    mode = client_mode if client_mode is not None else get_client_mode()
    if mode != "antigravity":
        return TOOLS

    filtered: list[dict[str, Any]] = []
    for t in TOOLS:
        if t["name"] not in ANTIGRAVITY_CLIENT_TOOLS:
            continue
        item = copy.deepcopy(t)
        props = item.get("inputSchema", {}).get("properties", {})
        if item["name"] == "agy_app_new_conversation":
            if "wait_for_response" in props:
                props["wait_for_response"]["default"] = False
                props["wait_for_response"]["description"] = (
                    "Wait for the new Antigravity 2.0 session to complete its first turn and return its reply. "
                    "Defaults to false in Antigravity self-mode so session creation returns immediately."
                )
        elif item["name"] == "agy_app_send_message":
            item["description"] = (
                "Send a message to another existing conversation inside the Antigravity 2.0 Desktop App "
                "(conversation_id or conversation_title is required; self-send to the calling conversation is blocked). "
                "Pass your own conversation id as source_conversation_id so the log records the sender."
            )
            if "conversation_id" in props:
                props["conversation_id"]["description"] = (
                    "Target conversation UUID in Antigravity 2.0 (this or conversation_title is required; "
                    "must not be the calling conversation)."
                )
            if "wait_for_response" in props:
                props["wait_for_response"]["default"] = False
                props["wait_for_response"]["description"] = (
                    "Wait for the target Antigravity 2.0 session to complete its reply and return it. "
                    "Defaults to false in Antigravity self-mode to avoid blocking."
                )
        filtered.append(item)
    return filtered


# ============================================================================
# JSON-RPC 2.0 Stdio MCP Transport
# ============================================================================

_LAST_MTIME = os.path.getmtime(__file__)


def _maybe_hot_reload() -> None:
    """Automatically reload tool handlers in-place if agy_mcp_server.py was updated on disk."""
    global _LAST_MTIME
    try:
        cur_mtime = os.path.getmtime(__file__)
        if cur_mtime > _LAST_MTIME:
            _LAST_MTIME = cur_mtime
            code = Path(__file__).read_text(encoding="utf-8")
            exec(compile(code, __file__, "exec"), globals())
            _LAST_MTIME = cur_mtime
    except Exception:
        pass


def handle_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    _maybe_hot_reload()
    method = msg.get("method", "")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if req_id is None:
        return None

    if method == "initialize":
        client_proto = params.get("protocolVersion", "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": get_tools_for_client()},
        }

    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"resources": []},
        }

    if method == "prompts/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"prompts": []},
        }

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        if not is_tool_allowed(tool_name):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Tool not available in '{get_client_mode()}' mode: {tool_name}"},
            }
        handler = TOOL_HANDLERS.get(tool_name)
        if not handler:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
            }
        try:
            res = handler(tool_args)
            text_out = json.dumps(res, indent=2, ensure_ascii=False)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text_out}],
                    "isError": False,
                },
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error executing {tool_name}: {e}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def selftest() -> int:
    """Offline self-test covering Claude mode, Antigravity self-mode, project resolution, and guardrails."""
    global _CLIENT_MODE_OVERRIDE, run_agentapi, get_app_data_dir, DEFAULT_CONFIG_DIR
    results: list[bool] = []

    def case(name: str, ok: bool, detail: Any = "") -> None:
        results.append(bool(ok))
        print(("[PASS] " if ok else "[FAIL] ") + name + ("" if ok else f" | {str(detail)[:300]}"))

    orig_mode = _CLIENT_MODE_OVERRIDE
    orig_run_agentapi = run_agentapi
    orig_get_app_data = get_app_data_dir
    orig_config_dir = DEFAULT_CONFIG_DIR

    tmp = Path(tempfile.mkdtemp(prefix="agy_mcp_selftest_"))
    try:
        # Prepare fake config/projects and fake app_data/brain
        fake_cfg = tmp / "config"
        fake_projects = fake_cfg / "projects"
        fake_projects.mkdir(parents=True, exist_ok=True)
        proj_git_id = "11111111-1111-4111-8111-111111111111"
        proj_plain_id = "22222222-2222-4222-8222-222222222222"
        (fake_projects / f"{proj_git_id}.json").write_text(json.dumps({
            "id": proj_git_id,
            "name": "DemoGitProject",
            "projectResources": {
                "resources": [{"gitFolder": {"folderUri": "file:///c%3A/workspace/DemoGitProject", "defaultBranch": "main"}}]
            },
        }), encoding="utf-8")
        (fake_projects / f"{proj_plain_id}.json").write_text(json.dumps({
            "id": proj_plain_id,
            "name": "DemoFolderProject",
            "projectResources": {
                "resources": [{"folderUri": "file:///c:/workspace/DemoFolderProject"}]
            },
        }), encoding="utf-8")

        fake_app_data = tmp / "antigravity"
        active_conv_id = "33333333-3333-4333-8333-333333333333"
        other_conv_id = "44444444-4444-4444-8444-444444444444"
        new_conv_id = "55555555-5555-4555-8555-555555555555"

        for cid, steps in [
            (active_conv_id, [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "create session"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "RUNNING",
                    "tool_calls": [{"name": "call_mcp_tool", "args": {"ServerName": "antigravity", "ToolName": "agy_app_send_message"}}],
                },
            ]),
            (other_conv_id, [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "hello"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "world", "tool_calls": []},
            ]),
        ]:
            log_dir = fake_app_data / "brain" / cid / ".system_generated" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            tr = log_dir / "transcript.jsonl"
            tr.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
        # Ensure active_conv_id has newer mtime than other_conv_id
        other_tr = fake_app_data / "brain" / other_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        os.utime(other_tr, (time.time() - 60, time.time() - 60))

        DEFAULT_CONFIG_DIR = str(fake_cfg)
        get_app_data_dir = lambda: fake_app_data  # noqa: E731

        # 專案資料夾（紀錄寫在這裡的 agent_logs/）與對話名稱
        fake_ws = tmp / "workspace" / "DemoProject"
        fake_ws.mkdir(parents=True, exist_ok=True)
        orig_unassigned = agent_log.UNASSIGNED_DIR
        agent_log.UNASSIGNED_DIR = tmp / "agent_logs_unassigned"
        ann_dir = fake_app_data / "annotations"
        ann_dir.mkdir(parents=True, exist_ok=True)
        (ann_dir / f"{other_conv_id}.pbtxt").write_text('title: "Demo_Worker_high_01"\n', encoding="utf-8")
        (ann_dir / f"{active_conv_id}.pbtxt").write_text('title: "Demo_Consultant_high_01"\n', encoding="utf-8")

        recorded_calls: list[dict[str, Any]] = []

        def fake_run_agentapi(args: list[str], project_id: str | None = None, timeout: int = 30) -> dict[str, Any]:
            recorded_calls.append({"args": list(args), "project_id": project_id, "timeout": timeout})
            if args and args[0] == "get-conversation-metadata":
                cid = args[1] if len(args) > 1 else ""
                pid = proj_git_id if cid == active_conv_id else proj_plain_id
                return {"response": {"conversationMetadata": {"metadata": {
                    "projectId": pid,
                    "workspaces": [{"workspaceFolderAbsoluteUri": fake_ws.as_uri()}],
                }}}}
            if args and args[0] == "new-conversation":
                return {"conversationId": new_conv_id}
            if args and args[0] == "send-message":
                return {"ok": True}
            return {}

        run_agentapi = fake_run_agentapi

        # 1. Tool list in Claude mode vs Antigravity mode
        _CLIENT_MODE_OVERRIDE = "claude"
        claude_tools = [t["name"] for t in handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]]
        case("claude mode exposes all 8 tools including agy_cli_ask", len(claude_tools) == 8 and "agy_cli_ask" in claude_tools, claude_tools)

        _CLIENT_MODE_OVERRIDE = "antigravity"
        agy_tools_list = handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        agy_tool_names = [t["name"] for t in agy_tools_list]
        case("antigravity mode exposes 7 safe tools and hides agy_cli_ask",
             len(agy_tool_names) == 7 and "agy_cli_ask" not in agy_tool_names and "agy_app_new_conversation" in agy_tool_names,
             agy_tool_names)

        send_schema = next(t for t in agy_tools_list if t["name"] == "agy_app_send_message")["inputSchema"]
        new_schema = next(t for t in agy_tools_list if t["name"] == "agy_app_new_conversation")["inputSchema"]
        case("antigravity mode send_message schema offers conversation_id and conversation_title",
             "conversation_id" in send_schema["properties"] and "conversation_title" in send_schema["properties"],
             send_schema)
        case("antigravity mode defaults wait_for_response=False on new_conversation",
             new_schema["properties"]["wait_for_response"]["default"] is False, new_schema)

        # 2. Reject agy_cli_ask call in Antigravity mode
        ask_resp = handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                   "params": {"name": "agy_cli_ask", "arguments": {"prompt": "hi"}}})
        case("antigravity mode rejects tools/call for agy_cli_ask", "error" in ask_resp, ask_resp)

        # 3. Project extraction & resolution for gitFolder + plain folderUri
        listed = tool_agy_app_list_projects({})["projects"]
        git_proj = next(p for p in listed if p["project_id"] == proj_git_id)
        case("list_projects extracts gitFolder.folderUri",
             git_proj["folders"] == ["c:/workspace/DemoGitProject"], git_proj)
        case("resolve_project_id matches gitFolder full Windows path",
             resolve_project_id(r"C:\workspace\DemoGitProject") == proj_git_id, resolve_project_id(r"C:\workspace\DemoGitProject"))
        case("resolve_project_id matches project name",
             resolve_project_id("DemoGitProject") == proj_git_id, resolve_project_id("DemoGitProject"))

        # 4. new_conversation inherits current project automatically when project_id is omitted
        recorded_calls.clear()
        new_resp = handle_request({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "agy_app_new_conversation",
                "arguments": {"title": "Test_session_A", "prompt": "Session ready"},
            },
        })
        new_data = json.loads(new_resp["result"]["content"][0]["text"])
        new_call = next(c for c in recorded_calls if c["args"][0] == "new-conversation")
        case("new_conversation succeeds in antigravity mode without waiting",
             not new_resp["result"]["isError"] and new_data["conversation_id"] == new_conv_id and "completed" not in new_data,
             new_data)
        case("new_conversation inherits active conversation project_id automatically",
             new_data["project_id"] == proj_git_id and new_call["project_id"] == proj_git_id,
             {"new_data": new_data, "new_call": new_call})
        case("new_conversation passes --title and clean prompt (no Claude footer)",
             "--title=Test_session_A" in new_call["args"] and new_call["args"][-1] == "Session ready",
             new_call["args"])

        # 5. new_conversation respects explicit source_conversation_id project
        recorded_calls.clear()
        src_resp = tool_agy_app_new_conversation({
            "title": "Test_session_B",
            "prompt": "Hello",
            "source_conversation_id": other_conv_id,
        })
        case("new_conversation inherits project from explicit source_conversation_id",
             src_resp["project_id"] == proj_plain_id, src_resp)

        # 6. send_message guardrails in antigravity mode
        missing_cid = handle_request({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "agy_app_send_message", "arguments": {"message": "ping"}},
        })
        case("send_message rejects missing conversation_id in antigravity mode",
             missing_cid["result"]["isError"] and "conversation_id" in missing_cid["result"]["content"][0]["text"],
             missing_cid)

        self_send_by_src = handle_request({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "agy_app_send_message",
                       "arguments": {"conversation_id": other_conv_id, "source_conversation_id": other_conv_id, "message": "ping"}},
        })
        case("send_message rejects self-send matching source_conversation_id",
             self_send_by_src["result"]["isError"] and "calling conversation" in self_send_by_src["result"]["content"][0]["text"],
             self_send_by_src)

        self_send_active = handle_request({
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "agy_app_send_message",
                       "arguments": {"conversation_id": active_conv_id, "message": "ping"}},
        })
        case("send_message rejects self-send to conversation executing agy_app_send_message",
             self_send_active["result"]["isError"] and "Refused self-send" in self_send_active["result"]["content"][0]["text"],
             self_send_active)

        ok_send = handle_request({
            "jsonrpc": "2.0", "id": 8, "method": "tools/call",
            "params": {"name": "agy_app_send_message",
                       "arguments": {"conversation_id": other_conv_id, "message": "hello peer"}},
        })
        case("send_message succeeds to another idle conversation",
             not ok_send["result"]["isError"] and json.loads(ok_send["result"]["content"][0]["text"])["status"] == "sent",
             ok_send)

        # 6b. 傳送對象必須明確指定；可用對話名稱；訊息寫入全專案紀錄
        _CLIENT_MODE_OVERRIDE = "claude"
        no_target = handle_request({
            "jsonrpc": "2.0", "id": 20, "method": "tools/call",
            "params": {"name": "agy_app_send_message", "arguments": {"message": "ping", "wait_for_response": False}},
        })
        case("claude mode send_message rejects missing target (no most-recent fallback)",
             no_target["result"]["isError"] and "conversation_title" in no_target["result"]["content"][0]["text"],
             no_target)

        bad_title = handle_request({
            "jsonrpc": "2.0", "id": 21, "method": "tools/call",
            "params": {"name": "agy_app_send_message",
                       "arguments": {"conversation_title": "No_Such_x_99", "message": "ping", "wait_for_response": False}},
        })
        case("send_message rejects unknown conversation_title",
             bad_title["result"]["isError"] and "No_Such_x_99" in bad_title["result"]["content"][0]["text"], bad_title)

        header_msg = "訊息類型：退件\n問題編號：P003\n第幾次退回：2\n退件者：Consultant\n此問題上次由誰放行：無\n退件原因：測試"
        by_title = handle_request({
            "jsonrpc": "2.0", "id": 22, "method": "tools/call",
            "params": {"name": "agy_app_send_message",
                       "arguments": {"conversation_title": "Demo_Worker_high_01", "message": header_msg,
                                     "wait_for_response": False}},
        })
        by_title_data = json.loads(by_title["result"]["content"][0]["text"]) if not by_title["result"]["isError"] else {}
        case("send_message resolves conversation_title to the unique conversation",
             by_title_data.get("conversation_id") == other_conv_id, by_title)

        log_files = sorted((fake_ws / agent_log.LOG_SUBDIR).glob("*.jsonl"))
        last_rec = json.loads(log_files[-1].read_text(encoding="utf-8").splitlines()[-1]) if log_files else {}
        case("send_message appends a record to <project>/agent_logs/<YYYY-MM>.jsonl",
             bool(log_files) and last_rec.get("event") == "傳送" and last_rec.get("content") == header_msg,
             {"files": [str(f) for f in log_files], "last": last_rec})
        case("log record parses header fields and receiver role",
             last_rec.get("message_type") == "退件" and last_rec.get("issue_id") == "P003"
             and last_rec.get("reject_count") == "2" and last_rec.get("last_passed_by") == "無"
             and last_rec.get("to", {}).get("role") == "Worker",
             last_rec)

        (ann_dir / f"{new_conv_id}.pbtxt").write_text('title: "Demo_Worker_high_01"\n', encoding="utf-8")
        (fake_app_data / "brain" / new_conv_id).mkdir(parents=True, exist_ok=True)
        dup = handle_request({
            "jsonrpc": "2.0", "id": 23, "method": "tools/call",
            "params": {"name": "agy_app_send_message",
                       "arguments": {"conversation_title": "Demo_Worker_high_01", "message": "ping", "wait_for_response": False}},
        })
        case("send_message rejects ambiguous conversation_title",
             dup["result"]["isError"] and "2 個對話" in dup["result"]["content"][0]["text"], dup)
        (ann_dir / f"{new_conv_id}.pbtxt").unlink()

        case("parse_role reads role from naming rule",
             agent_log.parse_role("Amateur_Worker_xhigh_02") == "Worker" and agent_log.parse_role("random title") == "",
             agent_log.parse_role("Amateur_Worker_xhigh_02"))

        import sqlite3  # noqa: WPS433
        conv_dir = fake_app_data / "conversations"
        conv_dir.mkdir(parents=True, exist_ok=True)
        dbc = sqlite3.connect(str(conv_dir / f"{other_conv_id}.db"))
        dbc.execute("create table executor_metadata (idx integer, data blob)")
        dbc.execute("insert into executor_metadata values (0, ?)",
                    (b"bash_command_reminder:\x01running_tasks_reminder@\x00\x12gemini-4-neon-high\x12\x23",))
        dbc.commit()
        dbc.close()
        case("detect_actual_model reads main model from executor_metadata",
             agent_log.detect_actual_model(fake_app_data, other_conv_id) == "gemini-4-neon-high",
             agent_log.detect_actual_model(fake_app_data, other_conv_id))
        case("is_specific_model distinguishes tiers from model ids",
             agent_log.is_specific_model("gemini-4-neon-high") and not agent_log.is_specific_model("pro"), "")
        _CLIENT_MODE_OVERRIDE = "antigravity"

        # 7. sync_env preserve_session_keys behavior
        sys.path.insert(0, str(BRIDGE_DIR))
        import sync_env as se  # noqa: WPS433

        orig_se_file = se.BRIDGE_ENV_FILE
        orig_env_pid = os.environ.get("ANTIGRAVITY_PROJECT_ID")
        orig_env_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        try:
            se.BRIDGE_ENV_FILE = tmp / "bridge_env.json"
            se.BRIDGE_ENV_FILE.write_text(json.dumps({
                "ANTIGRAVITY_PROJECT_ID": proj_git_id,
                "ANTIGRAVITY_CONVERSATION_ID": active_conv_id,
            }), encoding="utf-8")
            os.environ["ANTIGRAVITY_PROJECT_ID"] = "stale-sidecar-proj"
            os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "stale-sidecar-conv"
            saved_sidecar = se.save_bridge_env({"SIDECAR_ACTIVE": True}, preserve_session_keys=True)
            case("sync_env sidecar preserves existing project/conversation IDs",
                 saved_sidecar["ANTIGRAVITY_PROJECT_ID"] == proj_git_id
                 and saved_sidecar["ANTIGRAVITY_CONVERSATION_ID"] == active_conv_id,
                 saved_sidecar)
            saved_hook = se.save_bridge_env({"ANTIGRAVITY_PROJECT_ID": proj_plain_id}, preserve_session_keys=False)
            case("sync_env hook updates project/conversation IDs",
                 saved_hook["ANTIGRAVITY_PROJECT_ID"] == proj_plain_id,
                 saved_hook)
        finally:
            se.BRIDGE_ENV_FILE = orig_se_file
            if orig_env_pid is None:
                os.environ.pop("ANTIGRAVITY_PROJECT_ID", None)
            else:
                os.environ["ANTIGRAVITY_PROJECT_ID"] = orig_env_pid
            if orig_env_cid is None:
                os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
            else:
                os.environ["ANTIGRAVITY_CONVERSATION_ID"] = orig_env_cid
    finally:
        _CLIENT_MODE_OVERRIDE = orig_mode
        try:
            agent_log.UNASSIGNED_DIR = orig_unassigned
        except NameError:
            pass
        run_agentapi = orig_run_agentapi
        get_app_data_dir = orig_get_app_data
        DEFAULT_CONFIG_DIR = orig_config_dir
        shutil.rmtree(tmp, ignore_errors=True)

    passed = results.count(True)
    total = len(results)
    print(f"Summary: {passed}/{total} passed")
    return 0 if passed == total else 1


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv[1:]:
        sys.exit(selftest())
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")

    while True:
        line = sys.stdin.readline()
        if not line:
            break
        stripped = line.strip()
        if not stripped:
            continue

        if stripped.lower().startswith("content-length:"):
            length = int(stripped.split(":", 1)[1].strip())
            while True:
                hline = sys.stdin.readline()
                if not hline or not hline.strip():
                    break
            body = sys.stdin.read(length)
            try:
                msg = json.loads(body)
            except Exception:
                continue
            resp = handle_request(msg)
            if resp is not None:
                out_bytes = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                sys.stdout.write(f"Content-Length: {len(out_bytes)}\r\n\r\n")
                sys.stdout.write(out_bytes.decode("utf-8"))
                sys.stdout.flush()
            continue

        try:
            msg = json.loads(stripped)
        except Exception:
            continue

        if isinstance(msg, dict):
            resp = handle_request(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    main()
