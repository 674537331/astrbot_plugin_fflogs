"""Exercise the full report path with FFLogs-shaped GraphQL/JSON fixtures."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock

from services import log_tools
from services.fflogs import FFLogsService
from services.log_data import LogError
from services.log_reports import parse_report

CODE = "123456789abcdefg"
URL = "https://cn.fflogs.com/reports/" + CODE
RATE = {"limitPerHour": 1000, "pointsSpentThisHour": 2, "pointsResetIn": 400}
META = {"region": {"compactName": "CN"}, "startTime": 1700000000000,
        "archiveStatus": {"isArchived": False, "isAccessible": True}}
FIGHT = {"id": 4, "encounterID": 1061, "name": "首领", "startTime": 2000, "endTime": 62000,
         "kill": False, "lastPhase": 2, "bossPercentage": 15.4, "friendlyPlayers": [1, 2]}
FIGHTS = {
    "fights": [dict(FIGHT, id=2, encounterID=0), FIGHT, dict(FIGHT, id=6, lastPhase=1, startTime=64000,
               endTime=86000, bossPercentage=3), dict(FIGHT, id=7, encounterID=2, kill=True)],
    "phases": [{"encounterID": 1061, "phases": [{"id": 2, "name": "二阶段"}]}],
    "masterData": {"actors": [
        {"id": 1, "name": "甲", "subType": "Scholar", "server": "白银乡"},
        {"id": 2, "name": "乙", "subType": "Sage"},
        {"id": 3, "name": "丙", "subType": "Scholar"},
    ]},
}
DEATH = {"id": 1, "timestamp": 10100, "ability": {"name": "全屏"}, "source": {"name": "首领"}}
TABLES = {
    "details": {"data": {"playerDetails": {"healers": [{"id": 1, "guid": 22, "name": "甲"}]}}},
    "rankings": {"data": [{"roles": {"healers": {"characters": [
        {"id": 22, "rankPercent": 0, "amount": 2300, "class": "Scholar"},
        {"id": 22, "id_2": 23, "class": "Scholar", "class_2": "Sage", "amount": 5200, "rankPercent": 90},
    ]}}}]},
    "deaths": {"data": {"entries": [DEATH]}},
    "debuffs": {"data": {"auras": [{"name": "Damage Down", "totalUses": 2, "targetID": 1}]}},
    "healing": {"data": {"entries": [{"id": 1, "total": 60000, "overheal": 15000, "absorbed": 30000}]}},
    "damage": {"data": {"entries": [{"id": 1, "total": 120000}]}},
}


def report(value, rate=RATE):
    return {"data": {"reportData": {"report": value}, "rateLimitData": rate}}


class TestReports(unittest.TestCase):
    def setUp(self):
        self.service = FFLogsService({})
        self.tools = log_tools.FFLogsTools(self.service)

    def ask(self, *payloads, **kwargs):
        self.service._post = AsyncMock(side_effect=list(payloads))
        args = {"report": URL + "?fight=4"} | kwargs
        return json.loads(asyncio.run(self.tools.run(log_tools.analyze, **args)))

    def test_url_only_parses_codes(self):
        for url in (URL + "#fight=4", URL + "?fight=4&type=damage-done", URL + "?foo=1#fight=4"):
            assert parse_report(url) == (CODE, 4)
        assert parse_report(CODE, "last") == (CODE, "last")
        assert parse_report(URL + "?fight=3", "4") == (CODE, 4)
        for url in ("https://notfflogs.com/reports/" + CODE, URL + "?fight=0", URL + "?fight=2#fight=3",
                    URL + "/x", URL.replace("cn.fflogs.com", "cn.fflogs.com@local"), URL + "?fight=x"):
            with self.assertRaises(LogError):
                parse_report(url)

    def test_no_access_or_budget_stops_before_details(self):
        for meta, expected in [
            (dict(META, archiveStatus={"isArchived": True, "isAccessible": False}), "归档"),
            (dict(META, region={"slug": "jp"}), "国服"), (None, "战报"),
        ]:
            assert expected in self.ask(report(meta))["错误"]
            self.service._post.assert_awaited_once()
        low = self.ask(report(META, dict(RATE, pointsSpentThisHour=950)))
        assert "额度" in low["错误"]
        self.service._post.assert_awaited_once()

    def test_error_masking(self):
        result = self.ask({"errors": [{"message": "This report has been archived. secret"}]})
        assert "归档" in result["错误"] and "secret" not in str(result)
        self.service._post.assert_awaited_once()

    def test_progress_uses_phase_before_hp_and_excludes_trash(self):
        result = self.ask(report(META), report(FIGHTS), mode="progress")
        assert len(result["进度"]) == 1
        boss = result["进度"][0]
        assert boss["团灭"] == boss["尝试"] == 2 and boss["通关"] == 0
        assert boss["最远"]["阶段名"] == "二阶段" and boss["最远"]["场次"] == 4
        assert boss["最后"]["场次"] == 6
        assert "masterData" not in self.service._post.await_args.args[0]
        result = self.ask(report(META), report(FIGHTS), mode="progress", report=CODE)
        assert len(result["进度"]) == 2

    def test_explicit_invalid_fight_and_missing_actor_do_not_switch_targets(self):
        for args in ({"fight": "99"}, {"player": "丙"}):
            result = self.ask(report(META), report(FIGHTS), **args)
            assert "错误" in result and self.service._post.await_count == 2

    def test_overview_keeps_zeros_and_pairs_separate(self):
        result = self.ask(report(META), report(FIGHTS), report(TABLES))
        assert self.service._post.await_count == 3
        q, variables = self.service._post.await_args.args
        assert variables == {"code": CODE} and "fightIDs: [4]" in q and "events(" not in q
        assert "playerMetric: rdps" in q and "healercombined" not in q
        assert len(result["队员"]) == 2
        first = result["队员"][0]
        assert first["rDPS分位"] == 0 and first["过量占比%"] == 20
        assert first["护盾占有效治疗%"] == 50 and first["HPS"] == 1000
        assert first["死亡次数"] == 1 and first["减益次数"]["伤害降低"] == 2
        assert result["双奶"] == [{"成员": ["甲", "乙"], "合计rDPS": 5200, "双奶分位": 90}]

    def test_unassigned_debuffs_need_evidence(self):
        data = dict(TABLES, debuffs={"data": {"auras": [{"name": "Vulnerability Up", "totalUses": 3}]}})
        result = self.ask(report(META), report(FIGHTS), report(data), report({"page": {"data": [
            {"targetID": 2, "type": "applydebuff", "ability": {"name": "Vulnerability Up"}},
            {"targetID": 2, "type": "removedebuff", "ability": {"name": "Vulnerability Up"}},
        ]}}))
        assert result["队员"][1]["减益次数"] == {"易伤": 1}
        assert "减益次数" not in result["队员"][0]

    def test_mp_is_not_assumed(self):
        data = dict(TABLES, resources={"data": {"entries": [
            {"id": 1, "resourceType": "MP", "min": 0, "end": 500},
            {"id": 2, "resourceType": "Rage", "min": 20},
        ]}})
        result = self.ask(report(META), report(FIGHTS), report(data), report({"page": {
            "data": [{"targetID": 2, "targetResources": {"mp": 150}}], "nextPageTimestamp": 10000,
        }}), mode="healing")
        assert result["队员"][0]["最低MP"] == 0 and "最低MP" not in result["队员"][1]
        assert result["队员"][1]["受击采样最低MP"] == 150 and result["警告"]

    def test_death_embedded_events_skip_fallback(self):
        death = dict(DEATH, events=[
            {"timestamp": 10200, "type": "heal", "amount": 2},
            {"timestamp": 4000, "type": "heal", "amount": 2000, "targetResources": {"hitPoints": 10}},
            {"timestamp": 3000, "type": "damage", "amount": 3000, "targetID": 2},
        ])
        result = self.ask(report(META), report(FIGHTS), report({"deaths": {"data": {"entries": [death]}}}),
                          mode="deaths", player="甲")
        assert len(result["死前8秒"]) == 1 and result["死前8秒"][0]["生命"] == 10
        assert result["死亡"][0]["致死技"] == "全屏" and result["死亡"][0]["秒"] == 8.1
        assert self.service._post.await_count == 3

    def test_death_fallback_is_limited_to_player_and_window(self):
        result = self.ask(report(META), report(FIGHTS), report(TABLES), report({
            "hurt": {"data": [{"timestamp": 10000, "type": "damage", "amount": 600}]},
            "care": {"data": []},
        }), mode="deaths")
        q = self.service._post.await_args.args[0]
        assert q.count("targetID: 1") == 2 and "startTime: 2100" in q and "endTime: 10101" in q
        assert result["死前8秒"][0]["数值"] == 600

    def test_skill_pages_alignment_food_and_recast(self):
        data = {"casts": {"data": []}, "buffs": {"data": {"auras": [
            {"name": "Well Fed", "totalUptime": 30000}]}}, "debuffs": {"data": []}}
        cast = {"type": "cast", "sourceID": 1, "abilityGameID": 188, "timestamp": 2100}
        result = self.ask(report(META), report(FIGHTS), report(data),
                          report({"page": {"data": [cast], "nextPageTimestamp": 30000}}),
                          report({"page": {"data": [dict(cast, timestamp=33000)]}}),
                          mode="skills", player="甲")
        q = self.service._post.await_args.args[0]
        assert "sourceID: 1" in q and "startTime: 30000" in q
        skill = next(item for item in result["关键技能"] if item["技能"] == "野战治疗阵")
        assert skill["施放秒"] == [0.1, 31] and skill["理论上限"] == skill["次数"] == 2
        assert result["状态汇总"][0]["覆盖率%"] == 50

    def test_missing_detail_preserves_metadata(self):
        result = self.ask(report(META), report(FIGHTS), TimeoutError(), fight="last")
        assert result["场次"] == 6 and result["警告"]

    def test_best_report_bridge(self):
        rank = {"rankPercent": 80, "report": {"code": CODE, "fightID": 4}}
        result = self.ask({"data": {"rateLimitData": RATE}}, {"data": {"characterData": {"character": {
            "r0": {"ranks": [rank]}}}}}, report(META), report(FIGHTS), report(TABLES),
            character_name="甲", server_name="白银乡", report="", duty="M1S")
        assert result["定位"]["最佳分位"] == 80 and result["场次"] == 4
