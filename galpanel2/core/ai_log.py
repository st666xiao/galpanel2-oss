"""On-demand AI write audit log and AI notes validation helpers (stdlib only).

The ``ai_write_log`` table is created on demand inside the same transaction as
the mutation so ``PRAGMA user_version`` stays at 6 and read-only libraries can
inspect logs without mutating the database file.
"""
from __future__ import annotations

import json

from .domain import utc_now

MAX_AI_NOTES_CHARS = 20000
VALID_VIAS = frozenset({"gui_ipc", "direct_core", "proposal"})

_CREATE_SQL = """CREATE TABLE IF NOT EXISTS ai_write_log(
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  action TEXT NOT NULL,
  work_id INTEGER,
  via TEXT NOT NULL,
  before_json TEXT NOT NULL,
  after_json TEXT NOT NULL
)"""


def compute_ai_notes(old_notes: str, raw_notes: str, mode: str = "replace") -> str:
    """Validate and compute the resulting notes string for AI writes."""
    if mode not in ("replace", "append"):
        raise ValueError(f"Invalid notes mode: {mode!r}")
    notes_text = str(raw_notes)
    old = old_notes or ""
    if mode == "replace":
        if not notes_text.strip() and bool(old.strip()):
            raise ValueError("不允许用空内容清掉整段备注")
        final_notes = notes_text
    else:
        final_notes = (old.rstrip() + "\n\n" + notes_text).strip() if old.strip() else notes_text
    if len(final_notes) > MAX_AI_NOTES_CHARS:
        raise ValueError(f"备注长度不能超过 {MAX_AI_NOTES_CHARS} 字符（当前 {len(final_notes)} 字符）")
    return final_notes


def record_ai_write(
    lib,
    *,
    action: str,
    work_id: int | None,
    via: str,
    before: dict,
    after: dict,
) -> int:
    """Append an ``ai_write_log`` row inside the caller's transaction."""
    if via not in VALID_VIAS:
        raise ValueError(f"Invalid ai_write_log via: {via!r}")
    before_json = json.dumps(before, ensure_ascii=False)
    after_json = json.dumps(after, ensure_ascii=False)
    with lib.transaction() as c:
        c.execute(_CREATE_SQL)
        cur = c.execute(
            "INSERT INTO ai_write_log(at, action, work_id, via, before_json, after_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                utc_now(),
                str(action),
                int(work_id) if work_id is not None else None,
                via,
                before_json,
                after_json,
            ),
        )
        return int(cur.lastrowid)


def _decode_json_obj(raw: str):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


def list_ai_writes(lib, work_id: int | None = None, limit: int = 100) -> list[dict]:
    """Return AI write log entries newest-first (safe on read-only DBs without the table)."""
    lim = int(limit)
    if lim <= 0:
        return []
    with lib.connection() as c:
        has_table = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_write_log'"
        ).fetchone()
        if has_table is None:
            return []
        if work_id is not None:
            rows = c.execute(
                "SELECT id, at, action, work_id, via, before_json, after_json "
                "FROM ai_write_log WHERE work_id=? ORDER BY id DESC LIMIT ?",
                (int(work_id), lim),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT id, at, action, work_id, via, before_json, after_json "
                "FROM ai_write_log ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
    return [
        {
            "id": int(r[0]),
            "at": str(r[1]),
            "action": str(r[2]),
            "work_id": int(r[3]) if r[3] is not None else None,
            "via": str(r[4]),
            "before_json": str(r[5]),
            "after_json": str(r[6]),
            "before": _decode_json_obj(str(r[5])),
            "after": _decode_json_obj(str(r[6])),
        }
        for r in rows
    ]
