#!/usr/bin/env python3
"""
Claude Code Hook：把 Manager 與 Claude Code 子代理之間的訊息寫進全專案紀錄（agent_logs）。

Claude ↔ Antigravity、Antigravity ↔ Antigravity 的訊息由 agyappmcp 的 MCP 工具記錄；
Claude Code 內部（Manager 開子代理、傳訊給子代理）不經過 MCP，所以用 Hook 補上，
寫入同一個 agent_log.py、同一份 agent_logs，格式一致（Agent principles.md 第五條）。

設定方式（放在專案資料夾的 .claude/settings.json）：
{
  "hooks": {
    "PostToolUse": [
      {"matcher": "Agent|SendMessage",
       "hooks": [{"type": "command", "command": "python \"D:\\\\5791\\\\agyappmcp\\\\claude_hook_log.py\""}]}
    ]
  }
}

規則：
  - Agent 工具（開子代理）：記一筆「開新對話」（Manager → 子代理，內容＝prompt），子代理完成後的回覆記一筆
    「回覆（同步等待）」。description 請照命名規則填對話名稱（例如 Amateur_Worker_sonnet-max_03），角色由此辨識。
  - 實際模型：比對 tool_response.resolvedModel 與名稱中的模型（例如 sonnet），不符時另記「實際模型與要求不符」。
  - SendMessage 工具（傳訊給子代理，例如轉交退件）：記一筆「傳送」，對象名稱從先前的紀錄查回。
  - 不論發生什麼錯誤都不會擋下 Claude Code 的動作（一律以結束碼 0 結束）。

自我測試：python claude_hook_log.py --selftest
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import agent_log  # noqa: E402

# 子代理定義名稱 → 角色（description 不符合命名規則時的備用辨識）
AGENT_ROLE = {"worker-sonnet": "Worker"}


def _text(v: Any) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "\n".join(_text(x) for x in v)
    if isinstance(v, dict):
        return str(v.get("text") or v.get("content") or "")
    return ""


def _session_name(session_id: str) -> str:
    sdir = Path.home() / ".claude" / "sessions"
    if not session_id or not sdir.exists():
        return ""
    for f in sdir.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if d.get("sessionId") == session_id:
            return str(d.get("name") or "")
    return ""


def _caller(p: dict[str, Any]) -> dict[str, Any]:
    if p.get("agent_id"):  # Hook 在子代理裡觸發
        at = str(p.get("agent_type") or "")
        return {"app": "claude", "conversation_id": str(p["agent_id"]), "name": "", "role": AGENT_ROLE.get(at, "")}
    name = _session_name(str(p.get("session_id") or ""))
    return {"app": "claude", "conversation_id": str(p.get("session_id") or ""), "name": name,
            "role": agent_log.parse_role(name) or "Manager"}


def _lookup_name(project_dir: str, conv_id: str) -> str:
    d = agent_log.log_dir_for(project_dir)
    for f in sorted(d.glob("*.jsonl"), reverse=True):
        for line in reversed(f.read_text(encoding="utf-8", errors="replace").splitlines()):
            try:
                r = json.loads(line)
            except Exception:
                continue
            for side in ("to", "from"):
                ent = r.get(side) or {}
                if ent.get("conversation_id") == conv_id and ent.get("name"):
                    return ent["name"]
    return ""


def _model_from_name(name: str) -> tuple[str, str]:
    parts = (name or "").split("_")
    if len(parts) >= 4 and parts[-1].isdigit() and "-" in parts[-2]:
        short, level = parts[-2].rsplit("-", 1)
        return short, level
    return "", ""


def _record(project_dir: str, event: str, frm: dict, to: dict, content: str, extra: dict | None = None) -> dict:
    rec: dict[str, Any] = {"event": event, "project_dir": project_dir, "from": frm, "to": to, "source": "claude_hook"}
    rec.update(agent_log.parse_header(content))
    if extra:
        rec.update(extra)
    if content:
        rec["content"] = content
    return agent_log.append_record(project_dir, rec)


def handle(p: dict[str, Any]) -> list[dict]:
    if p.get("hook_event_name") != "PostToolUse":
        return []
    tool = p.get("tool_name")
    project_dir = str(p.get("cwd") or "")
    ti = p.get("tool_input") or {}
    tr = p.get("tool_response") or {}
    if isinstance(tr, str):
        tr = {"content": tr}
    caller = _caller(p)
    out: list[dict] = []
    if tool == "Agent":
        name = str(ti.get("description") or "")
        sub_type = str(ti.get("subagent_type") or "")
        agent_id = str(tr.get("agentId") or "")
        to = {"app": "claude", "conversation_id": agent_id, "name": name,
              "role": agent_log.parse_role(name) or AGENT_ROLE.get(sub_type, "")}
        short, level = _model_from_name(name)
        requested = f"claude-{short}-{level}" if short else ""
        resolved = str(tr.get("resolvedModel") or "")
        matched = bool(short) and short.lower() in resolved.lower()
        extra = {"subagent_type": sub_type, "requested_model": requested,
                 "actual_model": requested if matched else resolved}
        out.append(_record(project_dir, "開新對話", caller, to, _text(ti.get("prompt")), extra))
        if short and resolved and not matched:
            out.append(agent_log.append_record(project_dir, {
                "event": "實際模型與要求不符", "project_dir": project_dir, "to": to, "source": "claude_hook",
                "requested_model": requested, "actual_model": resolved}))
        reply = _text(tr.get("content"))
        if reply:
            out.append(_record(project_dir, "回覆（同步等待）", to, caller, reply))
    elif tool == "SendMessage":
        target = str(ti.get("to") or "")
        to_name = _lookup_name(project_dir, target) or target
        to = {"app": "claude", "conversation_id": target, "name": to_name, "role": agent_log.parse_role(to_name)}
        out.append(_record(project_dir, "傳送", caller, to, _text(ti.get("message"))))
        reply = _text(tr.get("content"))
        if reply:
            out.append(_record(project_dir, "回覆（同步等待）", to, caller, reply))
    return out


def selftest() -> int:
    ok_all = True

    def case(name: str, ok: bool, detail: Any = "") -> None:
        nonlocal ok_all
        ok_all &= bool(ok)
        print(("[PASS] " if ok else "[FAIL] ") + name + ("" if ok else f" | {str(detail)[:300]}"))

    tmp = Path(tempfile.mkdtemp(prefix="claude_hook_selftest_"))
    try:
        proj = tmp / "Demo"
        proj.mkdir()
        base = {"hook_event_name": "PostToolUse", "session_id": "s-1", "cwd": str(proj)}
        handle({**base, "tool_name": "Agent",
                "tool_input": {"prompt": "訊息類型：交接\n請修正 P001", "description": "Demo_Worker_sonnet-max_03",
                               "subagent_type": "worker-sonnet"},
                "tool_response": {"status": "completed", "agentId": "a-77", "resolvedModel": "claude-sonnet-5-5",
                                  "content": [{"type": "text", "text": "訊息類型：回報\n已修正，報告在 report.md"}]}})
        handle({**base, "tool_name": "SendMessage",
                "tool_input": {"to": "a-77", "message": "訊息類型：退件\n問題編號：P001\n第幾次退回：4\n退件者：Consultant"}})
        handle({**base, "tool_name": "Agent",
                "tool_input": {"prompt": "x", "description": "Demo_Worker_sonnet-max_04", "subagent_type": "worker-sonnet"},
                "tool_response": {"agentId": "a-78", "resolvedModel": "claude-opus-5-5", "content": ""}})
        handle({**base, "tool_name": "Write", "tool_input": {}})
        recs = [json.loads(x) for f in sorted((proj / "agent_logs").glob("*.jsonl"))
                for x in f.read_text(encoding="utf-8").splitlines()]
        ev = [r["event"] for r in recs]
        case("Agent 工具：記錄開新對話與子代理的回覆", ev[:2] == ["開新對話", "回覆（同步等待）"], ev)
        case("子代理角色由 description 的命名規則辨識，模型相符時記為要求的模型",
             recs[0]["to"]["role"] == "Worker" and recs[0]["actual_model"] == "claude-sonnet-max", recs[0])
        case("SendMessage：記錄傳送，對象名稱從先前紀錄查回，並解析退件欄位",
             recs[2]["event"] == "傳送" and recs[2]["to"]["name"] == "Demo_Worker_sonnet-max_03"
             and recs[2].get("message_type") == "退件" and recs[2].get("rejected_by") == "Consultant", recs[2])
        case("實際模型不符（例如被 fork 模式蓋成 Opus）時另記一筆",
             any(r["event"] == "實際模型與要求不符" and r["actual_model"] == "claude-opus-5-5" for r in recs), ev)
        case("其他工具不記錄（共 5 筆：開新對話＋回覆、傳送、開新對話＋模型不符）", len(recs) == 5, len(recs))
        case("格式錯誤的輸入不會丟出例外", main_safe("not json") == 0, "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("Summary: " + ("all passed" if ok_all else "FAILED"))
    return 0 if ok_all else 1


def main_safe(raw: str) -> int:
    try:
        handle(json.loads(raw))
    except Exception:  # noqa: BLE001 - Hook 絕不能擋下 Claude Code 的動作
        pass
    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv[1:]:
        return selftest()
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace") if hasattr(sys.stdin, "buffer") else sys.stdin.read()
    return main_safe(raw)


if __name__ == "__main__":
    sys.exit(main())
