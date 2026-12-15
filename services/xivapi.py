"""Small, bounded client for FFCafe's XIVAPI v2 service.

The plugin only keeps the short fields needed to answer a query.  It does not
mirror the game data set: search responses and individual rows are cached in
AstrBot's plugin-data directory with a short TTL, and stale entries are used
only when the public endpoint is temporarily unavailable.
"""

from __future__ import annotations

import asyncio
import re
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .http import create_http_client
from .storage import EntryCache, JsonStore, get_plugin_data_dir

XIVAPI_BASE_URL = "https://xivapi-v2.xivcdn.com/api"
XIVAPI_DOC_URL = "https://xivapi-v2.xivcdn.com/zh-cn/docs/welcome/"
XIVAPI_LANGUAGE = "chs"
XIVAPI_CACHE_TTL_SECONDS = 6 * 60 * 60
XIVAPI_CACHE_VERSION = 1
XIVAPI_MAX_LIMIT = 5
XIVAPI_MAX_PAGES = 12

# These sheets have a stable Name field and cover the public /ff14 wiki
# command without requesting the whole data set.  Quest is kept first because
# it is the most common exact match and also supplies the main-scenario graph.
SEARCH_SHEETS = (
    "Quest",
    "Item",
    "Achievement",
    "Mount",
    "Companion",
    "Emote",
    "Orchestrion",
    "TripleTriadCard",
    "FishParameter",
    "FishingSpot",
    "GatheringItem",
    "GatheringPoint",
    "Recipe",
    "GilShop",
    "SpecialShop",
)

SEARCH_FIELDS = (
    "Name,Description,Text,Expansion.Name,JournalGenre.Name,"
    "JournalGenre.JournalCategory.Name,ItemUICategory.Name,LevelItem@as(raw),LevelEquip,EquipSlotCategory@as(raw),"
    "ClassJobCategory.Name,ClassJobLevel,PreviousQuest@as(raw)"
)


class XIVAPIError(RuntimeError):
    """Base error raised for an invalid or unavailable XIVAPI response."""


class XIVAPIUnavailable(XIVAPIError):
    """The endpoint could not be reached after bounded retries."""


@dataclass(frozen=True)
class XIVAPIRow:
    sheet: str
    row_id: int
    score: float
    fields: dict[str, Any]
    api_version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> XIVAPIRow | None:
        try:
            row_id = int(value.get("row_id"))
        except (TypeError, ValueError):
            return None
        fields = value.get("fields", {})
        if not isinstance(fields, dict):
            fields = {}
        try:
            score = float(value.get("score", 0))
        except (TypeError, ValueError):
            score = 0.0
        return cls(
            sheet=str(value.get("sheet", "")),
            row_id=row_id,
            score=score,
            fields=fields,
            api_version=str(value.get("api_version", "")),
        )


def _normalise_query(query: str) -> str:
    return re.sub(r"\s+", " ", query.strip()).casefold()


class XIVAPIService:
    """Async XIVAPI v2 client with fresh/stale cache fallback."""

    def __init__(
        self,
        config: dict[str, Any],
        data_dir: str | Path | None = None,
    ):
        self.config = config
        directory = get_plugin_data_dir(data_dir) / "xivapi"
        self.cache = EntryCache(directory / "entries")
        self._legacy = JsonStore(directory / "cache.json")
        self._request_semaphore = asyncio.Semaphore(4)
        self._status = ContextVar("xivapi_status", default=(None, None, ""))

    @property
    def last_error(self):
        return self._status.get()[0]

    @property
    def last_cached_at(self):
        return self._status.get()[1]

    @property
    def last_result_from_cache(self):
        return self.last_cached_at is not None

    @property
    def last_api_version(self):
        return self._status.get()[2]

    @staticmethod
    def _now() -> float:
        return datetime.now(timezone.utc).timestamp()

    @staticmethod
    def _cache_key(prefix: str, value: str) -> str:
        return f"{prefix}:{_normalise_query(value)}"

    @staticmethod
    def _decode_entry(entry):
        try:
            timestamp = float(entry["cached_at"])
            if not 0 < timestamp < 253402300799:
                return None, []
            rows = [
                r
                for raw in entry["rows"]
                if isinstance(raw, dict) and (r := XIVAPIRow.from_dict(raw))
            ]
            version = entry.get("api_version")
            if len(rows) != len(entry["rows"]) or (
                version and any(r.api_version and r.api_version != version for r in rows)
            ):
                return None, []
            return timestamp, rows
        except (KeyError, ValueError, TypeError, OverflowError):
            return None, []

    async def cached_rows(self, key, fetch, limit):
        async with self.cache.lock(key):
            old = await self.cache.read(key)
            if old.get("version") != XIVAPI_CACHE_VERSION:
                old = {}
            stamp, rows = self._decode_entry(old)
            ver = str(old.get("api_version", ""))
            self._status.set((None, None, ver))
            if stamp and 0 <= self._now() - stamp < (XIVAPI_CACHE_TTL_SECONDS if rows else 120):
                return rows[:limit]
            try:
                data, version = await fetch()
            except XIVAPIError as exc:
                if not old:
                    legacy = await asyncio.to_thread(self._legacy.read, {})
                    if isinstance(legacy, dict):
                        stamp, rows = self._decode_entry(legacy.get(key))
                stale = stamp if rows else None
                self._status.set((self._error_text(exc, stale), stale, ver))
                return rows[:limit]
            self._status.set((None, None, version))
            await self.cache.write(
                key,
                {
                    "version": XIVAPI_CACHE_VERSION,
                    "cached_at": self._now(),
                    "api_version": version,
                    "rows": [r.to_dict() for r in data[:XIVAPI_MAX_LIMIT]],
                },
            )
            return data[:limit]

    async def _request_json(
        self,
        client: httpx.AsyncClient,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        endpoint = f"{XIVAPI_BASE_URL}/{path.lstrip('/')}"
        last_error: Exception | None = None
        async with self._request_semaphore:
            for attempt in range(3):
                try:
                    response = await client.get(endpoint, params=params)
                    if response.status_code in {403, 408, 425, 429, 500, 502, 503, 504}:
                        if attempt >= 2:
                            response.raise_for_status()
                        retry_after = response.headers.get("Retry-After", "")
                        try:
                            delay = min(float(retry_after), 3.0)
                        except (TypeError, ValueError):
                            delay = 0.25 * (attempt + 1)
                        await asyncio.sleep(max(delay, 0.05))
                        continue
                    response.raise_for_status()
                    payload = (
                        await asyncio.to_thread(response.json)
                        if len(response.content) > 262144
                        else response.json()
                    )
                    if not isinstance(payload, dict):
                        raise XIVAPIError("XIVAPI 返回格式不是对象")
                    return payload
                except (
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.HTTPError,
                    OSError,
                ) as exc:
                    last_error = exc
                    if attempt >= 2:
                        break
                    await asyncio.sleep(0.15 * (attempt + 1))
                except (ValueError, XIVAPIError) as exc:
                    last_error = exc
                    break
        raise XIVAPIUnavailable(str(last_error or "XIVAPI 请求失败")) from last_error

    async def _search_page(
        self,
        query: str | None,
        sheets: str,
        fields: str,
        limit: int,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "sheets": sheets,
            "fields": fields,
            "language": XIVAPI_LANGUAGE,
            "limit": min(max(limit, 1), 500),
        }
        if cursor:
            params = {
                "cursor": cursor,
                "language": XIVAPI_LANGUAGE,
                "limit": params["limit"],
                "fields": fields,
            }
        elif query:
            params["query"] = query
        async with create_http_client(self.config, timeout=20.0) as client:
            return await self._request_json(client, "search", params)

    @staticmethod
    def _rows_from_payload(payload: dict[str, Any]) -> list[XIVAPIRow]:
        result = []
        api_version = str(payload.get("version", ""))
        for raw in payload.get("results", []):
            if not isinstance(raw, dict):
                continue
            row = XIVAPIRow.from_dict({**raw, "api_version": api_version})
            if row and row.sheet:
                result.append(row)
        return result

    async def search_rows(
        self,
        query: str,
        limit: int = 5,
        sheets: tuple[str, ...] = SEARCH_SHEETS,
        fields: str = SEARCH_FIELDS,
    ) -> list[XIVAPIRow]:
        """Search exact names first, then a bounded fuzzy name search."""

        query = re.sub(r"\s+", " ", query.strip())
        limit = min(max(int(limit), 1), XIVAPI_MAX_LIMIT)
        if not query:
            self._status.set((None, None, ""))
            return []
        names = ",".join(sheets)
        key = self._cache_key("search", f"{names}|{fields}|{query}")

        async def fetch():
            escaped = query.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))
            for operator in ("=", "~"):
                payload = await self._search_page(
                    f'Name{operator}"{escaped}"', names, fields, XIVAPI_MAX_LIMIT
                )
                if not isinstance(payload.get("results"), list):
                    raise XIVAPIError("搜索响应缺少结果")
                data = self._rows_from_payload(payload)
                if data:
                    break
            return data, str(payload.get("version", ""))

        return await self.cached_rows(key, fetch, limit)

    async def search_all_rows(
        self,
        query: str,
        sheets: tuple[str, ...] = ("Quest",),
        fields: str = SEARCH_FIELDS,
        max_pages: int = XIVAPI_MAX_PAGES,
    ) -> list[XIVAPIRow]:
        """Read a bounded cursor-paginated search, used for the quest graph."""

        rows: list[XIVAPIRow] = []
        cursor: str | None = None
        self._status.set((None, None, ""))
        try:
            page_limit = min(max(int(max_pages), 1), XIVAPI_MAX_PAGES)
            for _ in range(page_limit):
                payload = await self._search_page(
                    query if cursor is None else None,
                    ",".join(sheets),
                    fields,
                    500,
                    cursor,
                )
                rows.extend(self._rows_from_payload(payload))
                self._status.set((None, None, str(payload.get("version", ""))))
                cursor = str(payload.get("next") or "") or None
                if not cursor:
                    break
            return rows
        except XIVAPIError as exc:
            self._status.set((self._error_text(exc, None), None, ""))
            return []

    async def get_row(
        self,
        sheet: str,
        row_id: int,
        fields: str = SEARCH_FIELDS,
        *,
        expected_version: str = "",
    ) -> XIVAPIRow | None:
        """Fetch one detailed row; return no fabricated data on failure."""

        key = self._cache_key(
            "row",
            f"{sheet}:{row_id}:{fields}" + (f":{expected_version}" if expected_version else ""),
        )

        async def fetch():
            try:
                async with create_http_client(self.config, timeout=12.0) as client:
                    payload = await asyncio.wait_for(
                        self._request_json(
                            client,
                            f"sheet/{quote(sheet, safe='')}/{int(row_id)}",
                            {"language": XIVAPI_LANGUAGE, "fields": fields},
                        ),
                        timeout=12,
                    )
            except asyncio.TimeoutError as exc:
                raise XIVAPIUnavailable("详情查询超时") from exc
            version = str(payload.get("version", ""))
            if expected_version and version and expected_version != version:
                raise XIVAPIError("详情版本不一致")
            if (
                not isinstance(payload.get("fields"), dict)
                or payload.get("row_id", row_id) != row_id
            ):
                raise XIVAPIError("详情数据无效")
            return [XIVAPIRow(sheet, row_id, 1.0, payload["fields"], version)], version

        rows = await self.cached_rows(key, fetch, 1)
        return rows[0] if rows else None

    @staticmethod
    def row_url(row: XIVAPIRow) -> str:
        return (
            f"{XIVAPI_BASE_URL}/sheet/{quote(row.sheet, safe='')}/{row.row_id}"
            f"?language={XIVAPI_LANGUAGE}"
        )

    @staticmethod
    def _error_text(error: Exception, cached_at: float | None) -> str:
        if cached_at:
            cached = (
                datetime.fromtimestamp(cached_at, timezone.utc)
                .astimezone()
                .isoformat(
                    timespec="seconds",
                )
            )
            return f"XIVAPI v2 暂时不可用，已返回缓存（缓存于 {cached}）：{type(error).__name__}"
        return f"XIVAPI v2 暂时不可用：{type(error).__name__}"
