import asyncio
from datetime import datetime

import httpx

from services.ffxiv import CHINA_TZ, EventItem, FFXIVService


def test_parse_announcement_time_uses_china_timezone():
    now = datetime(2026, 7, 30, 9, 0, tzinfo=CHINA_TZ)

    start_at, end_at = FFXIVService.parse_announcement_time(
        "活动时间：2026年7月30日 10:00-12:30",
        now,
    )

    assert start_at == datetime(2026, 7, 30, 10, 0, tzinfo=CHINA_TZ)
    assert end_at == datetime(2026, 7, 30, 12, 30, tzinfo=CHINA_TZ)


def test_parse_announcement_time_handles_overnight_range():
    now = datetime(2026, 7, 30, 9, 0, tzinfo=CHINA_TZ)

    start_at, end_at = FFXIVService.parse_announcement_time(
        "7月30日 23:00-02:00",
        now,
    )

    assert start_at == datetime(2026, 7, 30, 23, 0, tzinfo=CHINA_TZ)
    assert end_at == datetime(2026, 7, 31, 2, 0, tzinfo=CHINA_TZ)


def test_event_with_unconfirmed_date_is_displayed_but_not_reminder_ready():
    item = {"Id": 9, "Title": "季节活动开启", "Summary": "活动时间：待定"}

    result = FFXIVService.build_event_item(item, {}, datetime(2026, 9, 9, tzinfo=CHINA_TZ))

    assert isinstance(result, EventItem)
    assert result.date_text == "时间待确认"
    assert result.date_confirmed is False
    assert result.start_at is None


def test_event_category_filters_merchandise_and_offline_events():
    assert FFXIVService.build_event_item({"Title": "周边商品销售活动"}, {}) is None
    assert FFXIVService.build_event_item({"Title": "线下直播节目"}, {}) is None


def test_lowest_world_listings_deduplicates_and_sorts():
    def listing(world, price, **extra):
        return {"worldName": world, "pricePerUnit": price, "quantity": 1, **extra}

    result = FFXIVService.lowest_world_listings([
        listing("甲", 100),
        listing("甲", 1),
        listing("乙", 3, hq=True),
        listing("丙", 5),
        listing("丁", 4),
        listing("戊", 2),
        listing("己", 6),
        listing("无效", 0),
        listing("", 1),
        {"worldName": "坏数据", "pricePerUnit": None, "quantity": 1},
    ])
    assert [entry["worldName"] for entry in result] == ["甲", "戊", "乙", "丁", "丙"]
    assert [entry["pricePerUnit"] for entry in result] == [1, 2, 3, 4, 5]
    assert result[2]["hq"] is True


def test_market_region_query_uses_all_listings_and_reports_fewer_worlds(monkeypatch):
    from services import ffxiv

    def respond(request):
        if request.url.host == "xivapi-v2.xivcdn.com":
            return httpx.Response(200, json={
                "results": [{"row_id": 7, "fields": {"Name": "测试物品"}}],
            })
        assert request.url.path == "/api/v2/China/7"
        assert "listings" not in request.url.params
        assert request.url.params["entries"] == "0"
        return httpx.Response(200, json={"listings": [
            {"worldID": 1, "worldName": "白银乡", "pricePerUnit": 80, "quantity": 5},
            {"worldID": 1, "pricePerUnit": 70, "quantity": 1, "hq": True},
            {"worldID": 2, "worldName": "红玉海", "pricePerUnit": 90, "quantity": 2},
        ]})

    monkeypatch.setattr(
        ffxiv, "create_http_client",
        lambda config, timeout: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    result = asyncio.run(FFXIVService({}).query_prices("测试物品"))
    assert "TOP 2" in result
    assert "白银乡：70 金币/件 x1 (HQ)" in result
    assert result.count("白银乡") == 1
    assert "不足 5 个服务器" in result


def test_market_empty_data():
    assert FFXIVService.lowest_world_listings([]) == []


def test_model_world_price_is_filtered_before_top_five():
    listings = [{"worldName": f"服务器{n}", "pricePerUnit": n, "quantity": 1} for n in range(1, 10)]
    assert FFXIVService.lowest_world_listings(listings, only_world="服务器8") == [listings[7]]
    assert not FFXIVService.lowest_world_listings(listings, only_world="白银乡")
