"""Per-copy translation options stored in an optional on-demand table.

Keeps PRAGMA user_version at 6 and stores only abstract mode/note choices
(no machine-local paths or ports) so .galdb remains portable and clean.
"""
from __future__ import annotations

from dataclasses import dataclass

from .domain import utc_now

MODES = ("off", "companion", "guide")
MODE_LABELS = {
    "off": "关闭",
    "companion": "联动翻译伴侣",
    "guide": "仅引擎外挂指引",
}

_CREATE_SQL = """CREATE TABLE IF NOT EXISTS copy_translation(
  copy_id INTEGER PRIMARY KEY REFERENCES copies(id) ON DELETE CASCADE,
  mode TEXT NOT NULL CHECK(mode IN ('off','companion','guide')),
  note TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
)"""


@dataclass(frozen=True)
class CopyTranslation:
    copy_id: int
    mode: str = "off"
    note: str = ""


def _table_exists(c) -> bool:
    return (
        c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='copy_translation'"
        ).fetchone()
        is not None
    )


def get_copy_translation(lib, copy_id: int) -> CopyTranslation:
    """Return translation options for a copy without creating tables on read."""
    with lib.connection() as c:
        if c.execute("SELECT 1 FROM copies WHERE id=?", (copy_id,)).fetchone() is None:
            raise KeyError(copy_id)
        if not _table_exists(c):
            return CopyTranslation(copy_id, "off", "")
        row = c.execute(
            "SELECT mode, note FROM copy_translation WHERE copy_id=?", (copy_id,)
        ).fetchone()
        if row is None:
            return CopyTranslation(copy_id, "off", "")
        return CopyTranslation(copy_id, row[0], row[1] or "")


def list_copy_translations(lib) -> dict[int, CopyTranslation]:
    """Return all configured copy translations keyed by copy_id."""
    with lib.connection() as c:
        if not _table_exists(c):
            return {}
        rows = c.execute(
            "SELECT t.copy_id, t.mode, t.note FROM copy_translation t "
            "JOIN copies cp ON cp.id = t.copy_id"
        ).fetchall()
    return {
        int(r[0]): CopyTranslation(int(r[0]), r[1], r[2] or "")
        for r in rows
    }


def set_copy_translation(lib, copy_id: int, mode: str, note: str = "") -> CopyTranslation:
    """Persist translation options for a folder copy."""
    if mode not in MODES:
        raise ValueError(f"Invalid translation mode: {mode!r}")
    if not isinstance(note, str) or "\0" in note or len(note) > 500:
        raise ValueError("Invalid translation note")
    clean_note = note.strip()
    with lib.transaction() as c:
        cp = c.execute("SELECT kind FROM copies WHERE id=?", (copy_id,)).fetchone()
        if cp is None:
            raise KeyError(copy_id)
        if cp[0] == "archive":
            raise ValueError("Archive cannot configure translation")
        if mode == "off" and not clean_note:
            if _table_exists(c):
                c.execute("DELETE FROM copy_translation WHERE copy_id=?", (copy_id,))
            return CopyTranslation(copy_id, "off", "")
        c.execute(_CREATE_SQL)
        c.execute(
            "INSERT INTO copy_translation(copy_id, mode, note, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(copy_id) DO UPDATE SET mode=excluded.mode, note=excluded.note, "
            "updated_at=excluded.updated_at",
            (copy_id, mode, clean_note, utc_now()),
        )
    return CopyTranslation(copy_id, mode, clean_note)
