import asyncio
import html
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx
from astrbot.api import logger

from .http import create_http_client

CN_REGION = "China"
PRICE_LIMIT = 5
CHINA_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
XIVAPI_SEARCH_URL = "https://xivapi-v2.xivcdn.com/api/search"
UNIVERSALIS_API_URL = "https://universalis.app/api/v2"
NEWS_LIST_URL = "https://cqnews.web.sdo.com/api/news/newsList"
NEWS_DETAIL_URL = "https://cqnews.web.sdo.com/api/news/newsDetail"
NEWS_DETAIL_BASE_URL = "https://ff.web.sdo.com/web8/index.html#/newstab/newscont"
NEWS_CATEGORY_CODES = "8324,8325,8326,8327,5309,5310,5311,5312,5313"


class FFXIVAPIError(RuntimeError):
    """An upstream FF14 service returned an invalid response."""


@dataclass(frozen=True)
class EventItem:
    title: str
    url: str
    category: str
    date_text: str
    start_at: datetime | None
    end_at: datetime | None
    date_confirmed: bool


class FFXIVService:
    def __init__(self, config: Mapping[str, Any]):
        self.config = config

    @staticmethod
    def _xivapi_query_value(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    @staticmethod
    def _price_candidates(payload: Any) -> list[tuple[int, str]]:
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise FFXIVAPIError("invalid item search response")
        candidates = {}
        for item in payload["results"]:
            if not isinstance(item, dict) or not isinstance(item.get("fields"), dict):
                continue
            row_id = item.get("row_id")
            name = item["fields"].get("Name")
            if type(row_id) is int and row_id > 0 and isinstance(name, str) and name.strip():
                candidates[row_id] = name.strip()
        return list(candidates.items())

    async def find_items(self, item_name: str) -> list[tuple[int, str]]:
        item_name = item_name.strip()
        if not item_name:
            return []
        escaped = self._xivapi_query_value(item_name)
        params = {"sheets": "Item", "fields": "Name", "language": "chs", "limit": 20}
        async with create_http_client(self.config, timeout=12) as client:
            for operator in ("=", "~"):
                query = f'Name{operator}"{escaped}"'
                response = await client.get(XIVAPI_SEARCH_URL, params={**params, "query": query})
                response.raise_for_status()
                candidates = self._price_candidates(response.json())
                exact = [(i, n) for i, n in candidates if n.casefold() == item_name.casefold()]
                if exact:
                    return exact[:5]
        return candidates[:5]

    @staticmethod
    def format_prices_choice(items):
        return "🔎 找到多个物品，5 分钟内回复 /ff14 price #编号 选择。\n" + "\n".join(
            f"#{i} {name}" for i, (_, name) in enumerate(items, 1)
        )

    @staticmethod
    def lowest_world_listings(listings: list[Any], *, only_world="") -> list[dict[str, Any]]:
        """Return one cheapest valid listing per world, then rank globally."""
        names_by_id = {
            entry["worldID"]: entry["worldName"].strip()
            for entry in listings
            if isinstance(entry, dict)
            and type(entry.get("worldID")) is int
            and isinstance(entry.get("worldName"), str)
            and entry["worldName"].strip()
        }
        best: dict[str, dict[str, Any]] = {}
        for entry in listings:
            if not isinstance(entry, dict):
                continue
            price = entry.get("pricePerUnit")
            quantity = entry.get("quantity")
            if type(price) is not int or price <= 0 or type(quantity) is not int or quantity <= 0:
                continue
            world_id = entry.get("worldID")
            name = entry.get("worldName")
            world = name.strip() if isinstance(name, str) else ""
            if type(world_id) is int and world_id > 0:
                world = names_by_id.get(world_id) or world or f"服务器 ID {world_id}"
            if not world or (only_world and world != only_world):
                continue
            previous = best.get(world)
            if previous is None or price < previous["pricePerUnit"]:
                best[world] = {**entry, "worldName": world}
        return sorted(best.values(), key=lambda entry: (entry["pricePerUnit"], entry["worldName"]))[
            :PRICE_LIMIT
        ]

    async def query_prices(self, item_name: str) -> str:
        item_name = item_name.strip()
        if not item_name:
            return "❌ 物品名不能为空。"

        items = await self.find_items(item_name)
        if not items:
            return f"❌ 未找到物品：{item_name}，请检查名称。"
        if len(items) > 1:
            return self.format_prices_choice(items)
        return await self.prices_for_id(*items[0])

    async def prices_for_id(self, item_id: int, real_name: str, *, world="") -> str:
        async with create_http_client(self.config, timeout=15.0) as client:
            # No listings limit: a global top-N listing cap can contain only one world.
            # Request just the necessary fields to keep the regional response small.
            response = await client.get(
                f"{UNIVERSALIS_API_URL}/{quote(CN_REGION)}/{item_id}",
                params={
                    "entries": 0,
                    "fields": "listings.worldID,listings.worldName,listings.pricePerUnit,"
                    "listings.quantity,listings.hq",
                },
            )
            if response.status_code == 404:
                return f"💵 【{real_name}】未找到市场记录，物品可能不可交易或尚未有人上传价格。"
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("listings"), list):
                raise FFXIVAPIError("invalid Universalis listings response")
            ranked = self.lowest_world_listings(payload["listings"], only_world=world)

        if world and not ranked:
            return f"【{real_name}】{world} 暂无有效在售数据，请核对服务器名。"
        if not ranked:
            return f"💵 【{real_name}】Universalis 暂无有效在售数据。"

        heading = f"{world} 最低单价" if world else f"国服最低单价服务器 TOP {len(ranked)}"
        message = [f"💵 【{real_name}】{heading}"]
        for index, entry in enumerate(ranked, start=1):
            hq_mark = " (HQ)" if entry.get("hq") is True else ""
            message.append(
                f"{index}. {entry['worldName']}：{entry['pricePerUnit']:,} 金币/件"
                f" x{entry['quantity']}{hq_mark}",
            )
        if not world and len(ranked) < PRICE_LIMIT:
            message.append("当前有效在售数据不足 5 个服务器。")
        message.append(
            "数据来源：Universalis 玩家上传的在售记录，可能滞后；NQ/HQ 混合排序，不含税。"
        )
        return "\n".join(message)

    @staticmethod
    def official_news_url(item: Mapping[str, Any]) -> str:
        out_link = item.get("OutLink")
        if isinstance(out_link, str) and out_link.strip():
            return out_link.strip()
        news_id = item.get("Id")
        return f"{NEWS_DETAIL_BASE_URL}/{news_id}" if news_id is not None else NEWS_DETAIL_BASE_URL

    @staticmethod
    def _plain_text_from_html(content: str) -> str:
        text = re.sub(r"<br\s*/?>", "\n", content or "", flags=re.IGNORECASE)
        text = re.sub(r"</p\s*>", "\n", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)
        text = html.unescape(text).replace("\xa0", " ")
        text = re.sub(r"[ \t]+", " ", text)
        return re.sub(r"\n{3,}", "\n\n", text).strip()

    async def _fetch_news_list(
        self,
        client: httpx.AsyncClient,
        category_codes: str,
        page_size: int,
        page_index: int = 0,
    ) -> list[dict[str, Any]]:
        response = await client.get(
            NEWS_LIST_URL,
            params={
                "gameCode": "ff",
                "CategoryCode": category_codes,
                "pageIndex": page_index,
                "pageSize": page_size,
            },
        )
        response.raise_for_status()
        data = response.json()
        if str(data.get("Code")) != "0":
            raise FFXIVAPIError("news list API returned failure")
        items = data.get("Data", [])
        return [item for item in items if isinstance(item, dict)]

    async def _fetch_news_detail(
        self,
        client: httpx.AsyncClient,
        news_id: int,
    ) -> dict[str, Any]:
        response = await client.get(
            NEWS_DETAIL_URL,
            params={"gameCode": "ff", "id": news_id},
        )
        response.raise_for_status()
        data = response.json()
        if str(data.get("Code")) != "0":
            raise FFXIVAPIError("news detail API returned failure")
        detail = data.get("Data", {})
        return detail if isinstance(detail, dict) else {}

    @staticmethod
    def _normalize_now(now: datetime | None) -> datetime:
        if now is None:
            return datetime.now(CHINA_TZ)
        if now.tzinfo is None:
            return now.replace(tzinfo=CHINA_TZ)
        return now.astimezone(CHINA_TZ)

    @classmethod
    def _infer_year(
        cls,
        month: int,
        day: int,
        now: datetime,
    ) -> int:
        candidate = datetime(now.year, month, day, tzinfo=CHINA_TZ)
        if candidate < now - timedelta(days=180):
            return now.year + 1
        if candidate > now + timedelta(days=180):
            return now.year - 1
        return now.year

    @classmethod
    def parse_announcement_time(
        cls,
        text: str,
        now: datetime | None = None,
    ) -> tuple[datetime | None, datetime | None]:
        now = cls._normalize_now(now)
        time_range = re.search(
            r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日\s*"
            r"(\d{1,2}):(\d{2})\s*(?:-|~|—|至|到)\s*"
            r"(?:(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日\s*)?"
            r"(\d{1,2}):(\d{2})",
            text,
        )
        try:
            if time_range:
                (
                    start_year,
                    start_month,
                    start_day,
                    start_hour,
                    start_minute,
                    end_year,
                    end_month,
                    end_day,
                    end_hour,
                    end_minute,
                ) = time_range.groups()
                start_month_int = int(start_month)
                start_day_int = int(start_day)
                start_year_int = int(start_year or 0) or cls._infer_year(
                    start_month_int,
                    start_day_int,
                    now,
                )
                end_year_int = int(end_year or start_year_int)
                end_month_int = int(end_month or start_month_int)
                end_day_int = int(end_day or start_day_int)
                start_at = datetime(
                    start_year_int,
                    start_month_int,
                    start_day_int,
                    int(start_hour),
                    int(start_minute),
                    tzinfo=CHINA_TZ,
                )
                if end_month and not end_year and end_month_int < start_month_int:
                    end_year_int += 1
                end_at = datetime(
                    end_year_int,
                    end_month_int,
                    end_day_int,
                    int(end_hour),
                    int(end_minute),
                    tzinfo=CHINA_TZ,
                )
                if end_at < start_at:
                    if end_day:
                        return None, None
                    end_at += timedelta(days=1)
                return start_at, end_at

            date_range = re.search(
                r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日\s*(?:至|到|-|~|—)\s*"
                r"(?:(?:(\d{4})年)?(\d{1,2})月)?(\d{1,2})日",
                text,
            )
            if date_range:
                (
                    start_year,
                    start_month,
                    start_day,
                    end_year,
                    end_month,
                    end_day,
                ) = date_range.groups()
                start_month_int = int(start_month)
                start_day_int = int(start_day)
                start_year_int = int(start_year or 0) or cls._infer_year(
                    start_month_int,
                    start_day_int,
                    now,
                )
                end_at = datetime(
                    int(end_year)
                    if end_year
                    else start_year_int + int(bool(end_month) and int(end_month) < start_month_int),
                    int(end_month or start_month_int),
                    int(end_day),
                    23,
                    59,
                    59,
                    tzinfo=CHINA_TZ,
                )
                start_at = datetime(
                    start_year_int,
                    start_month_int,
                    start_day_int,
                    tzinfo=CHINA_TZ,
                )
                if end_at < start_at:
                    return None, None
                return start_at, end_at
        except ValueError:
            return None, None
        return None, None

    @staticmethod
    def _event_category(text: str) -> str | None:
        if any(keyword in text for keyword in ("周边", "商品", "手办", "销售", "商城")):
            return None
        if any(keyword in text for keyword in ("直播", "节目", "直播间")):
            return None
        if any(keyword in text for keyword in ("联动", "合作")):
            return "联动活动"
        if any(keyword in text for keyword in ("庆典", "季节", "守护神", "新年", "圣诞", "节日")):
            return "季节活动"
        if any(keyword in text for keyword in ("活动", "奖励", "登录奖", "兑换")):
            return "奖励型运营活动"
        return None

    @classmethod
    def build_event_item(
        cls,
        item: Mapping[str, Any],
        detail: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> EventItem | None:
        detail = detail or {}
        title = str(detail.get("Title") or item.get("Title") or "未命名活动")
        summary = str(detail.get("Summary") or item.get("Summary") or "")
        content = cls._plain_text_from_html(str(detail.get("Content") or ""))
        all_text = f"{title}\n{summary}\n{content}"
        category = cls._event_category(all_text)
        if category is None:
            return None
        start_at, end_at = cls.parse_announcement_time(all_text, now)
        uncertain = bool(re.search(r"\?{2,}|待定|未定|另行通知|时间待确认", all_text))
        confirmed = bool(start_at and end_at and not uncertain)
        if confirmed:
            current = cls._normalize_now(now)
            if end_at < current or start_at > current + timedelta(days=30):
                return None
            date_text = f"{start_at:%Y-%m-%d %H:%M} 至 {end_at:%Y-%m-%d %H:%M}"
        else:
            date_text = "时间待确认"
        source = detail if detail else item
        return EventItem(
            title=title,
            url=cls.official_news_url(source),
            category=category,
            date_text=date_text,
            start_at=start_at if confirmed else None,
            end_at=end_at if confirmed else None,
            date_confirmed=confirmed,
        )

    @staticmethod
    def _event_enabled(config: Mapping[str, Any], category: str) -> bool:
        categories = config.get("event_categories")
        if not isinstance(categories, list):
            return True
        return category in {str(value) for value in categories}

    async def _fetch_event_details(
        self,
        client: httpx.AsyncClient,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        semaphore = asyncio.Semaphore(5)

        async def fetch(item: dict[str, Any]) -> dict[str, Any]:
            news_id = item.get("Id")
            if not isinstance(news_id, int):
                return {}
            async with semaphore:
                try:
                    return await self._fetch_news_detail(client, news_id)
                except Exception as exc:
                    logger.warning("获取活动公告详情失败 %s: %s", news_id, type(exc).__name__)
                    return {}

        return await asyncio.gather(*(fetch(item) for item in items))

    async def get_event_items(self, now: datetime | None = None) -> list[EventItem]:
        async with create_http_client(self.config, timeout=15.0) as client:
            news_items = await self._fetch_news_list(client, NEWS_CATEGORY_CODES, 60)
            candidates = []
            for item in news_items:
                title_text = f"{item.get('Title', '')} {item.get('Summary', '')}"
                if self._event_category(title_text) is not None:
                    candidates.append(item)
            details = await self._fetch_event_details(client, candidates[:20])
        events = []
        for item, detail in zip(candidates[:20], details, strict=True):
            event = self.build_event_item(item, detail, now)
            if event and self._event_enabled(self.config, event.category):
                events.append(event)
        events.sort(key=lambda event: event.start_at or datetime.max.replace(tzinfo=CHINA_TZ))
        return events

    @staticmethod
    def format_events(events: list[EventItem]) -> str:
        if not events:
            return "🎉 当前及未来30天没有已识别的限时活动。"
        lines = ["🎉 当前及未来30天限时活动"]
        for index, event in enumerate(events[:6], start=1):
            lines.append(
                f"{index}. [{event.category}] {event.title}\n时间：{event.date_text}\n{event.url}",
            )
        return "\n".join(lines)

    async def query_events(self, now: datetime | None = None) -> str:
        return self.format_events(await self.get_event_items(now))

    @staticmethod
    def _patch_title(title: str) -> bool:
        return any(keyword in title for keyword in ("版本", "补丁", "更新", "HotFix", "热修复"))

    async def query_patch(self, version: str = "") -> str:
        requested = version.strip()
        async with create_http_client(self.config, timeout=15.0) as client:
            items = await self._fetch_news_list(client, NEWS_CATEGORY_CODES, 40)
        patch_items = [
            item
            for item in items
            if self._patch_title(str(item.get("Title", "")))
            and (not requested or requested.casefold() in str(item.get("Title", "")).casefold())
        ][:8]
        if not patch_items:
            if requested:
                return f"❌ 没有找到国服版本“{requested}”的更新公告。"
            return "📌 暂未获取到国服版本更新公告。"
        lines = [f"📌 国服版本更新（{requested or '最新'}）"]
        for index, item in enumerate(patch_items, start=1):
            title = str(item.get("Title", "未命名版本公告"))
            publish = str(item.get("PublishDate", "")).split(" ")[0].replace("/", "-")
            lines.append(f"{index}. [{publish}] {title}\n{self.official_news_url(item)}")
        if requested:
            lines.append("资料数据源：FFCafe XIVAPI v2；版本详情以以上国服官方公告为准。")
        return "\n".join(lines)
