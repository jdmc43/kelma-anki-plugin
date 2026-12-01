"""Filesystem rules that differ on Windows.

* Media created on a Mac, iPhone or Android device can carry names that NTFS
  cannot store: ``a:b.jpg`` would silently become an alternate data stream of
  ``a``, ``<>"|?*`` and control characters raise EINVAL, ``NUL.mp3``/``COM1``
  address devices, and a trailing dot or space is stripped (so ``x.png.``
  overwrites ``x.png``). Such files are skipped with an explanation instead of
  aborting the whole sync or corrupting another file.
* Replacing a file that another process (Anki's reviewer, an antivirus or
  search indexer) holds open fails transiently with a sharing violation, so
  the final rename is retried briefly.
"""

from __future__ import annotations

import os
import time
from typing import Callable

IS_WINDOWS = os.name == "nt"

_INVALID_CHARS = set('<>:"|?*') | {chr(code) for code in range(32)}
_RESERVED_STEMS = (
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{n}" for n in range(1, 10)}
    | {f"LPT{n}" for n in range(1, 10)}
    | {"COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³"}
)
# NTFS allows 255 UTF-16 code units per path component.
_MAX_COMPONENT_UTF16 = 255


def windows_name_problem(filename: str) -> str | None:
    """Why `filename` cannot be stored as a file on Windows, or None."""
    if not filename:
        return "empty name"
    bad = sorted({ch for ch in filename if ch in _INVALID_CHARS})
    if bad:
        shown = " ".join(repr(ch)[1:-1] for ch in bad)
        return f"contains characters Windows does not allow ({shown})"
    if filename[-1] in ". ":
        return "ends with a dot or space"
    stem = filename.split(".", 1)[0].rstrip(" ").upper()
    if stem in _RESERVED_STEMS:
        return f"uses the reserved Windows device name {stem}"
    if len(filename.encode("utf-16-le")) // 2 > _MAX_COMPONENT_UTF16:
        return "is longer than 255 characters"
    return None


def local_name_problem(filename: str) -> str | None:
    """Like windows_name_problem, but only on Windows."""
    return windows_name_problem(filename) if IS_WINDOWS else None


def long_path(path: str | os.PathLike[str]) -> str:
    """Absolute path that bypasses MAX_PATH (260) on Windows."""
    text = os.path.abspath(os.fspath(path))
    if not IS_WINDOWS or text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def replace_with_retry(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    attempts: int = 8,
    sleep: Callable[[float], None] = time.sleep,
    replace: Callable[[str, str], None] = os.replace,
) -> None:
    """os.replace that survives brief sharing violations on Windows.

    Windows refuses to replace a file while another process has it open
    without FILE_SHARE_DELETE (PermissionError, WinError 5 or 32). Such locks
    are usually released within milliseconds; back off for up to ~2.5 s.
    """
    delay = 0.02
    for attempt in range(attempts):
        try:
            replace(os.fspath(source), os.fspath(destination))
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            sleep(delay)
            delay = min(delay * 2, 1.0)
