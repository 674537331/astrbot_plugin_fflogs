import asyncio
from email.utils import formatdate
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from services import directory, fflogs, raids
from services.fflogs import FFLogsService, RateLimited, zone_rankings


def character(data):
    return {"data": {"characterData": {"character": data}}}


def row(eid, percent, kills, median=None, job="Dancer"):
    return {
        "encounter": {"id": eid},
        "rankPercent": percent,
        "totalKills": kills,
        "medianPercent": median,
        "spec": job,
    }


def run_query(service, duty="绝神兵", server="白银乡"):
    return asyncio.run(service.query("希儿", server, duty))


@pytest.mark.parametrize(
    ("alias", "pairs"),
    [
        ("UCOB", [(19, 1039), (30, 1047), (43, 1060), (59, 1073)]),
        ("绝神兵", [(23, 1042), (30, 1048), (43, 1061), (59, 1074)]),
        ("TEA", [(32, 1050), (43, 1062), (59, 1075)]),
        ("DSR", [(45, 1065), (59, 1076)]),
        ("TOP", [(53, 1068), (59, 1077)]),
        ("FRU", [(65, 1079)]),
        ("DMU", [(76, 1085)]),
    ],
)
def test_ultimate_partitions_and_versions(alias, pairs):
    fights = raids.select_fights(raids.FIGHTS, alias)
    assert [(f.zone, f.encounter) for f in fights] == pairs
    query = FFLogsService.build_zone_rankings_query(zone_rankings(fights))
    assert query.count("partition: -1") == len(pairs)
    versions = [directory.version(directory.fallback(f).expansion) for f in fights]
    assert versions == list(range(8 - len(pairs), 8))


def test_partitions_are_limited_to_ultimates_even_in_mixed_queries():
    query = FFLogsService.build_zone_rankings_query()
    assert query.count("zoneID: 43, partition: -1") == 1
    assert query.count("partition: -1") == len(raids.ULT_VERSIONS)
    assert "zoneRankings(zoneID: 73, difficulty: 101)" in query
    assert "zoneRankings(zoneID: 72)" in query
    assert "timeframe" not in query and "metric:" not in query


def test_uwu_single_query_without_dawntrail_kills():
    service = FFLogsService({})
    data = {
        "u_3x": {"rankings": [row(1061, 98.6, 12, 90), row(1062, 99, 90)]},
        "u_shb_legacy": {"rankings": [row(1048, 91.3, 5, 76, "Monk")]},
        "u_sb_uwu": {"rankings": [row(1042, None, 1)]},
        "u_7x_legacy": {"rankings": [row(1074, None, 0)]},
    }
    service._post = AsyncMock(return_value=character(data))
    text = run_query(service)
    service._post.assert_awaited_once()
    query, variables = service._post.await_args.args
    assert query.count("partition: -1") == 4
    assert variables == {"name": "希儿", "server": "白银乡", "region": "CN"}
    assert "历史最佳：98.6（舞者）" in text
    assert "7.x" not in text and "99.0" not in text and "通关 90 次" not in text
    assert text.index("6.x") < text.index("5.x") < text.index("4.x")
    assert "中位分位 90.0 · 通关 12 次" in text
    assert "91.3（武僧）" in text and "中位分位 76.0 · 通关 5 次" in text
    assert "已通关，暂无分位" in text and "通关 1 次" in text


def test_only_endwalker_and_no_kills_and_one_failed_zone():
    service = FFLogsService({})
    old = {"rankings": [row(1061, 0, 2, 0)]}
    service._post = AsyncMock(side_effect=[
        character({"u_3x": old}),
        character({"u_3x": {"rankings": []}}),
        character({"u_3x": old, "u_7x_legacy": None}),
    ])
    text = run_query(service)
    assert "6.x 晓月之终途" in text and "中位分位 0.0" in text
    assert "历史最佳：0.0" in text and "7.x" not in text
    assert "暂无记录" in run_query(service)
    partial = run_query(service)
    assert "已查最佳" in partial and "不完整" in partial and "历史最佳" not in partial


def test_summary_does_not_sum_counts_or_expose_lower_legacy_percentiles():
    service = FFLogsService({})
    data = {
        "u_sb_uwu": {"rankings": [row(1042, 76, 32, 35)]},
        "u_3x": {"rankings": [row(1061, 98.6, 4, 80)]},
        "u_7x_legacy": {"rankings": [row(1074, 89, 1, 34)]},
    }
    service._load_directory = AsyncMock()
    service._directory_ok = True
    service._post = AsyncMock(return_value=character(data))
    for key in ("", "绝本"):
        text = run_query(service, key)
        assert "98.6" in text and text.count("绝神兵") == 1
        assert "中位" not in text and "通关" not in text and "76.0" not in text
        assert "另有" not in text and "暂无记录" not in text


@pytest.mark.parametrize("duty", ["", "7.x", "极神"])
def test_summary_only_lists_groups_with_records(duty):
    service = FFLogsService({})
    service._load_directory = AsyncMock()
    service._directory_ok = True
    service._post = AsyncMock(return_value=character({
        "z72": {"rankings": [row(1084, 0, 1)]},
        "z66": {"rankings": [row(2061, None, 0)]},
        "s73": {"rankings": []},
    }))
    text = run_query(service, duty)
    assert text.count("【") == 1 and "【7.x 极神】" in text
    assert "极恩欧" in text and "0.0" in text
    assert "暂无记录" not in text and "另有" not in text


@pytest.mark.parametrize("duty", ["", "7.x", "零式", "绝神兵", "M12S"])
def test_no_empty_headings_and_failed_query_is_not_a_missing_record(duty):
    service = FFLogsService({})
    service._load_directory = AsyncMock()
    service._directory_ok = True
    service._fetch_character = AsyncMock(side_effect=[({}, False), ({}, True)])
    empty = run_query(service, duty)
    assert empty.count("暂无记录") == 1 and "【" not in empty and "另有" not in empty
    failed = run_query(service, duty)
    assert "不完整" in failed and "暂无记录" not in failed and "【" not in failed


@pytest.mark.parametrize(("eid", "phase"), [(104, "门神"), (105, "本体")])
def test_m12s_hides_the_phase_without_a_record(eid, phase):
    service = FFLogsService({})
    service._post = AsyncMock(return_value=character({
        "s73": {"difficulty": 101, "rankings": [row(eid, 85, 3)]},
    }))
    text = run_query(service, "M12S")
    assert text.count("【") == 1 and f"【M12S {phase}】" in text
    assert "通关 3 次" in text and "暂无记录" not in text


def test_m12s_summary_fields_stay_with_their_phase_and_best_row():
    service = FFLogsService({})
    data = {"s73": {"difficulty": 101, "rankings": [
        row(104, 96.5, 21, 88.3), row(105, 98.2, 16, 91.7), row(105, 11.1, 2, 10.2),
    ]}}
    service._post = AsyncMock(return_value=character(data))
    text = run_query(service, "M12S")
    service._post.assert_awaited_once()
    assert "partition" not in service._post.await_args.args[0]
    door, final = text.split("【M12S 本体】")
    assert "门神" in door and "88.3 · 通关 21 次" in door
    assert "91.7 · 通关 16 次" in final and "10.2" not in final
    assert "中位" not in run_query(service, "零式")


def test_invalid_optional_fields_do_not_discard_valid_ranking():
    service = FFLogsService({})
    data = {"z72": {"rankings": [row(1084, 81, "bad", "NaN")]}}
    service._post = AsyncMock(return_value=character(data))
    text = run_query(service, "极恩欧")
    assert "81.0" in text and "通关" not in text and "中位" not in text


def test_dynamic_summary_omits_empty_groups_and_preserves_failure_warning():
    zones = [
        {"id": i, "name": f"分区{i}", "encounters": [{"id": i, "name": f"战斗{i}"}]}
        for i in range(700, 708)
    ]
    world = {"data": {"worldData": {"expansions": [{"name": "新资料片", "zones": zones}]}}}
    empty = {f"z{i}": {"rankings": []} for i in range(700, 708)}
    partial = {**empty, "z700": {"rankings": [row(700, None, 2)]}, "z701": None}
    service = FFLogsService({})
    service._post = AsyncMock(side_effect=[world, character(empty), character(partial)])
    text = run_query(service, "新资料片")
    assert text.count("暂无记录") == 1 and "另有" not in text
    text = run_query(service, "新资料片")
    assert "已通关，暂无分位" in text and text.count("【") == 1
    assert "暂无记录" not in text and "另有" not in text
    assert "不完整" in text and "分区707" not in text


def test_old_data_center_and_post_lookup_world_correction():
    service = FFLogsService({})
    service._post = AsyncMock(return_value=character(None))
    for server in ("莫古力", "猫小胖", "豆豆柴", "陆行鸟"):
        assert "具体服务器" in run_query(service, "", server)
    service._post.assert_not_awaited()
    assert "是否想查「白银乡」" in run_query(service, "UWU", "白银香")
    assert "是否想查" not in run_query(service, "UWU", "白银乡")
    service._post.return_value = character({"u_3x": {"rankings": [row(1061, 85, 2)]}})
    assert "85.0" in run_query(service, "UWU", "新服")
    assert service._post.await_args.args[1]["server"] == "新服"


def transport(monkeypatch, sequence):
    service = FFLogsService({"client_id": "demo", "client_secret": "demo"})
    calls = []
    now = [100.0]
    responses = iter(sequence)
    waits = []

    async def respond(request):
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "demo"})
        calls.append(request)
        status, delay = next(responses)
        headers = {"Retry-After": delay} if delay is not None else {}
        return httpx.Response(status, headers=headers, json=character({}))

    async def sleep(delay):
        waits.append(delay)
        now[0] += delay

    monkeypatch.setattr(
        fflogs, "create_http_client",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(fflogs, "time", SimpleNamespace(time=lambda: 1700000000, monotonic=lambda: now[0]))
    monkeypatch.setattr(
        fflogs, "asyncio", SimpleNamespace(sleep=sleep, TimeoutError=asyncio.TimeoutError)
    )
    return service, calls, waits, now


@pytest.mark.parametrize(
    ("header", "expected"),
    [(None, 1.5), ("invalid", 1.5), ("0", 0), ("3", 3), (formatdate(1700000002, usegmt=True), 2)],
)
def test_bounded_retry_after(monkeypatch, header, expected):
    service, calls, waits, _ = transport(monkeypatch, [(429, header), (200, None)])
    assert asyncio.run(service._post("q", {})) == character({})
    assert len(calls) == 2 and waits == [expected]


@pytest.mark.parametrize("statuses", [[429, 401, 200], [401, 429, 200]])
def test_401_and_429_retries_are_independent(monkeypatch, statuses):
    service, calls, waits, _ = transport(monkeypatch, [(s, "1") for s in statuses])
    assert asyncio.run(service._post("q", {})) == character({})
    assert len(calls) == 3 and waits == [1]


def test_repeated_rate_limit_stops_after_one_retry(monkeypatch):
    service, calls, waits, _ = transport(monkeypatch, [(429, "1"), (429, "1")])
    with pytest.raises(RateLimited):
        asyncio.run(service._post("q", {}))
    assert len(calls) == 2 and waits == [1]


@pytest.mark.parametrize("seconds", [4, 60])
def test_shared_cooldown_without_sleep_and_automatic_recovery(monkeypatch, seconds):
    service, calls, waits, now = transport(monkeypatch, [(429, str(seconds)), (200, None)])
    assert "请求过于频繁" in run_query(service)
    assert "请求过于频繁" in run_query(service, "M1S")
    assert len(calls) == 1 and not waits
    now[0] += seconds
    assert "暂无记录" in run_query(service, "M1S")
    assert len(calls) == 2


def test_limit_on_later_batch_keeps_results(monkeypatch):
    service, calls, waits, _ = transport(monkeypatch, [(200, None), (429, "60")])
    fights = [raids.Fight(str(i), i, i, "测试") for i in range(800, 825)]
    assert asyncio.run(service._fetch_character("角色", "白银乡", fights)) == ({}, True)
    assert len(calls) == 2 and not waits


@pytest.mark.parametrize("header", ["2147483647", "9999999999", formatdate(1700086400, usegmt=True)])
def test_excessive_retry_after_expires_in_one_hour(monkeypatch, header):
    service, calls, waits, now = transport(monkeypatch, [(429, header), (200, None)])
    assert "3600 秒" in run_query(service)
    now[0] += 3599
    assert "请求过于频繁" in run_query(service)
    assert not waits and len(calls) == 1
    now[0] += 1
    assert "暂无记录" in run_query(service)
    assert len(calls) == 2


def test_fresh_directory_can_reject_unknown_duty_during_cooldown(monkeypatch):
    service, calls, waits, now = transport(monkeypatch, [(429, "60")])
    service._directory_ok = True
    service._directory_at = now[0] + 120
    assert "请求过于频繁" in run_query(service)
    assert "未识别副本" in run_query(service, "无此副本")
    assert "请求过于频繁" in run_query(service, "M1S")
    service._directory_ok = False
    assert "请求过于频繁" in run_query(service, "无此副本")
    assert len(calls) == 1 and not waits


@pytest.mark.parametrize("extension", [0.05, 2.0, 2.01])
def test_shared_deadline_moves_while_waiting(monkeypatch, extension):
    service, calls, waits, now = transport(monkeypatch, [(429, "1"), (200, None)])
    sleep = fflogs.asyncio.sleep

    async def concurrent_wait(delay):
        await sleep(delay)
        if len(waits) == 1:
            # A second in-flight request has received a later Retry-After.
            service._cooldown_until = now[0] + extension

    monkeypatch.setattr(fflogs.asyncio, "sleep", concurrent_wait)
    if extension <= 2:
        assert asyncio.run(service._post("q", {})) == character({})
        assert waits == pytest.approx([1, extension])
        assert len(calls) == 2
    else:
        with pytest.raises(RateLimited):
            asyncio.run(service._post("q", {}))
        assert waits == [1] and len(calls) == 1
