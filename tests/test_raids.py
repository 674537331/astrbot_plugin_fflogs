import asyncio
from unittest.mock import AsyncMock

import httpx

from services import fflogs, raids
from services.fflogs import FFLogsService, RankingResult
from services.raids import FIGHTS, select_fights


def test_dawntrail_zones_and_splits():
    expected = {
        62: range(93, 97),
        68: range(97, 101),
        73: range(101, 106),
        65: [1079],
        76: [1085],
        58: [1071, 1072, 1078],
        67: [1080, 1081, 1082],
        72: [1083, 1084],
        64: range(3009, 3014),
        66: [2061],
        69: [2062, 2063, 2065, 2066],
        77: range(2075, 2079),
    }
    entries = select_fights(FIGHTS, "7.x")
    assert len(entries) == 37
    assert {(f.zone, f.encounter) for f in entries} == {
        (z, e) for z, ids in expected.items() for e in ids
    }
    for duty, ids in [
        ("m12s", [105, 104]),
        ("M12S门", [104]),
        ("M12Sp2", [105]),
        ("FRU", [1079]),
        ("绝妖星", [1085]),
        ("阿卡狄亚零式登天斗技场 轻量级1", [93]),
        ("幻神龙", [3013]),
        ("极恩欧", [1084]),
        ("血塔3", [2065]),
        ("灭云", [2061]),
        ("0", []),
    ]:
        assert [f.encounter for f in select_fights(FIGHTS, duty)] == ids


def test_null_and_zero_and_mismatched_zones():
    rows = [
        {"encounter": {"id": key}, "rankPercent": p}
        for key, p in [(93, 0), (94, None), (95, "nan"), (96, 101), (97, 99)]
    ]
    results = FFLogsService.extract_results({"s62": {"difficulty": 101, "rankings": rows}})
    assert results == {"M1S": RankingResult(0, "")}
    text = FFLogsService.format_results("角色", "白银乡", results)
    assert "0.0" in text and "()" not in text


def test_one_encounter_requests_only_its_zone():
    client = FFLogsService({})
    client._post = AsyncMock(
        return_value={
            "data": {
                "characterData": {
                    "character": {
                        "s62": {
                            "difficulty": 101,
                            "rankings": [
                                {"encounter": {"id": 93}, "rankPercent": 85},
                                {"encounter": {"id": 94}, "rankPercent": 90},
                            ],
                        }
                    }
                }
            }
        }
    )
    reply = asyncio.run(client.query("角色", "白银乡", "M1S"))
    query, variables = client._post.await_args.args
    assert query.count("zoneRankings") == 1 and "zoneID: 62, difficulty: 101" in query
    assert variables == {"name": "角色", "server": "白银乡", "region": "CN"}
    assert "M1S" in reply and "M2S" not in reply and "万魔殿" not in reply


def test_concurrent_oauth_and_401(monkeypatch):
    client = FFLogsService({"client_id": "demo", "client_secret": "demo"})
    attempts = 0

    async def respond(request):
        nonlocal attempts
        await asyncio.sleep(0.002)
        if request.url.path.endswith("/token"):
            attempts += 1
            return httpx.Response(
                200, json={"access_token": f"token{attempts}", "expires_in": 3600}
            )
        if request.headers["Authorization"] == "Bearer token1":
            return httpx.Response(401)
        return httpx.Response(200, json={"data": {}})

    monkeypatch.setattr(
        fflogs,
        "create_http_client",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )

    async def run():
        responses = await asyncio.gather(*(client._post("q", {}) for _ in range(5)))
        assert responses == [{"data": {}}] * 5

    asyncio.run(run())
    assert attempts == 2


def test_directory_filters_normal_and_other_expansions():
    def zone(z, name):
        return {"id": z, "name": name, "encounters": [{"id": z * 10, "name": "示例首领"}]}

    data = [
        {"zones": [zone(13, "Criterion")]},
        {
            "zones": [
                zone(62, "Arcadion"),
                zone(200, "Another Merchant's Tale"),
                zone(201, "The Final Verse (Quantum)"),
                zone(202, "The Merchant's Tale"),
                zone(203, "深读商客奇谭"),
            ]
        },
    ]
    assert [(f.group, f.encounter) for f in raids.optional_fights(data)] == [
        (raids.CRITERION, 2000),
        (raids.QUANTUM, 2010),
        (raids.ADVANCED, 2030),
    ]


def test_unavailable_directory_does_not_fall_back_to_all_duties():
    client = FFLogsService({})
    client._post = AsyncMock(side_effect=TimeoutError)
    assert "目录暂不可用" in asyncio.run(client.query("角色", "白银乡", "异闻"))
    client._post.assert_awaited_once()


def test_kills_without_percentile_and_real_zero_are_distinct():
    rows = [{"encounter": {"id": 1084}, "totalKills": 2, "rankPercent": None}]
    data = {"z72": {"rankings": rows}}
    selected = select_fights(FIGHTS, "极恩欧")
    results = FFLogsService.extract_results(data, selected)
    assert "已通关，暂无分位" in FFLogsService.format_results("角色", "白银乡", results, selected)
    rows.append({"encounter": {"id": 1084}, "totalKills": 1, "rankPercent": 0})
    assert FFLogsService.extract_results(data, selected)["极恩欧"].percent == 0


def test_directory_query_uses_dynamic_zone_and_handles_partial_result():
    client = FFLogsService({})
    client._post = AsyncMock(
        side_effect=[
            {
                "data": {
                    "worldData": {
                        "expansions": [
                            {
                                "zones": [
                                    {"id": 62},
                                    {
                                        "id": 444,
                                        "name": "Another Merchant's Tale",
                                        "encounters": [{"id": 9300, "name": "测试首领"}],
                                    },
                                ]
                            }
                        ]
                    }
                }
            },
            {
                "data": {
                    "characterData": {
                        "character": {
                            "z444": {"rankings": [{"encounter": {"id": 9300}, "rankPercent": 95}]}
                        }
                    }
                },
                "errors": [{"message": "internal message"}],
            },
        ]
    )
    text = asyncio.run(client.query("角色", "白银乡", "异闻"))
    assert (
        "测试首领" in text
        and "95.0" in text
        and "不完整" in text
        and "internal message" not in text
    )
    assert "zoneID: 444" in client._post.await_args.args[0]
