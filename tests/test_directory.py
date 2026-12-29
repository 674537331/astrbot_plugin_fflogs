import asyncio
import json
import time
from unittest.mock import AsyncMock

from services import directory
from services.fflogs import FFLogsService


def zone(zid, label, eid, name, sizes=(8,), difficulty=100):
    return {
        "id": zid,
        "name": label,
        "difficulties": [{"id": difficulty, "name": "测试", "sizes": list(sizes)}],
        "encounters": [{"id": eid, "name": name}],
    }


def sample():
    return [
        {"name": "Endwalker", "zones": [zone(408, "旧分区", 1200, "同名战斗", (4,))]},
        {
            "name": "Dawntrail",
            "zones": [
                zone(62, "轻量级", 93, "黑猫", difficulty=101),
                zone(409, "新分区", 1201, "同名战斗", (8, 24)),
                zone(410, "新零式", 1202, "新首领", difficulty=101),
            ],
        },
        {"name": "新资料片", "zones": [zone(411, "新绝境战", 1203, "新绝本")]},
    ]


def payload():
    return {"data": {"worldData": {"expansions": sample()}}}


def test_filters_keep_local_names_and_separate_identical_boss_names():
    entries = directory.build(sample())

    def ids(key):
        return [e.fight.encounter for e in directory.select(entries, key)]

    assert ids("黑猫") == ids("M1S") == [93]
    assert ids("神兵绝") == ids("UWU") == [1042, 1048, 1061, 1074]
    assert set(ids("M12S")) == {104, 105}
    assert ids("M12SP1") == [104]
    assert ids("4人") == [1200]
    assert 1201 in ids("24人") and 1201 in ids("8人")
    assert 1200 not in ids("7.x") and 1201 in ids("金曦之遗辉")
    assert 1200 in ids("6.x")
    assert 1202 in ids("零式") and 93 in ids("零式") and 89 in ids("零式")
    assert 1203 in ids("绝本") and ids("新资料片") == [1203]
    assert ids("新分区") == ids("409/1201") == ids("1201") == [1201]
    assert ids("同名战斗") == [1200, 1201]
    assert len({e.fight.name for e in directory.select(entries, "同名战斗")}) == 2
    assert "新资料片" in directory.render(entries, "")
    assert "/ff14 副本 零式 #2" in directory.render(entries, "零式")
    assert "2/3" in directory.render(entries, "零式 #2")
    assert "超出范围" in directory.render(entries, "零式 #0")
    assert "未找到" in directory.render(entries, "不存在")


def test_dynamic_rankings_and_difficulty():
    service = FFLogsService({})
    rank = {"difficulty": 101, "rankings": [{"encounter": {"id": 1202}, "rankPercent": 90}]}
    data = {"characterData": {"character": {"s410": rank}}}
    service._post = AsyncMock(side_effect=[payload(), {"data": data}, {"data": data}])

    async def run():
        for key in ("新首领", "410/1202"):
            text = await service.query("角色", "白银乡", key)
            assert "新首领" in text and "90.0" in text
            query = service._post.await_args.args[0]
            assert "zoneID: 410, difficulty: 101" in query and query.count("zoneRankings") == 1

    asyncio.run(run())
    assert service._post.await_count == 3


def test_cache_concurrency_restart_and_stale_recovery(tmp_path):
    async def run():
        service = FFLogsService({"client_secret": "private-demo"}, tmp_path)
        service._post = AsyncMock(return_value=payload())
        await asyncio.gather(*(service.list_duties() for _ in range(10)))
        service._post.assert_awaited_once_with(directory.QUERY, {})
        path = tmp_path / "fflogs-directory.json"
        raw = path.read_text(encoding="utf-8")
        assert "private-demo" not in raw
        restart = FFLogsService({}, tmp_path)
        restart._post = AsyncMock(side_effect=TimeoutError)
        assert "新首领" in await restart.list_duties("新零式")
        restart._post.assert_not_awaited()
        snapshot = json.loads(raw)
        snapshot["saved_at"] = time.time() - 21601
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        stale = FFLogsService({}, tmp_path)
        stale._post = AsyncMock(return_value={"data": payload()["data"], "errors": [{}]})
        for _ in range(2):
            reply = await stale.list_duties("新首领")
            assert "缓存" in reply and "410/1202" in reply
        stale._post.assert_awaited_once()
        stale._directory_at = 0
        stale._post = AsyncMock(return_value=payload())
        assert "缓存" not in await stale.list_duties()
        assert json.loads(path.read_text(encoding="utf-8"))["saved_at"] > snapshot["saved_at"]

    asyncio.run(run())


def test_corrupt_cache_and_unusable_directory_use_builtin(tmp_path):
    (tmp_path / "fflogs-directory.json").write_text("{", encoding="utf-8")
    service = FFLogsService({}, tmp_path)
    service._post = AsyncMock(return_value={"data": {"worldData": {"expansions": []}}})
    text = asyncio.run(service.list_duties("M12S"))
    assert "内置" in text and "73/104" in text and "73/105" in text


def test_large_expansion_batches_and_punctuation_never_queries_everything():
    service = FFLogsService({})
    zones = [zone(500 + i, "新分区", 2000 + i, f"首领{i}") for i in range(25)]
    expansions = [{"name": "新资料片", "zones": zones}]

    def response(i):
        row = {"encounter": {"id": 2000 + i}, "rankPercent": 80}
        character = {f"z{500 + i}": {"rankings": [row]}}
        return {"data": {"characterData": {"character": character}}}

    service._post = AsyncMock(side_effect=[
        {"data": {"worldData": {"expansions": expansions}}},
        response(0), response(24),
    ])
    assert "未识别" in asyncio.run(service.query("角色", "白银乡", "（）"))
    service._post.assert_not_awaited()
    result = asyncio.run(service.query("角色", "白银乡", "新资料片"))
    assert "首领0" in result and "首领24" in result
    assert [call.args[0].count("zoneRankings") for call in service._post.await_args_list] == [0, 24, 1]
