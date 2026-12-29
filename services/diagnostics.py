"""Read-only dependency probes. Never print credentials, raw responses or session IDs."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx

from .config import feature_enabled, reminder_types
from .fashion import FASHION_REPORT_URL
from .ffxiv import NEWS_CATEGORY_CODES, NEWS_LIST_URL, UNIVERSALIS_API_URL
from .http import config_text, create_http_client
from .xivapi import XIVAPI_BASE_URL


def cache_stats(root: Path) -> str:
    count = size = images = 0
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            size += path.stat().st_size
        except OSError:
            continue
        count += 1
        images += path.parent.name == "generated"
    return f"插件数据 {size / 1048576:.2f} MiB（{count} 个文件，生成图 {images} 张）"


class Diagnostics:
    def __init__(self, config, fflogs):
        self.config = config
        self.fflogs = fflogs
        self._until = 0.0
        self._lock = asyncio.Lock()
        self._results = []

    async def probe(self, url, params, expected):
        async with create_http_client(self.config, timeout=10.0) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            data = response.json()
        ok = isinstance(data, dict) and expected in data
        if expected == "Code":
            ok = ok and str(data["Code"]) == "0"
        return "可用" if ok else "响应异常"

    async def logs(self):
        if not all(config_text(self.config, k) for k in ("client_id", "client_secret")):
            return "未配置凭据"
        result = await self.fflogs._post(
            "{worldData{expansions{id}} rateLimitData{limitPerHour pointsSpentThisHour pointsResetIn}}",
            {},
        )
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, dict) or not (data.get("worldData") or {}).get("expansions"):
            return "鉴权异常"
        rate = data.get("rateLimitData")
        if isinstance(rate, dict):
            limit = rate.get("limitPerHour")
            spent = rate.get("pointsSpentThisHour")
            reset = rate.get("pointsResetIn")
            if (
                type(limit) in (int, float)
                and type(spent) in (int, float)
                and limit > 0
                and spent >= 0
            ):
                remaining = max(0, int(limit - spent))
                if type(reset) in (int, float) and reset > 0:
                    mins = max(1, int((reset + 59) // 60))
                    return f"鉴权通过（剩余点数 {remaining}/{int(limit)}，约 {mins} 分钟重置）"
                return f"鉴权通过（剩余点数 {remaining}/{int(limit)}）"
        return "鉴权通过"

    async def sources(self):
        async with self._lock:
            if time.monotonic() < self._until:
                return self._results
            checks = {}

            def enabled(name):
                return feature_enabled(self.config, name)

            if any(enabled(n) for n in ("price", "wiki", "wiki_llm_tool")):
                checks["XIVAPI"] = self.probe(
                    XIVAPI_BASE_URL + "/sheet/Item/1",
                    {"fields": "Name", "language": "chs"},
                    "fields",
                )
            if enabled("price"):
                checks["Universalis"] = self.probe(
                    UNIVERSALIS_API_URL + "/China/2",
                    {"listings": 1, "entries": 0, "fields": "listings.pricePerUnit"},
                    "listings",
                )
            if (
                enabled("events")
                or enabled("patch")
                or reminder_types(self.config) & {"event_start", "event_end"}
            ):
                checks["国服公告"] = self.probe(
                    NEWS_LIST_URL,
                    {
                        "gameCode": "ff",
                        "CategoryCode": NEWS_CATEGORY_CODES,
                        "pageIndex": 0,
                        "pageSize": 1,
                    },
                    "Code",
                )
            if enabled("fashion") or "fashion" in reminder_types(self.config):
                checks["时尚评鉴"] = self.probe(
                    FASHION_REPORT_URL + "api/report-state", {}, "lastOptions"
                )
            if enabled("logs"):
                checks["FFLogs"] = self.logs()
            results = await asyncio.gather(
                *(asyncio.wait_for(c, 12.0) for c in checks.values()), return_exceptions=True
            )
            self._results = []
            for label, value in zip(checks, results, strict=True):
                if isinstance(value, (asyncio.TimeoutError, httpx.TimeoutException)):
                    value = "请求超时"
                elif isinstance(value, httpx.HTTPStatusError):
                    value = f"HTTP {value.response.status_code}"
                elif not isinstance(value, str):
                    value = "请求失败"
                self._results.append(f"{label} · {value}")
            self._until = time.monotonic() + 60
            return self._results
