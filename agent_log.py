#!/usr/bin/env python3
"""
全專案紀錄（agent_log.py）

agy_mcp_server.py 與 claude_mcp_server.py 共用的紀錄模組，依 Agent principles.md 第五條：
  - 位置：<專案資料夾>/agent_logs/<年-月>.jsonl，每行一筆，只往後加、不修改舊內容。
  - 找不到專案資料夾時，寫到本 repo 的 agent_logs_unassigned/，不會遺失（已列入 .gitignore）。
  - 紀錄失敗不會阻擋訊息傳送，但會在工具回傳結果中附上 log_error，讓呼叫者知道這筆沒記到。

也提供：
  - parse_header()：從訊息開頭解析固定欄位（訊息類型、問題編號、第幾次退回、退件者、此問題上次由誰放行）。
  - parse_role()：從對話名稱「專案名稱_角色_模型等級_序號」取出角色。
  - detect_actual_model()：讀出 Antigravity 對話實際使用的主模型（先讀對話紀錄的 model 欄位，再讀對話資料庫），
    用來發現被自動退回 flash 的情況。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

BRIDGE_DIR = Path(__file__).resolve().parent
UNASSIGNED_DIR = BRIDGE_DIR / "agent_logs_unassigned"
LOG_SUBDIR = "agent_logs"

# 訊息開頭的固定欄位 → 紀錄欄位名稱
HEADER_FIELDS = {
    "訊息類型": "message_type",
    "問題編號": "issue_id",
    "第幾次退回": "reject_count",
    "退件者": "rejected_by",
    "此問題上次由誰放行": "last_passed_by",
}
_HEADER_RE = re.compile(
    r"^\s*(" + "|".join(re.escape(k) for k in HEADER_FIELDS) + r")\s*[：:]\s*(.*?)\s*$"
)
HEADER_SCAN_LINES = 20

# Antigravity 層級別名，不是具體模型代號，無法比對實際模型
MODEL_TIER_ALIASES = {"flash_lite", "flash", "pro", ""}

_MAIN_MODEL_RE = re.compile(rb"running_tasks_reminder.{0,8}?([a-z0-9][\w.\-]{2,80})", re.S)


def parse_header(message: str) -> dict[str, str]:
    """解析訊息開頭的固定欄位；只看前 HEADER_SCAN_LINES 行，避免誤抓內文。"""
    out: dict[str, str] = {}
    for line in (message or "").splitlines()[:HEADER_SCAN_LINES]:
        m = _HEADER_RE.match(line)
        if m and m.group(2):
            key = HEADER_FIELDS[m.group(1)]
            out.setdefault(key, m.group(2))
    return out


def parse_role(name: str) -> str:
    """對話名稱「專案名稱_角色_模型等級_序號」→ 角色；不符合命名規則時回傳空字串。"""
    parts = (name or "").strip().split("_")
    if len(parts) >= 4 and parts[-1].isdigit():
        return parts[-3]
    return ""


def is_specific_model(model: str) -> bool:
    return (model or "").strip().lower() not in MODEL_TIER_ALIASES


def _read_executor_metadata(db_path: Path) -> list[bytes]:
    def _query(path: str, uri: bool) -> list[bytes]:
        con = sqlite3.connect(path, uri=uri, timeout=2)
        try:
            rows = con.execute("select data from executor_metadata order by idx").fetchall()
        finally:
            con.close()
        return [r[0] if isinstance(r[0], (bytes, bytearray)) else str(r[0]).encode("utf-8", "replace") for r in rows]

    try:
        return _query(db_path.resolve().as_uri() + "?mode=ro", True)
    except Exception:
        pass
    # App 正在寫入時可能無法直接開啟：複製一份到暫存再讀，讀完刪除
    tmp = Path(tempfile.mkdtemp(prefix="agent_log_db_"))
    try:
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(db_path) + suffix)
            if src.exists():
                shutil.copy2(src, tmp / (db_path.name + suffix))
        return _query(str(tmp / db_path.name), False)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _transcript_model(app_data: Path, conv_id: str) -> str | None:
    """Antigravity 2.39 起，對話紀錄的每則回覆都有 model 欄位（實際使用的模型）。取最後一則回覆的值。"""
    tr = Path(app_data) / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        lines = tr.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return None
    for line in reversed(lines):
        try:
            step = json.loads(line)
        except Exception:
            continue
        if step.get("type") == "PLANNER_RESPONSE" and step.get("model"):
            return str(step["model"])
    return None


def _db_model(app_data: Path, conv_id: str) -> str | None:
    db_path = Path(app_data) / "conversations" / f"{conv_id}.db"
    if not db_path.exists():
        return None
    try:
        found = None
        for blob in _read_executor_metadata(db_path):
            m = _MAIN_MODEL_RE.search(blob)
            if m:
                found = m.group(1).decode("utf-8", "replace")
        return found
    except Exception:
        return None


def detect_actual_model(app_data: Path, conv_id: str, wait_seconds: float = 0.0) -> str | None:
    """實際使用的主模型代號：先讀對話紀錄的 model 欄位（每則回覆都有，最準確），
    還沒有回覆時改讀 conversations/<id>.db 的 executor_metadata；都讀不到回傳 None。"""
    if not conv_id:
        return None
    deadline = time.time() + max(0.0, wait_seconds)
    while True:
        found = _transcript_model(app_data, conv_id) or _db_model(app_data, conv_id)
        if found:
            return found
        if time.time() >= deadline:
            return None
        time.sleep(0.5)


def get_agy_title(app_data: Path, conv_id: str) -> str:
    pbtxt = Path(app_data) / "annotations" / f"{conv_id}.pbtxt"
    if not conv_id or not pbtxt.exists():
        return ""
    try:
        m = re.search(r'title:\s*"((?:[^"\\]|\\.)*)"', pbtxt.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(1).encode("utf-8").decode("unicode_escape", errors="replace").encode("latin-1", "replace").decode("utf-8", "replace")
    except Exception:
        pass
    return ""


def log_dir_for(project_dir: str | None) -> Path:
    if project_dir:
        p = Path(project_dir)
        if p.is_dir():
            return p / LOG_SUBDIR
    return UNASSIGNED_DIR


def _acquire_lock(lock_path: Path, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 30:
                    lock_path.unlink()  # 上一個程式異常結束留下的鎖
                    continue
            except FileNotFoundError:
                continue
            if time.time() >= deadline:
                return False
            time.sleep(0.05)


def append_record(project_dir: str | None, record: dict[str, Any]) -> dict[str, Any]:
    """寫入一筆紀錄。回傳 {"log_file": 路徑} 或 {"log_error": 原因}，不丟出例外。"""
    try:
        now = datetime.now().astimezone()
        rec = {"time": now.isoformat(timespec="seconds")}
        rec.update({k: v for k, v in record.items() if v not in (None, "")})
        d = log_dir_for(project_dir)
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{now:%Y-%m}.jsonl"
        lock = d / ".write.lock"
        locked = _acquire_lock(lock)
        try:
            with open(f, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fh.flush()
        finally:
            if locked:
                try:
                    lock.unlink()
                except FileNotFoundError:
                    pass
        out: dict[str, Any] = {"log_file": str(f)}
        if not locked:
            out["log_warning"] = "寫入鎖逾時，仍已寫入；若同時有多筆寫入，該行可能與其他行交錯。"
        return out
    except Exception as e:  # noqa: BLE001 - 紀錄失敗不能阻擋傳訊
        return {"log_error": f"{type(e).__name__}: {e}"}
