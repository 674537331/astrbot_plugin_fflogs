"""Resolve only SpecialShop entries that actually reward the requested item."""

from __future__ import annotations

import asyncio
import re

from astrbot.api import logger

from .xivapi import XIVAPIError, XIVAPIRow, XIVAPIService

FIELDS = (
    "Name,UseCurrencyType,Item[].Item@as(raw),Item[].ReceiveCount,"
    "Item[].ItemCost[].Name,Item[].CurrencyCost,Item[].CollectabilityCost,Item[].ReceiveHq"
)
# SpecialShop uses type 4 for these scrip exchanges, despite the usual
# type 16. The similarly encoded tomestone shops use their normal title.
SCRIP_SHOPS = {
    1770637,  # 巧手工票 · 卓越系列
    1770638,  # 大地工票 · 卓越系列
}
SCRIPS = {
    1: "巧手红票",
    2: "巧手紫票",
    3: "大地红票",
    4: "大地紫票",
    5: "兵团徽章",
    6: "巧手橙票",
    7: "大地橙票",
}


def currency_name(shop: dict, shop_id: int, item: dict) -> str:
    item_id = item.get("row_id", item.get("value"))
    if type(item_id) is not int or item_id <= 0:
        return ""
    name = (item.get("fields") or {}).get("Name", "")
    if item_id >= 10:
        return name
    kind = shop.get("UseCurrencyType")
    if kind == 16 or shop_id in SCRIP_SHOPS:
        return SCRIPS.get(item_id, "")
    if kind in (2, 4):
        if item_id == 1:
            return "亚拉戈诗学神典石"
        # Small numbers represent currency slots, not crystal item IDs.
        # Seasonal currencies change. Only accept an explicit shop label.
        match = re.search(r"亚拉戈[^（）()· ]{1,6}?神典石", shop.get("Name", ""))
        return match.group() if match else ""
    return name if kind == 8 and item_id == 1 else ""


def _optional_field(listing: dict, field: str, index: int):
    values = listing.get(field)
    if isinstance(values, list) and index < len(values):
        return values[index]
    return None


def exchange_lines(rows: list[dict], item_id: int) -> list[str]:
    output = []
    for shop in rows:
        if not isinstance(shop, dict) or not isinstance(shop.get("fields"), dict):
            continue
        fields = shop["fields"]
        sid = shop.get("row_id")
        label = (fields.get("Name") or "").strip() or f"兑换商店 #{sid}"
        if "测试用" in label:
            continue
        for listing in fields.get("Item") or []:
            try:
                received = listing.get("Item@as(raw)", [])
                if item_id not in received:
                    continue
                idx = received.index(item_id)
                count = int(listing["ReceiveCount"][idx])
                if count <= 0:
                    continue
                costs = []
                for j, amount in enumerate(listing["CurrencyCost"]):
                    if not amount:
                        continue
                    name = currency_name(fields, sid, listing["ItemCost"][j])
                    if not name or int(amount) < 1:
                        costs = []
                        break
                    limit = _optional_field(listing, "CollectabilityCost", j)
                    attr = f"（收藏价值≥{limit}）" if limit else ""
                    costs.append(f"{name}{attr} ×{amount}")
                if not costs:
                    continue
                quality = " HQ" if _optional_field(listing, "ReceiveHq", idx) else ""
            except (KeyError, TypeError, AttributeError, ValueError, IndexError):
                continue
            line = f"{label} · {' + '.join(costs)} → {count} 件{quality}"
            if line not in output:
                output.append(line)
            if len(output) >= 5:
                return output
    return output


async def item_exchange(api: XIVAPIService, item_id: int, version: str) -> str:
    async def fetch():
        try:
            payload = await asyncio.wait_for(
                api._search_page(f"Item[].Item[]={int(item_id)}", "SpecialShop", FIELDS, 12),
                timeout=8,
            )
        except asyncio.TimeoutError as exc:
            raise XIVAPIError("兑换资料查询超时") from exc
        actual = str(payload.get("version", ""))
        if version and actual and actual != version:
            raise XIVAPIError("兑换表版本不一致")
        lines = exchange_lines(payload["results"], item_id)
        return [XIVAPIRow("SpecialShop", item_id, 1.0, {"lines": lines}, actual)], actual

    try:
        rows = await api.cached_rows(f"exchange:v2:{version}:{item_id}", fetch, 1)
        if not rows:
            return "兑换资料暂不可用"
        lines = rows[0].fields["lines"]
        if not lines:
            return "未查到可确认的兑换材料"
        return "特殊商店兑换（最多 5 条）\n" + "\n".join(lines)
    except (ValueError, TypeError, AttributeError, KeyError, XIVAPIError) as exc:
        logger.debug("兑换资料暂不可用：%s", type(exc).__name__)
        return "兑换资料暂不可用"
