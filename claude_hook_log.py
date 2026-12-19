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
    ],
    "SubagentStop": [
      {"hooks": [{"type": "command", "command": "python \"D:\\\\5791\\\\agyappmcp\\\\claude_hook_log.py\""}]}
    ]
  }
}

規則：
  - 只記錄「角色」子代理：description 符合命名規則（例如 Amateur_Worker_sonnet-max_03），或子代理類型在 AGENT_ROLE 裡。
    Manager 自己用來查資料的輔助子代理（例如 Explore）不是角色之間的訊息，不記錄。
  - Agent 工具（開子代理）：記一筆「開新對話」（Manager → 子代理，內容＝prompt）。
  - 子代理的回覆：子代理在背景執行時，回覆不會出現在 Agent 工具的結果裡，所以由 SubagentStop（子代理結束時觸發）
    記一筆「回覆」。前景執行時兩邊都可能拿到回覆，以內容比對避免重複記錄。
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


def _norm_agent_id(agent_id: str) -> str:
    a = (agent_id or "").strip()
    return a[len("agent-"):] if a.startswith("agent-") else a


def _is_role_agent(name: str, sub_type: str) -> bool:
    return bool(agent_log.parse_role(name)) or sub_type in AGENT_ROLE


def _already_logged_reply(project_dir: str, conv_id: str, content: str, tail: int = 80) -> bool:
    head = " ".join((content or "").split())[:200]
    d = agent_log.log_dir_for(project_dir)
    files = sorted(d.glob("*.jsonl"), reverse=True)[:1]
    for f in files:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines()[-tail:]:
            try:
                r = json.loads(line)
            except Exception:
                continue
            if (r.get("event") == "回覆（同步等待）" and (r.get("from") or {}).get("conversation_id") == conv_id
                    and " ".join(str(r.get("content") or "").split())[:200] == head):
                return True
    return False


def _log_reply(project_dir: str, frm: dict, to: dict, content: str) -> dict | None:
    if not content or _already_logged_reply(project_dir, frm.get("conversation_id", ""), content):
        return None
    return _record(project_dir, "回覆（同步等待）", frm, to, content)


def _record(project_dir: str, event: str, frm: dict, to: dict, content: str, extra: dict | None = None) -> dict:
    rec: dict[str, Any] = {"event": event, "project_dir": project_dir, "from": frm, "to": to, "source": "claude_hook"}
    rec.update(agent_log.parse_header(content))
    if extra:
        rec.update(extra)
    if content:
        rec["content"] = content
    return agent_log.append_record(project_dir, rec)


def handle(p: dict[str, Any]) -> list[dict]:
    event = p.get("hook_event_name")
    if event == "SubagentStop":
        return _handle_subagent_stop(p)
    if event != "PostToolUse":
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
        if not _is_role_agent(name, sub_type):
            return []
        agent_id = _norm_agent_id(str(tr.get("agentId") or ""))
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
        reply = _log_reply(project_dir, to, caller, _text(tr.get("content")))
        if reply:
            out.append(reply)
    elif tool == "SendMessage":
        target = str(ti.get("to") or "")
        to_name = _lookup_name(project_dir, _norm_agent_id(target)) or _lookup_name(project_dir, target)
        if not agent_log.parse_role(to_name):
            return []  # 不是傳給角色子代理的訊息
        to = {"app": "claude", "conversation_id": _norm_agent_id(target), "name": to_name,
              "role": agent_log.parse_role(to_name)}
        out.append(_record(project_dir, "傳送", caller, to, _text(ti.get("message"))))
        reply = _log_reply(project_dir, to, caller, _text(tr.get("content")))
        if reply:
            out.append(reply)
    return out


def _final_from_transcript(path: str) -> str:
    """從子代理自己的紀錄檔取出最後交回的內容。子代理可能用 SubagentHandback 工具交回結果，
    這時 last_assistant_message 可能是空的。依序找：最後一次 SubagentHandback 的 message、最後一段文字。"""
    try:
        lines = Path(path).expanduser().read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    handback, text = "", ""
    for line in lines:
        try:
            m = (json.loads(line).get("message") or {})
        except Exception:
            continue
        if m.get("role") != "assistant":
            continue
        content = m.get("content")
        if isinstance(content, str) and content.strip():
            text = content
            continue
        for c in content or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use" and c.get("name") == "SubagentHandback":
                handback = _text((c.get("input") or {}).get("message"))
            elif c.get("type") == "text" and str(c.get("text") or "").strip():
                text = c["text"]
    return handback or text


def _handle_subagent_stop(p: dict[str, Any]) -> list[dict]:
    """子代理結束時記錄它的最後回覆。背景執行的子代理只能從這裡拿到回覆。"""
    project_dir = str(p.get("cwd") or "")
    agent_id = _norm_agent_id(str(p.get("agent_id") or ""))
    sub_type = str(p.get("agent_type") or "")
    if not sub_type:
        return []  # 內部代理（例如提示建議）
    name = _lookup_name(project_dir, agent_id)
    if not _is_role_agent(name, sub_type):
        return []
    frm = {"app": "claude", "conversation_id": agent_id, "name": name,
           "role": agent_log.parse_role(name) or AGENT_ROLE.get(sub_type, "")}
    to = {"app": "claude", "conversation_id": str(p.get("session_id") or ""),
          "name": _session_name(str(p.get("session_id") or "")), "role": "Manager"}
    to["role"] = agent_log.parse_role(to["name"]) or "Manager"
    content = str(p.get("last_assistant_message") or "").strip() or _final_from_transcript(str(p.get("agent_transcript_path") or ""))
    r = _log_reply(project_dir, frm, to, content)
    return [r] if r else []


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
        # 背景執行：Agent 結果沒有回覆，回覆由 SubagentStop 補上；同一則回覆不重複記錄
        handle({**base, "tool_name": "Agent",
                "tool_input": {"prompt": "y", "description": "Demo_Worker_sonnet-max_05", "subagent_type": "worker-sonnet"},
                "tool_response": {"agentId": "a-79", "status": "async_launched", "isAsync": True,
                                  "resolvedModel": "claude-sonnet-5-5"}})
        stop = {**base, "hook_event_name": "SubagentStop", "agent_id": "agent-a-79", "agent_type": "worker-sonnet",
                "last_assistant_message": "訊息類型：回報\n背景完成"}
        handle(stop)
        handle(stop)
        # last_assistant_message 是空的（子代理用 SubagentHandback 交回）時，從子代理紀錄檔取出
        sub_tr = tmp / "agent-a-80.jsonl"
        sub_tr.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in [
            {"message": {"role": "assistant", "content": [{"type": "thinking", "thinking": ""}]}},
            {"message": {"role": "assistant", "content": [{"type": "tool_use", "name": "SubagentHandback",
                                                           "input": {"message": "訊息類型：回報\n交回的內容"}}]}}]), encoding="utf-8")
        handle({**base, "tool_name": "Agent",
                "tool_input": {"prompt": "z", "description": "Demo_Worker_sonnet-max_06", "subagent_type": "worker-sonnet"},
                "tool_response": {"agentId": "a-80", "status": "async_launched", "resolvedModel": "claude-sonnet-5-5"}})
        handle({**base, "hook_event_name": "SubagentStop", "agent_id": "a-80", "agent_type": "worker-sonnet",
                "last_assistant_message": "", "agent_transcript_path": str(sub_tr)})
        # 前景：Agent 結果已記過回覆，SubagentStop 不重複記
        handle({**base, "hook_event_name": "SubagentStop", "agent_id": "a-77", "agent_type": "worker-sonnet",
                "last_assistant_message": "訊息類型：回報\n已修正，報告在 report.md"})
        # Manager 自己的輔助子代理、內部代理：不記錄
        handle({**base, "tool_name": "Agent", "tool_input": {"prompt": "find files", "description": "Find config files",
                "subagent_type": "Explore"}, "tool_response": {"agentId": "e-1", "content": "found"}})
        handle({**base, "hook_event_name": "SubagentStop", "agent_id": "e-1", "agent_type": "Explore",
                "last_assistant_message": "found"})
        handle({**base, "hook_event_name": "SubagentStop", "agent_id": "x-1", "agent_type": "",
                "last_assistant_message": "suggestion"})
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
        bg = [r for r in recs if (r.get("from") or {}).get("conversation_id") == "a-79"]
        case("背景子代理：回覆由 SubagentStop 記錄，且只記一次",
             len(bg) == 1 and bg[0]["event"] == "回覆（同步等待）" and bg[0]["from"]["name"] == "Demo_Worker_sonnet-max_05", bg)
        fg = [r for r in recs if (r.get("from") or {}).get("conversation_id") == "a-77"]
        case("前景子代理：工具結果已記過的回覆，SubagentStop 不重複記", len(fg) == 1, fg)
        case("Manager 的輔助子代理（Explore）與內部代理不記錄",
             not any("e-1" in json.dumps(r) or "x-1" in json.dumps(r) for r in recs), [r["event"] for r in recs])
        hb = [r for r in recs if (r.get("from") or {}).get("conversation_id") == "a-80"]
        case("SubagentStop 沒有附回覆內容時，從子代理紀錄檔取出 SubagentHandback 交回的內容",
             len(hb) == 1 and "交回的內容" in hb[0].get("content", ""), hb)
        case("其他工具不記錄（共 9 筆）", len(recs) == 9, [r["event"] for r in recs])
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
