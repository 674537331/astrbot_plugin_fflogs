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
         "kill": False, "inProgress": False, "lastPhase": 2, "bossPercentage": 15.4, "friendlyPlayers": [1, 2]}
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


def savage_clear(encounter=93, **changes):
    fight = dict(FIGHT, encounterID=encounter, difficulty=101, kill=True, bossPercentage=0)
    return dict(FIGHTS, fights=[fight | changes])


def skills(**changes):
    return {"casts": {"data": []}, "buffs": {"data": []}, "debuffs": {"data": []},
            "pots": {"data": []}} | changes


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
        result = self.ask(report(FIGHTS), mode="progress", report=CODE)
        assert len(result["进度"]) == 2

    def test_progress_refreshes_and_compares_whole_fight_remaining(self):
        first = dict(FIGHT, fightPercentage=40, bossPercentage=5)
        second = dict(first, id=8, startTime=66000, endTime=95000, fightPercentage=21, bossPercentage=90)
        self.ask(report(META), report(dict(FIGHTS, fights=[first])), mode="progress")
        result = self.ask(report(dict(FIGHTS, fights=[first, second])), mode="progress")
        assert self.service._post.await_count == 1
        assert "fights {" in self.service._post.await_args.args[0]
        assert result["进度"][0]["最远"]["场次"] == 8
        clear = dict(second, id=9, kill=True, fightPercentage=None)
        updated = self.ask(report(dict(FIGHTS, fights=[first, second, clear])), mode="progress")
        assert updated["进度"][0]["最远"]["场次"] == 9

    def test_intermission_does_not_reuse_regular_phase_name(self):
        fight = dict(FIGHT, lastPhase=1, lastPhaseIsIntermission=True, lastPhaseAsAbsoluteIndex=1)
        for intermission_id in (1, 2):
            info = dict(FIGHTS, fights=[fight], phases=[{"encounterID": 1061, "phases": [
                {"id": 1, "name": "开场", "isIntermission": False},
                {"id": intermission_id, "name": "首个转场", "isIntermission": True},
            ]}])
            self.tools = log_tools.FFLogsTools(self.service)
            result = self.ask(report(META), report(info), mode="progress")
            assert "isIntermission" in self.service._post.await_args.args[0]
            assert result["进度"][0]["最远"]["阶段名"] == "首个转场"

    def test_normal_phase_after_interleaved_transitions(self):
        stages = [{"id": n, "name": name, "isIntermission": name.startswith("I")}
                  for n, name in enumerate(("P1", "I1", "P2", "I2", "P3"), 1)]
        info = dict(FIGHTS, fights=[dict(FIGHT, lastPhase=3, lastPhaseIsIntermission=False)],
                    phases=[{"encounterID": 1061, "phases": stages}])
        result = self.ask(report(META), report(info), mode="progress")
        assert result["进度"][0]["最远"]["阶段名"] == "P3"

    def test_live_reports_refresh_implicit_and_last_fight(self):
        self.ask(report(META), report(FIGHTS), report(TABLES), fight="last")
        expires = self.tools.budget.get_report_cache(CODE)["expires_at"]
        for n, selector in ((9, "last"), (10, "")):
            new = dict(FIGHT, id=n, startTime=n * 10000, endTime=n * 10000 + 5000)
            updated = dict(FIGHTS, fights=[*FIGHTS["fights"], new])
            result = self.ask(report(updated), report(TABLES), report=CODE, fight=selector)
            assert result["场次"] == n and self.service._post.await_count == 2
            assert f"fightIDs: [{n}]" in self.service._post.await_args.args[0]
            assert self.tools.budget.get_report_cache(CODE)["expires_at"] == expires

    def test_in_progress_fight_is_not_cached_as_finished_or_counted_as_wipe(self):
        live = dict(FIGHTS, fights=[dict(FIGHT, inProgress=True)])
        result = self.ask(report(META), report(live), mode="progress")
        assert result["进度"][0]["团灭"] == 0
        result = self.ask(report(live), report(TABLES))
        assert result["进行中"] and "通关" not in result and result["警告"]
        result = self.ask(report(FIGHTS), report(TABLES))
        assert not result["进行中"] and self.service._post.await_count == 2

    def test_roster_recovers_from_fight_details_only(self):
        info = dict(FIGHTS, fights=[dict(FIGHT, friendlyPlayers=None)])
        details = {"details": TABLES["details"]}
        result = self.ask(report(META), report(info), report(details), report(TABLES))
        assert [m["角色"] for m in result["队员"]] == ["甲"]
        assert "playerDetails(fightIDs: [4])" in self.service._post.await_args_list[2].args[0]
        assert "playerDetails" not in self.service._post.await_args.args[0]
        rejected = self.ask(report(details), mode="skills", player="丙")
        assert "错误" in rejected and self.service._post.await_count == 1

    def test_unknown_roster_never_assigns_zeroes_to_substitutes(self):
        info = dict(FIGHTS, fights=[dict(FIGHT, friendlyPlayers=None)])
        result = self.ask(report(META), report(info), report({"details": None}), mode="skills", player="丙")
        assert "关键技能" not in result and "队员" not in result
        assert "参战名单" in str(result["警告"]) and self.service._post.await_count == 3

    def test_fight_details_can_recover_players_without_master_data(self):
        info = dict(FIGHTS, masterData=None, fights=[dict(FIGHT, friendlyPlayers=[1])])
        details = {"details": {"data": {"playerDetails": {"healers": [
            {"id": 1, "name": "甲", "type": "Scholar"}, {"id": 3, "name": "丙", "type": "Scholar"},
        ]}}}}
        result = self.ask(report(META), report(info), report(details), report(TABLES))
        assert [(m["角色"], m["职业"]) for m in result["队员"]] == [("甲", "学者")]

    def test_explicit_invalid_fight_and_missing_actor_do_not_switch_targets(self):
        for args in ({"fight": "99"}, {"player": "丙"}):
            self.tools = log_tools.FFLogsTools(self.service)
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
        q = self.service._post.await_args.args[0]
        assert "applydebuff" in q and "limit: 5000" in q and "includeResources" not in q
        assert result["队员"][1]["减益次数"] == {"易伤": 1}
        assert "减益次数" not in result["队员"][0]

    def test_mp_is_not_assumed_and_healing_includes_hps_rank(self):
        hps_ranks = {"data": [{"roles": {"healers": {"characters": [
            {"id": 22, "rankPercent": 93.4, "amount": 18000, "class": "Scholar"},
        ]}}}]}
        data = dict(TABLES, hpsRankings=hps_ranks, resources={"data": {"entries": [
            {"id": 1, "resourceType": "MP", "min": 0, "end": 500},
            {"id": 2, "resourceType": "Rage", "min": 20},
        ]}})
        result = self.ask(report(META), report(FIGHTS), report(data), report({"page": {
            "data": [{"targetID": 2, "targetResources": {"mp": 150}}], "nextPageTimestamp": 10000,
        }}), mode="healing")
        table_q = self.service._post.await_args_list[2].args[0]
        sample_q = self.service._post.await_args_list[3].args[0]
        assert "hpsRankings: rankings(fightIDs: [4], playerMetric: hps)" in table_q
        assert "targetID: 2" in sample_q and "includeResources: true" in sample_q
        assert result["队员"][0]["HPS分位"] == 93.4
        assert result["队员"][0]["最低MP"] == 0 and "最低MP" not in result["队员"][1]
        assert result["队员"][1]["受击采样最低MP"] == 150 and result["警告"]

    def test_two_missing_healers_sample_mp_in_single_query(self):
        data = dict(TABLES, resources={"data": {"entries": []}})
        result = self.ask(report(META), report(FIGHTS), report(data), report({
            "mp0": {"data": [{"targetID": 1, "targetResources": {"mp": 2400}}]},
            "mp1": {"data": [{"targetID": 2, "targetResources": {"mp": 3100}}]},
        }), mode="healing")
        sample_q = self.service._post.await_args.args[0]
        assert "mp0:" in sample_q and "targetID: 1" in sample_q
        assert "mp1:" in sample_q and "targetID: 2" in sample_q
        assert result["队员"][0]["受击采样最低MP"] == 2400
        assert result["队员"][1]["受击采样最低MP"] == 3100

    def test_death_embedded_events_resolve_actor_and_damage_fields(self):
        death = dict(DEATH, overkill=4500, events=[
            {"timestamp": 10200, "type": "heal", "amount": 2},
            {"timestamp": 4000, "type": "heal", "amount": 2000, "sourceID": 2,
             "targetResources": {"hitPoints": 10}},
            {"timestamp": 9500, "type": "damage", "amount": 95000, "unmitigatedAmount": 120000,
             "overkill": 4500, "targetID": 1, "ability": {"name": "全屏"}},
            {"timestamp": 3000, "type": "damage", "amount": 3000, "targetID": 2},
        ])
        result = self.ask(report(META), report(FIGHTS), report({"deaths": {"data": {"entries": [death]}}}),
                          mode="deaths", player="甲")
        assert len(result["死前8秒"]) == 2
        assert result["死前8秒"][0]["生命"] == 10 and result["死前8秒"][0]["来源"] == "乙"
        assert result["死前8秒"][1]["未减伤"] == 120000 and result["死前8秒"][1]["溢出"] == 4500
        assert result["死亡"][0]["致死技"] == "全屏" and result["死亡"][0]["溢出"] == 4500
        assert self.service._post.await_count == 3

    def test_death_fallback_is_limited_to_player_and_window(self):
        result = self.ask(report(META), report(FIGHTS), report(TABLES), report({
            "hurt": {"data": [{"timestamp": 10000, "type": "damage", "amount": 600}]},
            "care": {"data": []},
        }), mode="deaths")
        q = self.service._post.await_args.args[0]
        assert q.count("targetID: 1") == 2 and "startTime: 2100" in q and "endTime: 10101" in q
        assert "includeResources: true" in q
        assert result["死前8秒"][0]["数值"] == 600

    def test_skill_pages_alignment_food_pots_statuses_and_recast(self):
        data = {
            "casts": {"data": []},
            "buffs": {"data": {"auras": [
                {"name": "怒涛之计", "guid": 1002711, "totalUptime": 15000, "totalUses": 1},
            ]}},
            "food": {"data": {"auras": [{"name": "Well Fed", "guid": 1000048, "totalUptime": 30000}]}},
            "debuffs": {"data": []},
            "pots": {"data": [{"type": "applybuff", "targetID": 1, "abilityGameID": 1000049, "timestamp": 5000}]},
        }
        cast = {"type": "cast", "sourceID": 1, "abilityGameID": 188, "timestamp": 2100}
        result = self.ask(report(META), report(FIGHTS), report(data),
                          report({"page": {"data": [cast], "nextPageTimestamp": 30000}}),
                          report({"page": {"data": [dict(cast, timestamp=33000)]}}),
                          mode="skills", player="甲")
        table_q = self.service._post.await_args_list[2].args[0]
        cast_q = self.service._post.await_args_list[4].args[0]
        assert "buffs: table(dataType: Buffs, fightIDs: [4], sourceID: 1)" in table_q
        assert "food: table(dataType: Buffs, fightIDs: [4], targetID: 1, abilityID: 1000048)" in table_q
        assert "abilityID: 1000049" in table_q
        assert "filterExpression:" in cast_q and "includeResources" not in cast_q
        assert "sourceID: 1" in cast_q and "startTime: 30000" in cast_q
        skill = next(item for item in result["关键技能"] if item["技能"] == "野战治疗阵")
        assert skill["施放秒"] == [0.1, 31] and skill["理论上限"] == skill["次数"] == 2
        pot = next(item for item in result["关键技能"] if item["技能"] == "爆发药")
        assert pot["次数"] == 1 and pot["施放秒"] == [3.0]
        statuses = {item["状态"]: item["覆盖率%"] for item in result["状态汇总"]}
        assert statuses["Well Fed"] == 50 and statuses["怒涛之计"] == 25

    def test_skill_zero_counts_reported_when_filtered_casts_empty(self):
        data = {"casts": {"data": []}, "buffs": {"data": []}, "debuffs": {"data": []}}
        result = self.ask(report(META), report(FIGHTS), report(data),
                          report({"page": {"data": []}}), mode="skills", player="甲")
        names = {item["技能"]: item["次数"] for item in result["关键技能"]}
        assert names["野战治疗阵"] == 0 and names["连环计"] == 0 and names["异想的幻光"] == 0

    def test_potion_continuation_is_independent_of_casts(self):
        pot = {"type": "applybuff", "targetID": 1, "abilityGameID": 1000049, "timestamp": 5000}
        data = skills(pots={"data": [], "nextPageTimestamp": 4000})
        result = self.ask(report(META), report(FIGHTS), report(data), report({"page": {"data": []}}),
                          report({"page": {"data": [pot]}}), mode="skills", player="甲")
        query = self.service._post.await_args.args[0]
        assert "abilityID: 1000049" in query and "targetID: 1" in query and "startTime: 4000" in query
        row = next(r for r in result["关键技能"] if r["技能"] == "爆发药")
        assert row["次数"] == 1 and row["施放秒"] == [3] and "警告" not in result

    def test_partial_potions_preserve_table_count(self):
        pot = {"type": "applybuff", "targetID": 1, "abilityGameID": 1000049, "timestamp": 5000}
        data = skills(pots={"data": [pot], "nextPageTimestamp": 30000},
                      casts={"data": [{"guid": 1000049, "total": 3}]})
        result = self.ask(report(META), report(FIGHTS), report(data), report({"page": {"data": []}}),
                          report({"page": {"data": [], "nextPageTimestamp": 40000}}),
                          mode="skills", player="甲")
        row = next(r for r in result["关键技能"] if r["技能"] == "爆发药")
        assert row["次数"] == 3 and row["施放秒"] == [3]
        assert "爆发药" in str(result["警告"]) and self.service._post.await_count == 5

    def test_technical_finishes_keep_step_counts_in_cast_order(self):
        info = dict(FIGHTS, masterData={"actors": [{"id": 1, "name": "甲", "subType": "Dancer"}]})
        ids = [16004, 16193, 16194, 16195, 16196]
        events = [{"type": "cast", "sourceID": 1, "ability": {"guid": code}, "timestamp": 3000 + n * 1000}
                  for n, code in enumerate(ids)]
        result = self.ask(report(META), report(info), report(skills()), report({"page": {"data": events[::-1]}}),
                          mode="skills", player="甲")
        assert all(str(code) in self.service._post.await_args.args[0] for code in ids)
        row = next(r for r in result["关键技能"] if r["技能"] == "技巧舞步结束")
        assert row["次数"] == 5 and row["完成步数"] == [0, 1, 2, 3, 4]
        assert row["施放秒"] == [1, 2, 3, 4, 5]

    def test_non_archived_client_auth_report_not_blocked(self):
        client_meta = dict(META, archiveStatus={"isArchived": False, "isAccessible": False})
        result = self.ask(report(client_meta), report(FIGHTS), report(TABLES))
        assert "错误" not in result and result["场次"] == 4

    def test_anonymous_url_rejected_and_regional_subdomain_accepted(self):
        for anon in ("https://cn.fflogs.com/reports/a:abc1234567890def", "a:abc1234567890def"):
            with self.assertRaises(LogError) as ctx:
                parse_report(anon)
            assert "匿名" in str(ctx.exception)
        assert parse_report("https://ja.fflogs.com/reports/" + CODE + "?fight=4") == (CODE, 4)

    def test_report_metadata_short_cache_and_upgrade(self):
        first = self.ask(report(META), report(FIGHTS), mode="progress")
        assert len(first["进度"]) == 1 and self.service._post.await_count == 2
        # Overview needs masterData, so cache upgrades FIGHTS+PLAYERS but skips INFO.
        second = self.ask(report(FIGHTS), report(TABLES), mode="overview")
        assert second["场次"] == 4 and self.service._post.await_count == 2
        # Subsequent deaths query reuses both META and FIGHTS+PLAYERS, fetching only deaths table.
        third = self.ask(report({"deaths": {"data": {"entries": []}}}), mode="deaths")
        assert third["场次"] == 4 and self.service._post.await_count == 1
        # Explicit unknown fight refreshes live fight list once.
        updated = dict(FIGHTS, fights=[*FIGHTS["fights"], dict(FIGHT, id=9, startTime=90000, endTime=120000)])
        fourth = self.ask(report(updated), report({"deaths": {"data": {"entries": []}}}),
                          mode="deaths", fight="9")
        assert fourth["场次"] == 9 and self.service._post.await_count == 2

    def test_missing_detail_preserves_metadata(self):
        result = self.ask(report(META), report(FIGHTS), TimeoutError(), fight="last")
        assert result["场次"] == 6 and result["警告"]

    def test_best_report_bridge(self):
        rank = {"rankPercent": 80, "report": {"code": CODE, "fightID": 4}}
        result = self.ask({"data": {"rateLimitData": RATE}}, {"data": {"characterData": {"character": {
            "r0": {"ranks": [rank]}}}}}, report(META), report(savage_clear()), report(TABLES),
            character_name="甲", server_name="白银乡", report="", duty="M1S")
        assert result["定位"]["最佳分位"] == 80 and result["场次"] == 4

    def test_best_report_bridge_rejects_wrong_or_unconfirmed_fight_before_tables(self):
        rank = {"rankPercent": 80, "report": {"code": CODE, "fightID": 4}}
        for info in (FIGHTS, savage_clear(104), savage_clear(difficulty=100), savage_clear(difficulty=None),
                     savage_clear(kill=False), savage_clear(kill=None), savage_clear(inProgress=True),
                     savage_clear(id=7)):
            self.tools = log_tools.FFLogsTools(self.service)
            result = self.ask(
                {"data": {"rateLimitData": RATE}},
                {"data": {"characterData": {"character": {"r0": {"ranks": [rank]}}}}},
                report(META), report(info), character_name="甲", server_name="白银乡", report="", duty="M1S",
            )
            assert result["定位"]["最佳分位"] == 80 and "未自动复盘" in result["提示"]
            assert "场次" not in result and self.service._post.await_count == 4

    def test_best_report_bridge_ignores_directory_notice_but_stops_on_incomplete_ranks(self):
        rank = {"rankPercent": 88, "report": {"code": CODE, "fightID": 4}}
        self.service._load_directory = AsyncMock()
        self.service._directory_ok = False
        # Directory fallback notice should NOT block auto-bridging when best() succeeds.
        result = self.ask(
            {"data": {"rateLimitData": RATE}},
            {"data": {"characterData": {"character": {"r0": {"ranks": [rank]}}}}},
            report(META), report(savage_clear(104)), report(TABLES),
            character_name="甲", server_name="白银乡", report="", duty="73/104",
        )
        assert result["场次"] == 4 and result["定位"]["最佳分位"] == 88
        assert any("目录" in w for w in result["警告"])
        # Partial failure during best() itself MUST still stop auto-bridging.
        self.tools = log_tools.FFLogsTools(self.service)
        stopped = self.ask(
            {"data": {"rateLimitData": RATE}},
            {"data": {"characterData": {"character": {"r0": {"ranks": [rank]}, "r1": None}}}},
            character_name="甲", server_name="白银乡", report="", duty="绝龙诗",
        )
        assert "提示" in stopped and "场次" not in stopped

