"""Persistent filesystem helpers used by the plugin.

AstrBot plugins must not put mutable data next to their source files.  This
module keeps that rule in one place and remains importable in unit tests where
AstrBot itself is not installed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from astrbot.api import logger

PLUGIN_NAME = "astrbot_plugin_fflogs"


def get_plugin_data_dir(data_dir: str | Path | None = None) -> Path:
    """Return and create the plugin data directory.

    The optional argument is intentionally public so tests can use a temporary
    directory without monkeypatching AstrBot's global path.
    """

    if data_dir is not None:
        path = Path(data_dir)
    else:
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            path = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        except (ImportError, AttributeError):
            # This fallback is only for standalone tests/development.  At
            # runtime AstrBot's data path is always preferred.
            path = Path("data") / "plugin_data" / PLUGIN_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


class JsonStore:
    """Small atomic JSON store for cache files and generated metadata."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def read(self, default: Any) -> Any:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return default

    def write(self, value: Any) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=self.path.parent,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, self.path)
        finally:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


class EntryCache:
    """Bounded atomic entries, with same-key request coalescing."""

    def __init__(self, directory: Path, capacity: int = 512):
        self.directory = directory
        self.capacity = capacity
        self._guard = asyncio.Lock()
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._remaining = 0

    def lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    def _store(self, key: str) -> JsonStore:
        return JsonStore(self.directory / (hashlib.sha256(key.encode()).hexdigest() + ".json"))

    async def read(self, key: str) -> dict:
        item = await asyncio.to_thread(self._store(key).read, {})
        return item if isinstance(item, dict) else {}

    def _write(self, key: str, value: dict) -> None:
        store = self._store(key)
        if not store.path.exists():
            if self._remaining <= 0:
                files = sorted(
                    (
                        p
                        for p in self.directory.glob("*.json")
                        if re.fullmatch(r"[0-9a-f]{64}\.json", p.name)
                    ),
                    key=lambda p: p.stat().st_mtime,
                )
                keep = max(0, self.capacity - max(1, self.capacity // 8))
                for path in files[: max(0, len(files) - keep)]:
                    path.unlink(missing_ok=True)
                self._remaining = self.capacity - min(len(files), keep)
            self._remaining -= 1
        store.write(value)

    async def write(self, key: str, value: dict) -> None:
        async with self._guard:
            try:
                await asyncio.to_thread(self._write, key, value)
            except OSError:
                logger.warning("FF14 缓存写入失败", exc_info=True)


def cleanup_generated(root: Path, now: float, max_age: float = 86400) -> int:
    removed = 0
    for image in (root / "generated").glob("*.png"):
        if not re.fullmatch(r"(?:calendar|pvp-weekly)-[0-9a-f]{12}\.png", image.name):
            continue
        try:
            if image.is_file() and now - image.stat().st_mtime > max_age:
                image.unlink()
                removed += 1
        except OSError:
            continue
    return removed
