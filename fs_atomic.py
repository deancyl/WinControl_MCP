"""Shared atomic file writes and thread-safe JSON hot-cache primitives.

Pure Python stdlib module used across WinControl_MCP to eliminate duplicated
temp-file + os.replace + Windows WinError 32 (PermissionError) retry loops and
duplicated (path, st_mtime_ns, st_size) config cache logic.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    retries: int = 3,
    backoff_base: float = 0.05,
    constant_backoff: bool = False,
    dot_prefix: bool = True,
) -> None:
    """Atomically write bytes via sibling temp file + os.replace with WinError 32 retry."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    name = f".{target.name}" if dot_prefix else target.name
    tmp = target.with_name(f"{name}.{os.getpid()}.{threading.get_ident()}.tmp")
    last_exc: Exception | None = None
    try:
        tmp.write_bytes(data)
        attempts = max(1, int(retries))
        for attempt in range(attempts):
            try:
                os.replace(tmp, target)
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    delay = backoff_base if constant_backoff else backoff_base * (attempt + 1)
                    time.sleep(delay)
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
    retries: int = 3,
    backoff_base: float = 0.05,
    constant_backoff: bool = False,
    dot_prefix: bool = True,
) -> None:
    """Atomically write UTF-8 text; pass newline='\\n' to normalize CRLF/CR to LF."""
    if newline == "\n":
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    atomic_write_bytes(
        path,
        text.encode(encoding),
        retries=retries,
        backoff_base=backoff_base,
        constant_backoff=constant_backoff,
        dot_prefix=dot_prefix,
    )


def atomic_write_json(
    path: Path,
    data: Any,
    *,
    indent: int | None = 2,
    trailing_newline: bool = False,
    retries: int = 3,
    backoff_base: float = 0.05,
    constant_backoff: bool = False,
    dot_prefix: bool = True,
) -> None:
    """Atomically write JSON with UTF-8 encoding and WinError 32 retry."""
    raw = json.dumps(data, ensure_ascii=False, indent=indent)
    if trailing_newline:
        raw += "\n"
    atomic_write_text(
        path,
        raw,
        retries=retries,
        backoff_base=backoff_base,
        constant_backoff=constant_backoff,
        dot_prefix=dot_prefix,
    )


class CachedJsonFile:
    """Thread-safe (path, st_mtime_ns, st_size) JSON hot cache with deepcopy isolation.

    Accepts a dynamic `path_getter` so module-level `CONFIG_PATH` overrides in tests
    always resolve to the active path without rebuilding the cache instance.
    """

    def __init__(
        self,
        path_or_getter: Path | Callable[[], Path],
        *,
        missing_raises: bool = False,
    ) -> None:
        self._path_getter: Callable[[], Path] = (
            path_or_getter if callable(path_or_getter) else (lambda p=Path(path_or_getter): p)
        )
        self.missing_raises = missing_raises
        self._cache_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._key: tuple[str, int, int] = ("", -1, -1)
        self._data: dict[str, Any] = {}

    def _current_path(self) -> Path:
        return Path(self._path_getter())

    def invalidate(self) -> None:
        with self._cache_lock:
            self._key = ("", -1, -1)
            self._data = {}

    def read(self) -> dict[str, Any]:
        target = self._current_path()
        cp_str = str(target)
        with self._cache_lock:
            if not target.is_file():
                if self.missing_raises:
                    raise RuntimeError(f"Missing config file: {target}")
                return {}
            try:
                st = target.stat()
            except OSError as exc:
                if self.missing_raises:
                    raise RuntimeError(f"Cannot stat config file: {target}") from exc
                return {}
            key = (cp_str, st.st_mtime_ns, st.st_size)
            if key == self._key and self._data:
                return copy.deepcopy(self._data)
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._key = key
                self._data = copy.deepcopy(data)
                return copy.deepcopy(data)
            return {}

    def write(
        self,
        data: dict[str, Any],
        *,
        trailing_newline: bool = True,
        retries: int = 3,
        require_parent: bool = False,
    ) -> None:
        target = self._current_path()
        if require_parent and not target.parent.exists():
            return
        with self._write_lock:
            atomic_write_json(target, data, indent=2, trailing_newline=trailing_newline, retries=retries)
            self._update_cache_locked(target, data)

    def update(
        self,
        mutator: Callable[[dict[str, Any]], Any],
        *,
        trailing_newline: bool = True,
        retries: int = 3,
    ) -> bool:
        target = self._current_path()
        with self._write_lock:
            if target.is_file():
                data = json.loads(target.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            else:
                data = {}
            if not bool(mutator(data)):
                return False
            atomic_write_json(target, data, indent=2, trailing_newline=trailing_newline, retries=retries)
            self._update_cache_locked(target, data)
            return True

    def _update_cache_locked(self, target: Path, data: dict[str, Any]) -> None:
        try:
            st = target.stat()
            new_key = (str(target), st.st_mtime_ns, st.st_size)
        except OSError:
            new_key = ("", -1, -1)
        with self._cache_lock:
            self._key = new_key
            self._data = copy.deepcopy(data)
