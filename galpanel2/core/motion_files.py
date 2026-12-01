"""On-disk bookkeeping for ``<library>.motion``: where a work's clip lives, how a
finished clip is swapped in, and where clips go when their work leaves the shelf.

Nothing here deletes a clip that the user could still want. Removed works are parked
in ``_removed`` under the work's uuid (and come back with the work, e.g. after a
database backup is restored); clips the program did not make are parked in
``_replaced`` before they are overwritten.
"""
from __future__ import annotations

from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
import time

MOTION_SUFFIX = ".motion"
REMOVED_DIR = "_removed"
REPLACED_DIR = "_replaced"
TEMP_PREFIX = ".tmp-"
# meta.json "source" of clips made by this program; anything else is the user's own.
GENERATED_SOURCE = "cover"
RENAME_TRIES = 5
RENAME_WAIT = 0.1

_log = logging.getLogger("galpanel2.motion")


def motion_root(lib_path) -> Path:
    return Path(str(lib_path) + MOTION_SUFFIX)


def work_dir(lib_path, work_id: int) -> Path:
    return motion_root(lib_path) / str(int(work_id))


def has_clip(folder) -> bool:
    folder = Path(folder)
    try:
        return (folder / "loop.mp4").is_file() and (folder / "poster.jpg").is_file()
    except OSError:
        return False


def clip_kind(lib_path, work_id: int) -> str:
    """"none", "generated" (made by this program) or "custom" (anything else on disk)."""
    folder = work_dir(lib_path, work_id)
    if not os.path.lexists(folder):
        return "none"
    if has_clip(folder):
        try:
            data = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            if (isinstance(data, dict) and data.get("source") == GENERATED_SOURCE
                    and not os.path.lexists(folder / "intro.mp4")):
                return "generated"
        except (OSError, ValueError):
            pass
        return "custom"
    try:
        return "custom" if any(folder.iterdir()) else "none"
    except OSError:
        return "custom"


def _rename(src: Path, dst: Path, tries: int | None = None) -> None:
    """os.rename, riding out the short locks Windows players and scanners hold."""
    tries = tries or RENAME_TRIES
    for attempt in range(tries):
        try:
            os.rename(src, dst)
            return
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(RENAME_WAIT)


def _free_name(directory: Path, name: str) -> Path:
    target, n = directory / name, 2
    while os.path.lexists(target):
        target, n = directory / f"{name}.{n}", n + 1
    return target


def make_temp(lib_path, work_id: int) -> Path:
    root = motion_root(lib_path)
    root.mkdir(exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{TEMP_PREFIX}{int(work_id)}-", dir=root))


def discard_temp(folder) -> None:
    folder = Path(folder)
    if not folder.name.startswith(TEMP_PREFIX):
        return
    for _ in range(RENAME_TRIES):  # a killed encoder's file can stay locked for a moment
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return
        time.sleep(RENAME_WAIT)


def clean_temps(lib_path) -> None:
    """Drop half-made clips left by a crash. Only call while holding the library open for writing."""
    try:
        leftovers = [p for p in motion_root(lib_path).iterdir() if p.name.startswith(TEMP_PREFIX)]
    except OSError:
        return
    for folder in leftovers:
        discard_temp(folder)


def install(lib_path, work_id: int, temp, *, replace: bool = False, tries: int | None = None) -> bool:
    """Move a finished temp folder into place. False when a clip is already there and
    ``replace`` is off. On any error the previous clip is put back and OSError is raised.
    Pass ``tries=1`` on a GUI thread: a player only lets go of its file while events run."""
    temp = Path(temp)
    if not has_clip(temp):
        raise OSError("incomplete clip")
    root, final = motion_root(lib_path), work_dir(lib_path, work_id)
    kind = clip_kind(lib_path, work_id)
    if kind == "none":
        if os.path.lexists(final):
            final.rmdir()
        _rename(temp, final, tries)
        return True
    if not replace:
        return False
    if kind == "custom":
        keep = root / REPLACED_DIR
        keep.mkdir(exist_ok=True)
        parked = _free_name(keep, f"{int(work_id)}-{datetime.now():%Y%m%d-%H%M%S}")
    else:
        parked = _free_name(root, f"{TEMP_PREFIX}{int(work_id)}-old")
    _rename(final, parked, tries)
    try:
        _rename(temp, final, tries)
    except OSError:
        _rename(parked, final)
        raise
    if kind == "generated":
        discard_temp(parked)
    return True


def archive_removed(lib_path, works: dict[int, str]) -> list[int]:
    """Park the clips of works that just left the library. ``works`` maps id to uuid.

    Row ids are reused by SQLite, so a folder left under the old id would show up on
    whatever work gets that id next. Never raises: the database change already happened.
    """
    root, done = motion_root(lib_path), []
    for work_id, uuid in works.items():
        src = root / str(int(work_id))
        try:
            if not os.path.lexists(src):
                continue
            keep = root / REMOVED_DIR
            keep.mkdir(exist_ok=True)
            _rename(src, _free_name(keep, str(uuid)))
            done.append(int(work_id))
        except OSError as exc:
            _log.warning("Could not set aside motion folder of removed work %s: %s", work_id, exc)
    return done


def restore_removed(lib_path, works: dict[str, int]) -> list[int]:
    """Give parked clips back to works that are in the library again. ``works`` maps uuid to id."""
    root, done = motion_root(lib_path), []
    try:
        parked = [p for p in (root / REMOVED_DIR).iterdir() if p.name in works]
    except OSError:
        return done
    for src in parked:
        work_id = works[src.name]
        dst = root / str(int(work_id))
        try:
            if os.path.lexists(dst):
                continue
            _rename(src, dst)
            done.append(int(work_id))
        except OSError as exc:
            _log.warning("Could not restore motion folder of work %s: %s", work_id, exc)
    return done
