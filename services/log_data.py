"""Small, bounded FFLogs tool responses. No external URLs are fetched."""

import asyncio
import json
import re
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

import httpx

from .fflogs import FFLogsAPIError, RateLimited
from .rankings import nonnegative

CODE = re.compile(r"[A-Za-z0-9]{16}")
QUOTA_BASIC = "rateLimitData { limitPerHour pointsSpentThisHour pointsResetIn }"
QUOTA = """rateLimitData {
  limitPerHour pointsSpentThisHour pointsResetIn
  databaseLimitPerHour databasePointsSpentThisHour
}"""
MAX_CALLS = 8
REPORT_CACHE_TTL = 120.0
REPORT_CACHE_MAX = 32
SHANGHAI = timezone(timedelta(hours=8))


class LogError(Exception):
    """Safe message for the model, never raw GraphQL errors or response bodies."""


def obj(value):
    return value if isinstance(value, dict) else {}


def rows(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def label(value):
    return " ".join(value.split())[:100] if isinstance(value, str) else ""


def number(row, *keys):
    return next((row[k] for k in keys if nonnegative(row.get(k)) is not None), None)


def timestamp(ms):
    if nonnegative(ms) is not None and ms < 253402000000000:
        return datetime.fromtimestamp(ms / 1000, SHANGHAI).isoformat(timespec="seconds")
    return None


def link(code, fight=None):
    if not isinstance(code, str) or not CODE.fullmatch(code):
        return None
    if fight is not None and (type(fight) is not int or fight <= 0):
        return None
    path = f"https://cn.fflogs.com/reports/{code}"
    return f"{path}?fight={fight}" if fight else path


def chinese(report):
    region = obj(report.get("region"))
    return any(label(region.get(k)).lower() in {"cn", "china", "中国", "中国大陆", "国服"}
               for k in ("slug", "compactName", "name"))


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _clock(seconds):
    total = int(abs(seconds) + 0.5)
    sign = "-" if seconds < 0 and total else ""
    minutes, remainder = divmod(total, 60)
    return f"{sign}{minutes}:{remainder:02d}"


_CLOCKS = {"时长秒": "时长", "最快秒": "最快", "施放秒": "施放时间", "秒": "时间",
           "覆盖秒": "覆盖时长", "死亡秒": "死亡时间"}
_INTEGER = {"数值", "最佳数值", "合计rDPS", "rDPS", "HPS", "DPS"}


def compact(data):
    """Format only at the model boundary. Cache and compare unrounded values."""
    if isinstance(data, list):
        items = [compact(i) for i in data]
        if len(items) >= 3 and all(isinstance(r, dict) for r in items):
            columns = list(dict.fromkeys(k for r in items for k in r))
            shared = {}
            if "副本" in columns:
                for k in ("分组", "指标", "职业"):
                    if k in items[0] and all(r.get(k) == items[0][k] for r in items):
                        shared[k] = items[0][k]
                        columns.remove(k)
            table = {**shared, "列": columns, "行": [[r.get(k) for k in columns] for r in items]}
            if columns and len(_json(table)) < len(_json(items)):
                return table
        return items
    if not isinstance(data, dict):
        return data
    out = {}
    for k, v in data.items():
        if v is None or v == "" or (k in {"进行中", "转场"} and v is False):
            continue
        if k in {"Boss剩余%", "fightPercentage"} and data.get("通关") and v == 0:
            continue
        if k == "施放秒":
            v = [_clock(t) for t in v]
            k = _CLOCKS[k]
        elif type(v) in (int, float):
            if k in _CLOCKS:
                k, v = _CLOCKS[k], _clock(v)
            elif k in _INTEGER:
                v = round(v)
            elif k.endswith(("分位", "%")) or k == "fightPercentage":
                v = round(v, 1)
        else:
            v = compact(v)
        if v != [] and v != {}:
            out[k] = v
    return out


def encode(data):
    """Trim whole rows, not column headers, warnings or individual cells."""
    result = compact(data)
    while True:
        text = _json(result)
        if len(text) <= 14000:
            return text
        candidates = []
        for key, value in result.items():
            if key == "警告":
                continue
            items = value.get("行") if isinstance(value, dict) else value
            if isinstance(items, list) and len(items) > 1:
                candidates.append((key, items))
        if not candidates:
            return _json({"错误": "结果太长，请指定单个副本、角色或分析项目。"})
        section, target = max(candidates, key=lambda pair: len(_json(pair[1])))
        cut = max(1, len(target) // 5)
        if section == "死前8秒":
            del target[:cut]
        else:
            del target[-cut:]
        result["输出截断"] = True


class MemoryCache:
    """Per-instance LRU for successful public reads, bounded by count and serialized size."""

    def __init__(self, max_entries=256, max_bytes=8 * 1024 * 1024):
        self.items = OrderedDict()
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.size = 0

    def _remove(self, key):
        self.size -= self.items.pop(key)[1]

    def get(self, key):
        entry = self.items.get(key)
        if entry is None:
            return None
        if entry[0] <= time.monotonic():
            self._remove(key)
            return None
        self.items.move_to_end(key)
        return entry[2]

    def put(self, key, data, ttl):
        size = len(_json(data).encode()) + len(str(key).encode())
        if size > self.max_bytes // 4:
            return
        if key in self.items:
            self._remove(key)
        self.items[key] = (time.monotonic() + ttl, size, data)
        self.size += size
        while self.size > self.max_bytes or len(self.items) > self.max_entries:
            self._remove(next(iter(self.items)))


def _has_db_quota_error(errors):
    messages = " ".join(str(e.get("message")) for e in errors).casefold()
    return "databaselimitperhour" in messages or "databasepointsspentthishour" in messages


class Budget:
    """Bound advanced tool calls per bot. Keep the last 5% for basic commands."""

    def __init__(self, service):
        self.service = service
        self.slots = asyncio.Semaphore(2)
        self.quota_lock = asyncio.Lock()
        self.cache = MemoryCache()
        self.pending = 0
        self.blocked_until = 0.0
        self.checked_until = 0.0
        self.supports_db_quota = True
        self._report_cache: OrderedDict[str, dict] = OrderedDict()

    def quota_fields(self):
        return QUOTA if self.supports_db_quota else QUOTA_BASIC

    def check(self):
        remaining = self.blocked_until - time.monotonic()
        if remaining > 0:
            raise LogError(f"FFLogs 剩余额度不足，暂停深入查询，约 {int(remaining) + 1} 秒后重试。")

    def update(self, rate):
        now = time.monotonic()
        reset = min(number(rate, "pointsResetIn") or 60, 3600)
        for key, used in (("limitPerHour", "pointsSpentThisHour"),
                          ("databaseLimitPerHour", "databasePointsSpentThisHour")):
            limit, spent = number(rate, key), number(rate, used)
            if limit and spent is not None:
                self.checked_until = now + min(60, reset)
                if spent >= limit * 0.95:
                    self.blocked_until = max(self.blocked_until, now + reset)

    def get_report_cache(self, code):
        now = time.monotonic()
        entry = self._report_cache.get(code)
        if not entry or entry["expires_at"] <= now:
            self._report_cache.pop(code, None)
            return None
        self._report_cache.move_to_end(code)
        return entry

    def put_report_cache(self, code, **updates):
        now = time.monotonic()
        for key in [k for k, v in self._report_cache.items() if v["expires_at"] <= now]:
            del self._report_cache[key]
        # Refreshing live fights must not keep the access/region check alive forever.
        entry = self._report_cache.get(code) or {"expires_at": now + REPORT_CACHE_TTL}
        entry.update(updates)
        self._report_cache[code] = entry
        self._report_cache.move_to_end(code)
        while len(self._report_cache) > REPORT_CACHE_MAX:
            self._report_cache.popitem(last=False)


class Request:
    def __init__(self, budget):
        self.budget = budget
        self.warnings = []
        self.calls = 0
        self.best_fight = None

    async def _post_with_quota_fallback(self, query, variables):
        try:
            payload = await self.budget.service._post(query, variables)
        except httpx.HTTPStatusError as exc:
            if (
                exc.response.status_code == 400
                and QUOTA in query
            ):
                try:
                    body = exc.response.json()
                except ValueError:
                    body = {}
                if _has_db_quota_error(rows(obj(body).get("errors"))):
                    self.budget.supports_db_quota = False
                    return await self.budget.service._post(
                        query.replace(QUOTA, QUOTA_BASIC), variables
                    )
            raise
        errors = rows(obj(payload).get("errors"))
        if errors and QUOTA in query and _has_db_quota_error(errors):
            self.budget.supports_db_quota = False
            return await self.budget.service._post(query.replace(QUOTA, QUOTA_BASIC), variables)
        return payload

    async def fetch(self, query, variables, *, optional=False):
        try:
            self.budget.check()
            if self.calls >= MAX_CALLS:
                raise LogError("达到单次查询上限。")
            self.calls += 1
            payload = await self._post_with_quota_fallback(query, variables)
            data = obj(obj(payload).get("data"))
            self.budget.update(obj(data.get("rateLimitData")))
            errors = rows(obj(payload).get("errors"))
            if errors:
                # Never echo upstream error text. It may include raw inputs.
                messages = " ".join(str(e.get("message")) for e in errors).casefold()
                if "archiv" in messages or "归档" in messages:
                    raise LogError("战报已归档，当前公开接口无法读取。")
                if "private" in messages or "permission" in messages:
                    raise LogError("战报未公开或无权访问。")
                if not (data.get("reportData") or data.get("characterData")):
                    raise LogError("FFLogs 未返回可用数据，可能是参数不受支持或访问受限。")
                self.warnings.append("部分 FFLogs 字段请求失败，缺失值不可视为零。")
            if not data:
                raise LogError("FFLogs 未返回可用数据。")
            return data
        except (LogError, RateLimited) as exc:
            if not optional:
                raise
            self.warnings.append(str(exc))
        except (httpx.HTTPError, asyncio.TimeoutError, OSError, FFLogsAPIError, ValueError) as exc:
            if not optional:
                raise LogError("FFLogs 请求失败，请稍后重试或检查凭据。") from exc
            self.warnings.append("后续请求失败，已保留上一步结果。")
        return {}

    async def preflight(self):
        # Quota reads are shared. check/update are synchronous on this event loop.
        async with self.budget.quota_lock:
            self.budget.check()
            if time.monotonic() >= self.budget.checked_until:
                await self.fetch("query Budget { " + self.budget.quota_fields() + " }", {})
                self.budget.check()
                if time.monotonic() >= self.budget.checked_until:
                    raise LogError("无法确认 FFLogs 剩余额度，暂不执行深入查询。")
