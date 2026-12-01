"""Per-copy archive passwords and notes stored in an optional on-demand table.

Keeps PRAGMA user_version at 6 and avoids Qt/UI dependencies so read-only
libraries and non-UI callers can inspect archives cleanly.
"""
from __future__ import annotations

from dataclasses import dataclass

from .domain import utc_now

PASSWORD_SOURCES = ("user", "guess", "none")

_CREATE_SQL = """CREATE TABLE IF NOT EXISTS copy_archive_info(
  copy_id INTEGER PRIMARY KEY REFERENCES copies(id) ON DELETE CASCADE,
  password TEXT,
  password_source TEXT NOT NULL DEFAULT 'user' CHECK(password_source IN ('user','guess','none')),
  note TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
)"""


@dataclass(frozen=True)
class ArchiveRow:
    copy_id: int
    work_id: int
    title: str
    path: str
    size_bytes: int | None
    availability: str
    packed_only: bool
    password: str | None
    password_source: str | None
    note: str


def _table_exists(c, name: str = "copy_archive_info") -> bool:
    return (
        c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _sort_key(text: str) -> tuple[bytes, str]:
    """Order Chinese titles by GB18030/pinyin while remaining case-insensitive."""
    folded = (text or "").casefold()
    return (folded.encode("gb18030", "replace"), folded)


def _check_archive_copy(c, copy_id: int) -> None:
    row = c.execute("SELECT kind FROM copies WHERE id=?", (copy_id,)).fetchone()
    if row is None:
        raise KeyError(copy_id)
    if row[0] != "archive":
        raise ValueError("Only archive copies can have archive info")


def list_archives(lib) -> list[ArchiveRow]:
    """Return all non-deleted archive copies without creating tables or writing."""
    with lib.connection() as c:
        rows = c.execute(
            "SELECT cp.id, cp.work_id, w.title, cp.path, cp.size_bytes, cp.availability "
            "FROM copies cp JOIN works w ON w.id = cp.work_id "
            "WHERE cp.kind = 'archive'"
        ).fetchall()
        folder_works = {
            int(r[0])
            for r in c.execute("SELECT DISTINCT work_id FROM copies WHERE kind = 'folder'")
        }
        deleted_copies: set[int] = set()
        if _table_exists(c, "copy_storage"):
            deleted_copies = {
                int(r[0])
                for r in c.execute("SELECT copy_id FROM copy_storage WHERE state = '已删除'")
            }
        info_map: dict[int, tuple[str | None, str, str]] = {}
        if _table_exists(c, "copy_archive_info"):
            for r in c.execute(
                "SELECT copy_id, password, password_source, note FROM copy_archive_info"
            ):
                info_map[int(r[0])] = (r[1], r[2], r[3] or "")

    out: list[ArchiveRow] = []
    for r in rows:
        copy_id = int(r[0])
        if copy_id in deleted_copies:
            continue
        work_id = int(r[1])
        info = info_map.get(copy_id)
        if info is None:
            pw, pw_source, note = None, None, ""
        else:
            pw, pw_source, note = info
        out.append(
            ArchiveRow(
                copy_id=copy_id,
                work_id=work_id,
                title=str(r[2]),
                path=str(r[3]),
                size_bytes=int(r[4]) if r[4] is not None else None,
                availability=str(r[5]),
                packed_only=work_id not in folder_works,
                password=pw,
                password_source=pw_source,
                note=note,
            )
        )
    out.sort(key=lambda item: (_sort_key(item.title), _sort_key(item.path)))
    return out


def get_info(lib, copy_id: int) -> tuple[str | None, str, str] | None:
    """Return ``(password, password_source, note)`` for ``copy_id``, or ``None``."""
    with lib.connection() as c:
        if not _table_exists(c, "copy_archive_info"):
            return None
        row = c.execute(
            "SELECT password, password_source, note FROM copy_archive_info WHERE copy_id=?",
            (copy_id,),
        ).fetchone()
    if row is None:
        return None
    return (row[0], row[1], row[2] or "")


def set_password(lib, copy_id: int, password: str | None, source: str = "user") -> None:
    """Set or clear the password for an archive copy."""
    if source not in PASSWORD_SOURCES:
        raise ValueError(f"Invalid password source: {source!r}")
    with lib.transaction() as c:
        _check_archive_copy(c, copy_id)
        has_table = _table_exists(c, "copy_archive_info")
        existing_note = ""
        if has_table:
            existing = c.execute(
                "SELECT note FROM copy_archive_info WHERE copy_id=?",
                (copy_id,),
            ).fetchone()
            if existing is not None:
                existing_note = existing[0] or ""

        if source == "none":
            stored_pw: str | None = None
            stored_src = "none"
        elif password is None or password == "":
            if not existing_note:
                if has_table:
                    c.execute("DELETE FROM copy_archive_info WHERE copy_id=?", (copy_id,))
                return
            stored_pw = None
            stored_src = "user"
        else:
            stored_pw = str(password)
            stored_src = source

        c.execute(_CREATE_SQL)
        c.execute(
            "INSERT INTO copy_archive_info(copy_id, password, password_source, note, updated_at) "
            "VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(copy_id) DO UPDATE SET "
            "password=excluded.password, password_source=excluded.password_source, "
            "updated_at=excluded.updated_at",
            (copy_id, stored_pw, stored_src, existing_note, utc_now()),
        )


def set_note(lib, copy_id: int, note: str | None) -> None:
    """Set or clear the note for an archive copy."""
    clean_note = "" if note is None else str(note).strip()
    with lib.transaction() as c:
        _check_archive_copy(c, copy_id)
        has_table = _table_exists(c, "copy_archive_info")
        existing = None
        if has_table:
            existing = c.execute(
                "SELECT password, password_source FROM copy_archive_info WHERE copy_id=?",
                (copy_id,),
            ).fetchone()

        if not clean_note:
            if existing is None:
                return
            if existing[0] is None and existing[1] != "none":
                c.execute("DELETE FROM copy_archive_info WHERE copy_id=?", (copy_id,))
                return

        c.execute(_CREATE_SQL)
        if existing is None:
            c.execute(
                "INSERT INTO copy_archive_info(copy_id, password, password_source, note, updated_at) "
                "VALUES(?, NULL, 'user', ?, ?)",
                (copy_id, clean_note, utc_now()),
            )
        else:
            c.execute(
                "UPDATE copy_archive_info SET note=?, updated_at=? WHERE copy_id=?",
                (clean_note, utc_now(), copy_id),
            )
