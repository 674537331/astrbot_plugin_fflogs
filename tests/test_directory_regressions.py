"""Scope, difficulty, cache and transport regressions for the FFLogs catalogue."""

import asyncio
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from services import directory, raids
from services.fflogs import FFLogsConfigurationError, FFLogsService


def zone(zid, label, difficulties=()):
    return {
        "id": zid,
        "name": label,
        "encounters": [{"id": zid + 1000, "name": f"战斗{zid}"}],
        "difficulties": [
            {"id": did, "name": name, "sizes": [4]} for did, name in difficulties
        ],
    }


def catalogue():
    return [
        {
            "name": "Dawntrail",
            "zones": [
                zone(500, "普通副本"),
                zone(501, "Another Merchant's Tale"),
                zone(502, "深读商客奇谭"),
                zone(503, "The Final Verse (Quantum)"),
            ],
        },
        {
            "name": "Endwalker",
            "zones": [
                zone(601, "Another Sil'dihn Subterrane", [(101, "Criterion Savage"), (100, "Criterion")]),
                zone(602, "Extreme"),
                zone(603, "Unreal"),
                zone(604, "Chaotic"),
                zone(605, "Ultimate", [(101, "Savage")]),
            ],
        },
    ]


def world():
    return {"data": {"worldData": {"expansions": catalogue()}}}


def character(data):
    return {"data": {"characterData": {"character": data}}}


@pytest.mark.parametrize("online", [False, True])
def test_logs_dawntrail_scope_is_independent_of_full_directory(online):
    service = FFLogsService({})
    service._post = AsyncMock(side_effect=[world() if online else TimeoutError()])
    service._fetch_character = AsyncMock(return_value=({}, False))
    for key in ("7.x", "金曦之遗辉", "Dawntrail"):
        asyncio.run(service.query("角色", "白银乡", key))
        fights = service._fetch_character.await_args.args[-1]
        assert len(fights) == (40 if online else 37)
        assert not {19, 23, 30, 32, 43, 45, 53, 59, 500, 601}.intersection(f.zone for f in fights)
        assert {f.zone for f in fights if f.group in raids.SIDE} == (
            {501, 502, 503} if online else set()
        )
    browse = directory.select(service._entries, "7.x")
    assert 59 in {e.fight.zone for e in browse}
    assert any(e.fight.zone == 500 for e in browse) == online
    asyncio.run(service.query("角色", "白银乡", "UWU"))
    assert {f.zone for f in service._fetch_character.await_args.args[-1]} == {23, 30, 43, 59}


def test_browsing_filters_do_not_spend_ranking_or_directory_points():
    service = FFLogsService({})
    service._post = AsyncMock()
    for key in ("4人", "8 人", "24人本", "48人", "其他"):
        assert "/ff14 副本" in asyncio.run(service.query("角色", "白银乡", key))
    service._post.assert_not_awaited()


@pytest.mark.parametrize(
    ("zid", "terms"),
    [
        (601, ("异闻", "criterion")),
        (602, ("极神", "极", "extreme", "EX")),
        (603, ("幻巧", "幻", "unreal")),
        (604, ("诛灭", "混沌", "chaotic")),
        (605, ("绝本", "绝", "ultimate")),
    ],
)
def test_category_aliases_across_expansions(zid, terms):
    entries = directory.build(catalogue())
    expected = directory.select(entries, terms[0])
    assert zid in {e.fight.zone for e in expected}
    assert all(directory.select(entries, key) == expected for key in terms)
    assert {e.fight.zone for e in directory.select(entries, "零式")}.isdisjoint({601, 605})


def test_criterion_uses_regular_difficulty_and_rejects_savage_scores():
    service = FFLogsService({})
    rank = {"encounter": {"id": 1601}, "difficulty": 100, "rankPercent": 81}
    rows = [rank, dict(rank, difficulty=101, rankPercent=99)]
    service._post = AsyncMock(side_effect=[world(), character({"z601_d100": {"rankings": rows}})])
    reply = asyncio.run(service.query("角色", "白银乡", "601/1601"))
    query = service._post.await_args.args[0]
    assert "zoneID: 601, difficulty: 100" in query and "difficulty: 101" not in query
    assert "81.0" in reply and "99.0" not in reply


@pytest.mark.parametrize("initial", [{}, {"z500": {"rankings": []}}])
@pytest.mark.parametrize(
    "failure",
    [
        {"errors": [{"message": "bad batch"}]},
        character(None),
        httpx.ReadTimeout("timeout"),
        httpx.HTTPStatusError("rate limit", request=httpx.Request("POST", "https://example.org"),
                              response=httpx.Response(429)),
        TimeoutError(),
    ],
)
def test_partial_batches_keep_success_even_when_empty(initial, failure):
    fights = [raids.Fight(str(i), i, i, "示例") for i in range(500, 525)]
    service = FFLogsService({})
    service._post = AsyncMock(side_effect=[character(initial), failure])
    assert asyncio.run(service._fetch_character("角色", "白银乡", fights)) == (initial, True)


def test_first_transport_failure_is_not_a_missing_character():
    service = FFLogsService({})
    service._post = AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
    with pytest.raises(httpx.ReadTimeout):
        asyncio.run(service._fetch_character("角色", "白银乡", raids.FIGHTS))


def test_missing_credentials_allow_browsing_and_immediate_reconfiguration():
    service = FFLogsService({})
    assert "内置" in asyncio.run(service.list_duties("M1S"))
    with pytest.raises(FFLogsConfigurationError, match="Client ID"):
        asyncio.run(service.query("角色", "白银乡", "战斗500"))
    service._post = AsyncMock(return_value=world())
    assert "战斗500" in asyncio.run(service.list_duties("500/1500"))


@pytest.mark.parametrize(("offset", "valid"), [(True, False), (30, True), (3600, False)])
def test_clock_skew_and_boolean_timestamps(tmp_path, offset, valid):
    stamp = True if offset is True else time.time() + offset
    snapshot = {"schema": 1, "saved_at": stamp, "expansions": catalogue()}
    (tmp_path / "fflogs-directory.json").write_text(json.dumps(snapshot), encoding="utf-8")
    service = FFLogsService({}, tmp_path)
    service._post = AsyncMock(side_effect=TimeoutError())
    text = asyncio.run(service.list_duties("500/1500"))
    assert ("战斗500" in text) == valid
    assert service._post.await_count == int(not valid)


def test_sort_numeric_versions_and_show_disambiguator_once():
    entries = directory.build([
        {"name": "9.x", "zones": [zone(800, "甲")]},
        {"name": "10.x", "zones": [dict(zone(801, "乙"), encounters=zone(800, "甲")["encounters"])]},
    ])
    overview = directory.render(entries, "")
    assert overview.index("10.x") < overview.index("9.x")
    assert directory.render(entries, "战斗800").count("801/1800") == 1
