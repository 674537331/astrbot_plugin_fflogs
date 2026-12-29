"""Fixed CN timestamps and API fixtures for the 2.3 regressions."""

import asyncio
import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from services import ffxiv
from services.exchange import currency_name, exchange_lines
from services.fashion import FashionService
from services.ffxiv import FFXIVService
from services.ocean import OCEAN_REFERENCE_DATE, OceanService
from services.pvp import PvpService
from services.quest import QuestGraphService
from services.reminders import build_reminder_events, due_events, target_issue
from services.schedule import CHINA_TZ, future_et_windows, weather_matches, weather_tables
from services.storage import EntryCache, cleanup_generated
from services.wiki import WikiService

NOW = datetime(2026, 12, 15, 11, 45, tzinfo=CHINA_TZ)


def test_full_pvp_cycles_and_reset():
    pvp = PvpService({})
    start = datetime(2026, 4, 27, 23, tzinfo=CHINA_TZ)
    assert pvp.current_frontline(start - timedelta(seconds=1)).map_id == "triumph"
    assert [pvp.current_frontline(start + timedelta(days=i)).map_id for i in range(9)] == [
        "seize",
        "secure",
        "naadam",
        "triumph",
        "seize",
        "shatter",
        "naadam",
        "triumph",
        "seize",
    ]
    start = datetime(2026, 4, 28, 21, tzinfo=CHINA_TZ)
    assert [pvp.current_cc(start + timedelta(hours=i)).map_id for i in range(8)] == [
        "palaistra",
        "volcanic",
        "bayside",
        "cloudnine",
        "castletown",
        "harmonias",
        "redsands",
        "palaistra",
    ]


@pytest.mark.parametrize("hour,minute", [(0, 0), (9, 0), (22, 59), (23, 0)])
def test_monday_frontline_week_includes_active_rotation(hour, minute):
    pvp = PvpService({})
    now = datetime(2026, 12, 14, hour, minute, tzinfo=CHINA_TZ)
    week = pvp.weekly_frontline(now)
    assert len(week) == 7
    assert week[0] == pvp.current_frontline(now)
    assert week[0].start_at == datetime(2026, 12, 13 if hour < 23 else 14, 23, tzinfo=CHINA_TZ)
    assert all(a.end_at == b.start_at for a, b in zip(week, week[1:]))
    assert f"{week[0].start_at:%m-%d %H:%M}–{week[0].end_at:%m-%d %H:%M}" in pvp.format_status(now)


def test_parallel_ocean_routes_and_bad_filter():
    ocean = OceanService({})
    voyages = ocean.future_voyages("", OCEAN_REFERENCE_DATE - timedelta(seconds=1), 145)
    assert voyages[0].route == voyages[144].route == "绯汐海 / 萨维奈岛"
    assert voyages[12].route == voyages[1].route == "罗斯利特湾 / 无二江"
    assert [v.route for v in ocean.future_voyages("北洋", NOW)] == ["梅尔托尔海峡北"] * 3
    for invalid in ["海钓", "不存在", "海"]:
        assert not ocean.future_voyages(invalid, NOW)
        config = {
            "reminder_types": ["ocean"],
            "reminder_targets": [{"type": "ocean", "name": invalid}],
        }
        assert not build_reminder_events(config, PvpService({}), ocean, now=NOW)


def reminders(target, trigger):
    config = {"reminder_types": [target["type"]], "reminder_targets": [target]}
    now = trigger + timedelta(seconds=20)
    before = trigger - timedelta(seconds=40)
    events = build_reminder_events(
        config, PvpService({}), OceanService({}), now=now, last_checked_at=before
    )
    return due_events(events, now, before)


@pytest.mark.parametrize("lead", [0, 10, 180])
def test_scheduler_crosses_start_and_long_leads(lead):
    departure = OceanService({}).future_voyages("红玉海", NOW)[0].depart_at
    start = future_et_windows("02:00-04:00", NOW)[0][0]
    for target, at in [
        ({"type": "ocean", "name": "红玉海"}, departure),
        ({"type": "gather", "name": "矿石", "et_window": "02:00-04:00"}, start),
    ]:
        due = reminders(dict(target, lead_minutes=lead), at - timedelta(minutes=lead))
        assert [e.target_at for e in due] == [at]


def test_cn_weather_and_transition_in_active_window():
    table = weather_tables()
    assert all(sum(weight for _, weight in rates) == 100 for rates in table["rates"].values())
    assert set(table["zones"].values()) <= set(table["rates"])
    at = NOW.replace(hour=11, minute=16, second=40)
    target = {
        "type": "fish",
        "name": "天气鱼",
        "zone": "拉诺西亚低地",
        "weather": "小雨",
        "previous_weather": "碧空",
        "et_window": "12:00-18:00",
        "lead_minutes": 0,
    }
    assert weather_matches(target["zone"], at - timedelta(seconds=1), "碧空")
    assert weather_matches(target["zone"], at, "小雨", "碧空")
    assert [e.target_at for e in reminders(target, at)] == [at]
    assert not reminders(dict(target, previous_weather="小雨"), at)
    for field in ("zone", "weather", "previous_weather"):
        assert target_issue(dict(target, **{field: "未知"}), OceanService({}))


@pytest.mark.parametrize("text", ["12月25日至1月5日", "2026年12月25日10:00至1月5日20:00"])
def test_announcements_cross_year(text):
    start, end = FFXIVService.parse_announcement_time(text, NOW)
    assert (start.year, end.year, end.month, end.day) == (2026, 2027, 1, 5)
    assert FFXIVService.parse_announcement_time("12月25日至2026年1月5日", NOW) == (None, None)


def test_display_limit_does_not_truncate_event_queue(monkeypatch):
    service = FFXIVService({})
    rows = [{"Title": f"季节活动{i}", "Summary": "12月25日至1月5日", "Id": i} for i in range(7)]
    monkeypatch.setattr(service, "_fetch_news_list", AsyncMock(return_value=rows))
    monkeypatch.setattr(service, "_fetch_event_details", AsyncMock(return_value=[{}] * 7))
    events = asyncio.run(service.get_event_items(NOW))
    assert len(events) == 7 and "季节活动6" not in service.format_events(events)
    queue = build_reminder_events(
        {"reminder_types": ["event_start"]},
        PvpService({}),
        OceanService({}),
        events=events,
        now=NOW,
    )
    assert len(queue) == 7 and queue[-1].title == "季节活动6"


def test_fashion_accepts_only_current_concrete_items(monkeypatch):
    monkeypatch.setattr(FashionService, "current_week", staticmethod(lambda: "500"))
    state = {
        "lastOptions": {"week": 500, "reportTitle": "主题"},
        "easy80Fresh": True,
        "easy80": {"itemPairs": [{"slot": "Head", "name": "礼帽"}]},
    }
    assert FashionService.parse_state(state).confirmed
    assert not FashionService.parse_state(dict(state, easy80Fresh=False)).confirmed
    state["lastOptions"]["week"] = 499
    assert not FashionService.parse_state(state).confirmed
    state["lastOptions"]["week"] = 500
    for name in ["80分方案待确认", "待定", "Easy 80 TBD", "pending"]:
        state["easy80"]["itemPairs"][0]["name"] = name
        assert not FashionService.parse_state(state).confirmed


@pytest.mark.parametrize("missing", ["71014", "78900"])
def test_msq_cycles_and_missing_predecessors_do_not_report_percent(tmp_path, missing):
    graph = QuestGraphService({}, tmp_path)
    graph._load = AsyncMock(
        return_value=[
            {"#": "71014", "Name": "循风而行", "Expansion": "5", "PreviousQuest[0]": missing}
        ]
    )
    answer = asyncio.run(graph.progress_for("循风而行", 71014))
    assert "%" not in answer and "不完整" in answer


def test_exchange_costs_are_for_the_selected_reward():
    listing = {
        "Item@as(raw)": [49524, 0],
        "ReceiveCount": [1, 0],
        "ItemCost": [
            {"row_id": 3, "fields": {"Name": "水晶"}},
            {"row_id": 1000, "fields": {"Name": "三型通用规格神典石"}},
        ],
        "CurrencyCost": [500, 1, 0],
    }
    shop = {
        "row_id": 123,
        "fields": {
            "UseCurrencyType": 4,
            "Name": "亚拉戈记忆神典石（780品级·武器）",
            "Item": [
                dict(listing, **{"Item@as(raw)": [1, 0], "CurrencyCost": [5, 0]}),
                listing,
                listing,
            ],
        },
    }
    assert exchange_lines([shop], 49524) == [
        "亚拉戈记忆神典石（780品级·武器） · 亚拉戈记忆神典石 ×500 + 三型通用规格神典石 ×1 → 1 件"
    ]
    shop["fields"]["Name"] = "未标记的商店"
    assert exchange_lines([shop], 49524) == []


@pytest.mark.parametrize("optional", [None, [], [0]])
def test_incomplete_optional_exchange_fields_do_not_hide_valid_costs(optional):
    listing = {
        "Item@as(raw)": [0, 5000],
        "ReceiveCount": [0, 2],
        "ItemCost": [None, {"row_id": 300, "fields": {"Name": "兑换券"}}],
        "CurrencyCost": [0, 5],
        "CollectabilityCost": optional,
        "ReceiveHq": optional,
    }
    shop = {"row_id": 100, "fields": {"Name": "样例", "Item": [listing]}}
    assert exchange_lines([None, {"fields": None}, shop], 5000) == ["样例 · 兑换券 ×5 → 2 件"]
    listing.update(ReceiveHq=[False, True], CollectabilityCost=[0, 100])
    assert exchange_lines([shop], 5000) == ["样例 · 兑换券（收藏价值≥100） ×5 → 2 件 HQ"]
    listing["ItemCost"] = []
    assert not exchange_lines([shop], 5000)


@pytest.mark.parametrize(
    "shop_id,kind,label,slot,expected",
    [
        (1770637, 4, "巧手工票", 2, "巧手紫票"),
        (1770638, 4, "大地工票", 4, "大地紫票"),
        (1770446, 2, "亚拉戈天文神典石（武器）", 2, "亚拉戈天文神典石"),
        (1770699, 4, "亚拉戈诗学神典石（660品级·武器）", 1, "亚拉戈诗学神典石"),
        (1770699, 4, "亚拉戈诗学神典石（660品级·武器）", True, ""),
    ],
)
def test_special_shop_currency_slots(shop_id, kind, label, slot, expected):
    shop = {"UseCurrencyType": kind, "Name": label}
    assert currency_name(shop, shop_id, {"row_id": slot}) == expected


def test_exact_price_priority_and_candidates(monkeypatch):
    service = FFXIVService({})
    queries = []

    def get(request):
        assert request.url.params["sheets"] == "Item"
        query = request.url.params["query"]
        queries.append(query)
        if query == 'Name="药"':
            rows = [{"row_id": 42, "fields": {"Name": "药"}}]
        elif query == 'Name="药水"':
            rows = []
        else:
            rows = [{"row_id": i, "fields": {"Name": f"药水{i}"}} for i in range(1, 21)]
        return httpx.Response(200, json={"results": rows})

    monkeypatch.setattr(
        ffxiv,
        "create_http_client",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(get)),
    )
    assert asyncio.run(service.find_items(" 药 ")) == [(42, "药")]
    assert queries == ['Name="药"']
    assert asyncio.run(service.find_items("药水")) == [(i, f"药水{i}") for i in range(1, 6)]
    assert queries[1:] == ['Name="药水"', 'Name~"药水"']


def test_universalis_missing_market_only_handles_404(monkeypatch):
    def get(request):
        return httpx.Response(404 if request.url.path.endswith("/42") else 503)

    monkeypatch.setattr(
        ffxiv,
        "create_http_client",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(get)),
    )
    service = FFXIVService({})
    answer = asyncio.run(service.prices_for_id(42, "水"))
    assert "水" in answer and "不可交易" in answer and "市场记录" in answer
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(service.prices_for_id(43, "药"))


def test_fresh_wiki_search_detail_and_shop_share_requests(tmp_path, monkeypatch):
    service = WikiService({}, tmp_path)
    calls = []

    async def request(client, path, params):
        await asyncio.sleep(0)
        calls.append(path)
        row = {"row_id": 123, "sheet": "Item", "fields": {"Name": "MiXeD"}}
        if path == "search":
            shop = params["sheets"] == "SpecialShop"
            assert params["query"] == ("Item[].Item[]=123" if shop else 'Name="MiXeD"')
            return {"version": "v", "results": [] if shop else [row]}
        return dict(row, version="v")

    monkeypatch.setattr(service.xivapi, "_request_json", request)

    async def run():
        answers = await asyncio.gather(*(service.search_ff14_wiki("MiXeD") for i in range(8)))
        assert all(r and r[0].title == "MiXeD" and "兑换材料" in r[0].acquisition for r in answers)
        assert sorted(calls) == ["search", "search", "sheet/Item/123"]
        monkeypatch.setattr(service.cache, "write", AsyncMock())
        await service.search_ff14_wiki("MiXeD")
        service.cache.write.assert_not_awaited()
        assert len(calls) == 3

    asyncio.run(run())


def test_bounded_cache_and_only_owned_images_removed(tmp_path):
    cache = EntryCache(tmp_path / "cache", capacity=4)

    async def run():
        await asyncio.gather(*(cache.write(str(i), {"i": i}) for i in range(12)))
        assert len(list(cache.directory.glob("*.json"))) <= 4
        assert await cache.read("11") == {"i": 11}

    asyncio.run(run())
    generated = tmp_path / "generated"
    generated.mkdir()
    names = [
        "calendar-0123456789ab.png",
        "pvp-weekly-000011112222.png",
        "calendar-mine.png",
        "pvp-weekly-0123456789ab.png",
    ]
    for name in names:
        (generated / name).touch()
    os.utime(generated / names[3], (NOW.timestamp(), NOW.timestamp()))
    for name in names[:3]:
        os.utime(generated / name, (0, 0))
    assert cleanup_generated(tmp_path, NOW.timestamp()) == 2
    assert {p.name for p in generated.iterdir()} == set(names[2:])


def test_valid_empty_search_invalidates_previous_answer(tmp_path):
    service = WikiService({}, tmp_path)
    from services.wiki import WikiResult

    async def run():
        service._fetch_remote = AsyncMock(
            side_effect=[[WikiResult("物品", "普通", "摘要")], [], TimeoutError()]
        )
        assert await service.search_ff14_wiki("物品")
        assert await service.search_ff14_wiki("物品") == []
        assert service.last_error is None
        assert await service.search_ff14_wiki("物品") == []
        assert service.last_error

    asyncio.run(run())


def test_exchange_timeout_preserves_item_and_never_mixes_versions(tmp_path):
    from services.wiki import WikiResult

    service = WikiService({}, tmp_path)
    row = WikiResult("同名", "普通", "基本资料", sheet="Item", row_id=10, api_version="before")
    service.xivapi._request_json = AsyncMock(
        return_value={"fields": {"Name": "别的内容"}, "version": "after", "row_id": 10}
    )
    service.xivapi._search_page = AsyncMock(side_effect=asyncio.TimeoutError)
    result = asyncio.run(service.detail(row))
    assert result.summary == "基本资料" and "暂不可用" in result.acquisition


def test_known_756_patch_counts_only_that_chapter(tmp_path):
    from services.quest import MAIN_SCENARIO_PATCH_TERMINALS

    service = QuestGraphService({}, tmp_path)
    path = [(i, title) for _, i, title in MAIN_SCENARIO_PATCH_TERMINALS["5"][:-1]]
    path.extend([("71011", "一"), ("71012", "二"), ("71013", "三"), ("71014", "循风而行")])
    records = [
        {"#": key, "Name": name, "PreviousQuest[0]": path[i - 1][0] if i else "0", "Expansion": "5"}
        for i, (key, name) in enumerate(path)
    ]
    service._load = AsyncMock(return_value=records)
    assert "7.56 内约第 4/4 条" in asyncio.run(service.progress_for("循风而行", 71014))


def test_diagnostic_has_short_cache_and_no_exception_text(tmp_path):
    from services.diagnostics import Diagnostics
    from services.fflogs import FFLogsService

    service = Diagnostics({}, FFLogsService({}))
    service.probe = AsyncMock(side_effect=RuntimeError("secret-value"))

    async def run():
        first, second = await asyncio.gather(service.sources(), service.sources())
        assert first == second
        assert service.probe.await_count == 4
        assert "secret-value" not in str(first) and "未配置凭据" in str(first)

    asyncio.run(run())

    fflogs = FFLogsService({"client_id": "id", "client_secret": "sec"})
    fflogs._post = AsyncMock(side_effect=[
        {"data": {"worldData": {"expansions": [{"id": 7}]},
                  "rateLimitData": {"limitPerHour": 3600, "pointsSpentThisHour": 120.5, "pointsResetIn": 601}}},
        {"data": {"worldData": {"expansions": [{"id": 7}]}}},
    ])
    diag = Diagnostics({"client_id": "id", "client_secret": "sec"}, fflogs)
    assert asyncio.run(diag.logs()) == "鉴权通过（剩余点数 3479/3600，约 11 分钟重置）"
    assert asyncio.run(diag.logs()) == "鉴权通过"


def test_no_phantom_quest_page_when_next_is_json_null(tmp_path):
    api = WikiService({}, tmp_path).xivapi
    api._search_page = AsyncMock(return_value={"version": "1", "results": [], "next": None})
    assert asyncio.run(api.search_all_rows("任务")) == []
    api._search_page.assert_awaited_once()


def test_fashion_network_failure_never_recovers_an_expired_week(tmp_path, monkeypatch):
    from services import fashion

    service = FashionService({}, tmp_path)
    monkeypatch.setattr(FashionService, "current_week", staticmethod(lambda: "500"))
    service._write_cache(fashion.FashionReport("499", "旧主题", "旧 80 分", "", confirmed=True))

    def fail(req):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(
        fashion,
        "create_http_client",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(fail)),
    )
    reply = asyncio.run(service.query())
    assert not reply.confirmed and reply.week == "500" and "旧" not in str(reply)


def test_equipment_needs_an_actual_slot_not_just_a_level():
    from services.xivapi import XIVAPIRow

    fields = {
        "Name": "雪峰蛋糕",
        "ItemUICategory": {"fields": {"Name": "食品"}},
        "ClassJobCategory": {"row_id": 0, "fields": {"Name": ""}},
        "LevelEquip": 1,
        "LevelItem@as(raw)": 15,
        "EquipSlotCategory@as(raw)": 0,
    }
    cake = WikiService._make_result(XIVAPIRow("Item", 4729, 1, fields))
    assert cake.page_type == "食品"
    assert not {"职业", "装备等级", "装等"} & cake.details.keys()
    fields.update(
        {
            "Name": "王国黄铜椭圆笔",
            "ItemUICategory": {"fields": {"Name": "画笔"}},
            "LevelEquip": 100,
            "LevelItem@as(raw)": 780,
            "EquipSlotCategory@as(raw)": 13,
        }
    )
    brush = WikiService._make_result(XIVAPIRow("Item", 49524, 1, fields))
    assert brush.page_type == "装备" and brush.details["装等"] == "780"
