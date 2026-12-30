"""Exercise the full report path with FFLogs-shaped GraphQL/JSON fixtures."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock

from services import log_tables, log_tools
from services.fflogs import FFLogsService
from services.log_data import LogError, compact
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
    return {"casts": {"data": []}, "buffs": {"data": []}, "enemyDebuffs": {"data": []},
            "food": {"data": []}, "castPage": {"data": []},
            "pots": {"data": []}} | changes


class TestReports(unittest.TestCase):
    def setUp(self):
        self.service = FFLogsService({})
        self.tools = log_tools.FFLogsTools(self.service)

    def ask(self, *payloads, **kwargs):
        self.service._post = AsyncMock(side_effect=list(payloads))
        args = {"report": URL + "?fight=4"} | kwargs
        result = json.loads(asyncio.run(self.tools.run(log_tools.analyze, **args)))
        for key, value in result.items():
            if isinstance(value, dict) and "列" in value:
                result[key] = [dict(zip(value["列"], r, strict=True)) for r in value["行"]]
        return result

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
        result = self.ask(report(META | FIGHTS), mode="progress")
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
        self.ask(report(META | dict(FIGHTS, fights=[first])), mode="progress")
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
            result = self.ask(report(META | info), mode="progress")
            assert "isIntermission" in self.service._post.await_args.args[0]
            assert result["进度"][0]["最远"]["阶段名"] == "首个转场"

    def test_normal_phase_after_interleaved_transitions(self):
        stages = [{"id": n, "name": name, "isIntermission": name.startswith("I")}
                  for n, name in enumerate(("P1", "I1", "P2", "I2", "P3"), 1)]
        info = dict(FIGHTS, fights=[dict(FIGHT, lastPhase=3, lastPhaseIsIntermission=False)],
                    phases=[{"encounterID": 1061, "phases": stages}])
        result = self.ask(report(META | info), mode="progress")
        assert result["进度"][0]["最远"]["阶段名"] == "P3"

    def test_live_reports_refresh_implicit_and_last_fight(self):
        self.ask(report(META | FIGHTS), report(TABLES), fight="last")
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
        result = self.ask(report(META | live), mode="progress")
        assert result["进度"][0]["团灭"] == 0
        result = self.ask(report(live), report(TABLES))
        assert result["进行中"] and "通关" not in result and result["警告"]
        result = self.ask(report(FIGHTS), report(TABLES))
        assert "进行中" not in result and self.service._post.await_count == 2

    def test_roster_recovers_from_fight_details_only(self):
        info = dict(FIGHTS, fights=[dict(FIGHT, friendlyPlayers=None)])
        details = {"details": TABLES["details"]}
        result = self.ask(report(META | info), report(details), report(TABLES))
        assert [m["角色"] for m in result["队员"]] == ["甲"]
        assert "playerDetails(fightIDs: [4])" in self.service._post.await_args_list[1].args[0]
        assert "playerDetails" not in self.service._post.await_args.args[0]
        rejected = self.ask(mode="skills", player="丙")
        assert "错误" in rejected and self.service._post.await_count == 0

    def test_unknown_roster_never_assigns_zeroes_to_substitutes(self):
        info = dict(FIGHTS, fights=[dict(FIGHT, friendlyPlayers=None)])
        result = self.ask(report(META | info), report({"details": None}), mode="skills", player="丙")
        assert "关键技能" not in result and "队员" not in result
        assert "参战名单" in str(result["警告"]) and self.service._post.await_count == 2

    def test_fight_details_can_recover_players_without_master_data(self):
        info = dict(FIGHTS, masterData=None, fights=[dict(FIGHT, friendlyPlayers=[1])])
        details = {"details": {"data": {"playerDetails": {"healers": [
            {"id": 1, "name": "甲", "type": "Scholar"}, {"id": 3, "name": "丙", "type": "Scholar"},
        ]}}}}
        result = self.ask(report(META | info), report(details), report(TABLES))
        assert [(m["角色"], m["职业"]) for m in result["队员"]] == [("甲", "学者")]

    def test_explicit_invalid_fight_and_missing_actor_do_not_switch_targets(self):
        for args in ({"fight": "99"}, {"player": "丙"}):
            self.tools = log_tools.FFLogsTools(self.service)
            result = self.ask(report(META | FIGHTS), **args)
            assert "错误" in result and self.service._post.await_count == 1

    def test_overview_keeps_zeros_and_pairs_separate(self):
        result = self.ask(report(META | savage_clear()), report(TABLES))
        assert self.service._post.await_count == 2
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
        result = self.ask(report(META | FIGHTS), report(data), report({"page": {"data": [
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
        result = self.ask(report(META | savage_clear()), report(data), report({"page": {
            "data": [{"targetID": 2, "targetResources": {"mp": 150}}], "nextPageTimestamp": 10000,
        }}), mode="healing")
        table_q = self.service._post.await_args_list[1].args[0]
        sample_q = self.service._post.await_args_list[2].args[0]
        assert "hpsRankings: rankings(fightIDs: [4], playerMetric: hps)" in table_q
        assert "targetID: 2" in sample_q and "includeResources: true" in sample_q
        assert result["队员"][0]["HPS分位"] == 93.4
        assert result["队员"][0]["最低MP"] == 0 and "最低MP" not in result["队员"][1]
        assert result["队员"][1]["受击采样最低MP"] == 150 and result["警告"]

    def test_two_missing_healers_sample_mp_in_single_query(self):
        data = dict(TABLES, resources={"data": {"entries": []}})
        result = self.ask(report(META | FIGHTS), report(data), report({
            "mp0": {"data": [{"targetID": 1, "targetResources": {"mp": 2400}}]},
            "mp1": {"data": [{"targetID": 2, "targetResources": {"mp": 3100}}]},
        }), mode="healing")
        sample_q = self.service._post.await_args.args[0]
        assert "mp0:" in sample_q and "targetID: 1" in sample_q
        assert "mp1:" in sample_q and "targetID: 2" in sample_q
        assert result["队员"][0]["受击采样最低MP"] == 2400
        assert result["队员"][1]["受击采样最低MP"] == 3100
        assert "受击采样" in result["蓝量提示"]

    def test_selected_healer_samples_only_own_mp_and_requires_a_value(self):
        data = dict(TABLES, resources={"data": []})
        page = {"page": {"data": [{"targetID": 2, "targetResources": {"hitPoints": 100}}]}}
        result = self.ask(report(META | FIGHTS), report(data), report(page), mode="healing", player="乙")
        query = self.service._post.await_args.args[0]
        assert "targetID: 2" in query and "targetID: 1" not in query
        assert "蓝量提示" not in result and "警告" not in result

    def test_selected_non_healer_never_samples_other_players_mp(self):
        info = dict(FIGHTS, masterData={"actors": [
            FIGHTS["masterData"]["actors"][0], {"id": 2, "name": "乙", "subType": "Paladin"},
        ]})
        data = dict(TABLES, resources={"data": []})
        result = self.ask(report(META | info), report(data), mode="overview,healing", player="乙")
        assert self.service._post.await_count == 2
        assert result["队员"][0]["职能"] == "T" and "蓝量提示" not in result

    def test_death_embedded_events_resolve_actor_and_damage_fields(self):
        death = dict(DEATH, overkill=4500, events=[
            {"timestamp": 10200, "type": "heal", "amount": 2},
            {"timestamp": 4000, "type": "heal", "amount": 2000, "sourceID": 2,
             "targetResources": {"hitPoints": 10}},
            {"timestamp": 9500, "type": "damage", "amount": 95000, "unmitigatedAmount": 120000,
             "overkill": 4500, "targetID": 1, "ability": {"name": "全屏"}},
            {"timestamp": 3000, "type": "damage", "amount": 3000, "targetID": 2},
        ])
        result = self.ask(report(META | FIGHTS), report({"deaths": {"data": {"entries": [death]}}}),
                          mode="deaths", player="甲")
        assert len(result["死前8秒"]) == 2
        assert result["死前8秒"][0]["生命"] == 10 and result["死前8秒"][0]["来源"] == "乙"
        assert result["死前8秒"][1]["未减伤"] == 120000 and result["死前8秒"][1]["溢出"] == 4500
        assert result["首死摘要"]["末击估算减伤%"] == 17.1
        assert result["死亡"][0]["致死技"] == "全屏" and result["死亡"][0]["溢出"] == 4500
        assert self.service._post.await_count == 2

    def test_death_fallback_is_limited_to_player_and_window(self):
        result = self.ask(report(META | FIGHTS), report(TABLES), report({
            "hurt": {"data": [{"timestamp": 10000, "type": "damage", "amount": 600}]},
            "care": {"data": []},
        }), mode="deaths")
        q = self.service._post.await_args.args[0]
        assert q.count("targetID: 1") == 2 and "startTime: 2100" in q and "endTime: 10101" in q
        assert "includeResources: true" in q
        assert result["死前8秒"][0]["数值"] == 600

    def test_sparse_fatal_damage_needs_unambiguous_shield_and_confirmed_cause(self):
        hit = {"type": "damage", "timestamp": 10100, "abilityName": "全屏", "amount": 8000, "unmitigatedAmount": 10000}
        shield = {"type": "absorb", "timestamp": 10100, "amount": 1000}

        def estimate(*events):
            history = log_tables.death_history(events, 1, 10100, 2000)
            return log_tables.death_summary(history, "全屏").get("末击估算减伤%")

        assert estimate(hit) == 20
        assert estimate(dict(hit, absorbed=500)) == 15
        assert estimate(dict(shield, timestamp=9900), hit) == 20
        assert estimate(shield, hit) is None
        assert estimate(hit, dict(shield, type="absorbed")) is None
        assert estimate(dict(hit, amount=None)) is None
        assert estimate(dict(hit, abilityName="其他攻击")) is None
        assert estimate(dict(hit, type="calculateddamage")) is None
        assert estimate(dict(hit, amount=11000)) is None

    def test_death_missing_resources_do_not_hide_constant_hp_or_flatten_changed_hp(self):
        heal = {"type": "heal", "timestamp": 9100, "targetResources": {"maxHitPoints": 100000}}
        shield = {"type": "absorbed", "timestamp": 9200, "amount": 200}
        for last_max in (100000, 120000):
            self.tools = log_tools.FFLogsTools(self.service)
            hit = {"type": "damage", "timestamp": 10100, "targetResources": {"maxHitPoints": last_max}}
            death = dict(DEATH, events=[heal, shield, hit])
            result = self.ask(report(META | FIGHTS), report({"deaths": {"data": [death]}}), mode="deaths")
            if last_max == 100000:
                assert result["首死摘要"]["最大生命"] == 100000
                assert all("最大生命" not in row for row in result["死前8秒"])
            else:
                assert "最大生命" not in result["首死摘要"]
                assert [r.get("最大生命") for r in result["死前8秒"]] == [100000, None, 120000]

    def test_sparse_hit_recovers_overkill_from_death_table(self):
        hit = {"type": "damage", "timestamp": 10100, "abilityName": "全屏",
               "amount": 7500, "unmitigatedAmount": 10000}
        death = dict(DEATH, events=[hit], overkill=500)
        result = self.ask(report(META | FIGHTS), report({"deaths": {"data": [death]}}), mode="deaths")
        assert result["首死摘要"]["末击估算减伤%"] == 20
        assert "最大生命" not in result["首死摘要"]

    def test_packetless_snapshot_matches_forward_and_respects_packet_identity(self):
        hit = {"type": "damage", "sourceID": 8, "targetID": 1, "amount": 8000, "abilityGameID": 3}
        snap = dict(hit, type="calculateddamage", timestamp=9400, unmitigatedAmount=10000)
        earlier, later = dict(hit, timestamp=9399), dict(hit, timestamp=10100)
        rows = log_tables.death_history([earlier, snap, later], 1, 10100, 2000)
        assert [r["未减伤"] for r in rows] == [None, 10000]
        rows = log_tables.death_history([dict(snap, packetID=4), dict(hit, timestamp=9400),
                                         dict(later, packetID=4)], 1, 10100, 2000)
        assert [r["未减伤"] for r in rows] == [None, 10000]

    def test_pre_pull_potion_clock_rounds_magnitude_and_omits_negative_zero(self):
        pot = {"type": "applybuff", "targetID": 1, "abilityGameID": 1000049, "timestamp": 200}
        result = self.ask(report(META | FIGHTS), report(skills(pots={"data": [pot]})), skill="爆发药")
        assert result["关键技能"][0]["施放时间"] == ["-0:02"]
        assert compact({"施放秒": [-60.5, -2.6, -1.5, -0.49, 0, 59.5]})["施放时间"] == [
            "-1:01", "-0:03", "-0:02", "0:00", "0:00", "1:00",
        ]

    def test_skill_pages_alignment_food_pots_statuses_and_recast(self):
        data = {
            "casts": {"data": []},
            "buffs": {"data": {"auras": [
                {"name": "怒涛之计", "guid": 1002711, "totalUptime": 15000, "totalUses": 1},
            ]}},
            "food": {"data": {"auras": [{"name": "Well Fed", "guid": 1000048, "totalUptime": 30000}]}},
            "enemyDebuffs": {"data": []},
            "pots": {"data": [{"type": "applybuff", "targetID": 1, "abilityGameID": 1000049, "timestamp": 5000}]},
        }
        cast = {"type": "cast", "sourceID": 1, "abilityGameID": 188, "timestamp": 2100}
        result = self.ask(report(META | FIGHTS), report(dict(data, castPage={"data": [cast], "nextPageTimestamp": 30000})),
                          report({"page": {"data": [dict(cast, timestamp=33000)]}}),
                          mode="skills", player="甲")
        table_q = self.service._post.await_args_list[1].args[0]
        cast_q = self.service._post.await_args_list[2].args[0]
        assert "buffs: table(dataType: Buffs, fightIDs: [4], sourceID: 1)" in table_q
        assert "food: table(dataType: Buffs, fightIDs: [4], targetID: 1, abilityID: 1000048)" in table_q
        assert "abilityID: 1000049" in table_q
        assert "filterExpression:" in cast_q and "includeResources" not in cast_q
        assert "sourceID: 1" in cast_q and "startTime: 30000" in cast_q
        skill = next(item for item in result["关键技能"] if item["技能"] == "野战治疗阵")
        assert skill["施放时间"] == ["0:00", "0:31"] and skill["理论上限"] == skill["次数"] == 2
        pot = next(item for item in result["关键技能"] if item["技能"] == "爆发药")
        assert pot["次数"] == 1 and pot["施放时间"] == ["0:03"]
        statuses = {item["状态"]: item["覆盖率%"] for item in result["状态汇总"]}
        assert statuses["Well Fed"] == 50 and statuses["怒涛之计"] == 25

    def test_skill_zero_counts_reported_when_filtered_casts_empty(self):
        result = self.ask(report(META | FIGHTS), report(skills()), mode="skills", player="甲")
        names = {item["技能"]: item["次数"] for item in result["关键技能"]}
        assert names["野战治疗阵"] == 0 and names["连环计"] == 0 and names["异想的幻光"] == 0

    def test_potion_continuation_is_independent_of_casts(self):
        pot = {"type": "applybuff", "targetID": 1, "abilityGameID": 1000049, "timestamp": 5000}
        data = skills(pots={"data": [], "nextPageTimestamp": 4000})
        result = self.ask(report(META | FIGHTS), report(data),
                          report({"page": {"data": [pot]}}), mode="skills", player="甲")
        query = self.service._post.await_args.args[0]
        assert "abilityID: 1000049" in query and "targetID: 1" in query and "startTime: 4000" in query
        row = next(r for r in result["关键技能"] if r["技能"] == "爆发药")
        assert row["次数"] == 1 and row["施放时间"] == ["0:03"] and "警告" not in result

    def test_partial_potions_preserve_table_count(self):
        pot = {"type": "applybuff", "targetID": 1, "abilityGameID": 1000049, "timestamp": 5000}
        data = skills(pots={"data": [pot], "nextPageTimestamp": 30000},
                      casts={"data": [{"guid": 1000049, "total": 3}]})
        result = self.ask(report(META | FIGHTS), report(data),
                          report({"page": {"data": [], "nextPageTimestamp": 40000}}),
                          mode="skills", player="甲")
        row = next(r for r in result["关键技能"] if r["技能"] == "爆发药")
        assert row["次数"] == 3 and row["施放时间"] == ["0:03"]
        assert "爆发药" in str(result["警告"]) and self.service._post.await_count == 3

    def test_technical_finishes_keep_step_counts_in_cast_order(self):
        info = dict(FIGHTS, masterData={"actors": [{"id": 1, "name": "甲", "subType": "Dancer"}]})
        ids = [16004, 16193, 16194, 16195, 16196]
        events = [{"type": "cast", "sourceID": 1, "ability": {"guid": code}, "timestamp": 3000 + n * 1000}
                  for n, code in enumerate(ids)]
        result = self.ask(report(META | info), report(skills(castPage={"data": events[::-1]})),
                          mode="skills", player="甲")
        assert all(str(code) in self.service._post.await_args.args[0] for code in ids)
        row = next(r for r in result["关键技能"] if r["技能"] == "技巧舞步结束")
        assert row["次数"] == 5 and row["完成步数"] == [0, 1, 2, 3, 4]
        assert row["施放时间"] == ["0:01", "0:02", "0:03", "0:04", "0:05"]

    def test_non_archived_client_auth_report_not_blocked(self):
        client_meta = dict(META, archiveStatus={"isArchived": False, "isAccessible": False})
        result = self.ask(report(client_meta | FIGHTS), report(TABLES))
        assert "错误" not in result and result["场次"] == 4

    def test_anonymous_url_rejected_and_regional_subdomain_accepted(self):
        for anon in ("https://cn.fflogs.com/reports/a:abc1234567890def", "a:abc1234567890def"):
            with self.assertRaises(LogError) as ctx:
                parse_report(anon)
            assert "匿名" in str(ctx.exception)
        assert parse_report("https://ja.fflogs.com/reports/" + CODE + "?fight=4") == (CODE, 4)

    def test_report_metadata_short_cache_and_upgrade(self):
        first = self.ask(report(META | FIGHTS), mode="progress")
        assert len(first["进度"]) == 1 and self.service._post.await_count == 1
        # Overview needs masterData, so cache upgrades FIGHTS+PLAYERS but skips INFO.
        second = self.ask(report(FIGHTS), report(TABLES), mode="overview")
        assert second["场次"] == 4 and self.service._post.await_count == 2
        # The death table is also cached, only the short event window is missing.
        third = self.ask(report({"hurt": {"data": []}, "care": {"data": []}}), mode="deaths")
        assert "events(" in self.service._post.await_args.args[0] and "table(" not in self.service._post.await_args.args[0]
        assert third["场次"] == 4 and self.service._post.await_count == 1
        # Explicit unknown fight refreshes live fight list once.
        updated = dict(FIGHTS, fights=[*FIGHTS["fights"], dict(FIGHT, id=9, startTime=90000, endTime=120000)])
        fourth = self.ask(report(updated), report({"deaths": {"data": {"entries": []}}}),
                          mode="deaths", fight="9")
        assert fourth["场次"] == 9 and self.service._post.await_count == 2

    def test_missing_detail_preserves_metadata(self):
        result = self.ask(report(META | FIGHTS), TimeoutError(), fight="last")
        assert result["场次"] == 6 and result["警告"]

    def test_best_report_bridge(self):
        rank = {"rankPercent": 80, "report": {"code": CODE, "fightID": 4}}
        result = self.ask({"data": {"rateLimitData": RATE}}, {"data": {"characterData": {"character": {
            "r0": {"ranks": [rank]}}}}}, report(META | savage_clear()), report(TABLES),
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
                report(META | info), character_name="甲", server_name="白银乡", report="", duty="M1S",
            )
            assert result["定位"]["最佳分位"] == 80 and "未自动复盘" in result["提示"]
            assert "场次" not in result and self.service._post.await_count == 3

    def test_best_report_bridge_ignores_directory_notice_but_stops_on_incomplete_ranks(self):
        rank = {"rankPercent": 88, "report": {"code": CODE, "fightID": 4}}
        self.service._load_directory = AsyncMock()
        self.service._directory_ok = False
        # Directory fallback notice should NOT block auto-bridging when best() succeeds.
        result = self.ask(
            {"data": {"rateLimitData": RATE}},
            {"data": {"characterData": {"character": {"r0": {"ranks": [rank]}}}}},
            report(META | savage_clear(104)), report(TABLES),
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


    def test_combined_projection_deduplicates_fields_and_filters_enemy_statuses(self):
        damage = dict(DEATH, events=[{"type": "damage", "amount": 100, "timestamp": 10100}])
        data = {
            **TABLES, **skills(), "hpsRankings": TABLES["rankings"],
            "deaths": {"data": {"entries": [damage]}},
            "resources": {"data": [{"id": 1, "resourceType": "mp", "min": 0},
                                   {"id": 2, "resourceType": "mp", "min": 10}]},
        }
        result = self.ask(report(META | savage_clear()), report(data), mode="wipe,healing,skills,progress,healing")
        assert self.service._post.await_count == 2 and not result.get("警告")
        header, query = [c.args[0] for c in self.service._post.await_args_list]
        assert "archiveStatus" in header and "fights {" in header and "actors(" in header
        for token in ("dataType: Deaths", "dataType: Healing", "playerDetails(", "playerMetric: rdps",
                      "casts: table(dataType: Casts", "castPage: events(", "playerMetric: hps"):
            assert query.count(token) == 1
        assert "enemyDebuffs: table(dataType: Debuffs, fightIDs: [4], hostilityType: Enemies)" in query
        assert "debuffs: table(dataType: Debuffs, fightIDs: [4])" in query
        assert result["进度"] and result["首死摘要"]["承伤"] == 100
        assert result["队员"][0]["减益次数"] == {"伤害降低": 2}

    def test_finished_results_and_shared_fields_are_reused(self):
        self.ask(report(META | savage_clear()), report(TABLES))
        self.tools.budget.checked_until = 0
        repeat = self.ask()
        assert repeat["场次"] == 4 and self.service._post.await_count == 0
        selected = self.ask(player="甲")
        assert len(selected["队员"]) == 1 and self.service._post.await_count == 0
        supplemental = {"hpsRankings": TABLES["rankings"], "resources": {"data": [
            {"id": i, "resourceType": "mp", "min": i} for i in (1, 2)
        ]}}
        next_view = self.ask({"data": {"rateLimitData": RATE}}, report(supplemental), mode="healing")
        q = self.service._post.await_args.args[0]
        assert "query Budget" in self.service._post.await_args_list[0].args[0]
        assert self.service._post.await_count == 2 and "hpsRankings" in q and "Resources" in q
        assert "playerDetails(" not in q and "dataType: Healing" not in q and "dataType: Deaths" not in q
        assert next_view["队员"][0]["HPS"] == 1000

    def test_wipe_skips_rankings_but_keeps_healing_damage_and_caching(self):
        data = {k: v for k, v in TABLES.items() if k not in ("details", "rankings")}
        data["resources"] = {"data": [{"id": i, "resourceType": "mp", "min": 0} for i in (1, 2)]}
        result = self.ask(report(META | FIGHTS), report(data), mode="overview,healing")
        query = self.service._post.await_args.args[0]
        assert "rankings(" not in query and "playerDetails(" not in query
        assert result["队员"][0]["DPS"] == 2000 and result["队员"][0]["HPS"] == 1000
        assert "rDPS" not in result["队员"][0] and "警告" not in result
        assert self.ask(mode="overview,healing") == result and self.service._post.await_count == 0

    def test_cached_death_table_still_checks_quota_before_event_fallback(self):
        self.ask(report(META | FIGHTS), report(TABLES))
        self.tools.budget.checked_until = 0
        result = self.ask({"data": {"rateLimitData": dict(RATE, pointsSpentThisHour=951)}}, mode="deaths")
        self.service._post.assert_awaited_once()
        assert "query Budget" in self.service._post.await_args.args[0] and "额度" in str(result)

    def test_no_partial_result_cache(self):
        first = self.ask(report(META | FIGHTS), TimeoutError())
        assert first["警告"] and "队员" not in first
        complete = self.ask(report(TABLES))
        assert self.service._post.await_count == 1 and complete["队员"]
        assert not complete.get("警告")
        self.tools.budget.get_report_cache(CODE)["expires_at"] = 0
        archived = self.ask(report(dict(META, archiveStatus={"isArchived": True, "isAccessible": False})))
        assert "归档" in archived["错误"] and "队员" not in archived

    def test_skill_filter_isolates_players_and_never_zeros_missing_streams(self):
        casts = [{"type": "cast", "abilityGameID": 188, "sourceID": 1, "timestamp": 3200}]
        first = self.ask(report(META | FIGHTS), report(skills(castPage={"data": casts})),
                         skill="土阵", player="甲")
        assert len(first["关键技能"]) == 1 and first["关键技能"][0]["次数"] == 1
        query = self.service._post.await_args.args[0]
        assert "ability.id in (188)" in query and "sourceID: 1" in query and "pots:" not in query
        missing = self.ask(report(skills(castPage=None)), skill="坚角清汁", player="乙")
        assert "关键技能" not in missing and missing["警告"]
        assert "sourceID: 2" in self.service._post.await_args.args[0]
        unknown = self.ask(skill="无此技能")
        assert "错误" in unknown and self.service._post.await_count == 0

    def test_barrier_alias_covers_scholar_and_sage_without_mixing_jobs(self):
        casts = [{"type": "cast", "sourceID": 2, "abilityGameID": 24298, "timestamp": 3000}]
        data = skills(castPage={"data": casts})
        result = self.ask(report(META | FIGHTS), report(data), skill="罩子")
        assert "ability.id in (188,24298)" in self.service._post.await_args.args[0]
        assert {(r["角色"], r["技能"], r["次数"]) for r in result["关键技能"]} == {
            ("甲", "野战治疗阵", 0), ("乙", "坚角清汁", 1),
        }
        selected = self.ask(report(data), player="乙", skill="罩子")
        assert "sourceID: 2" in self.service._post.await_args.args[0]
        assert [r["技能"] for r in selected["关键技能"]] == ["坚角清汁"]
        assert log_tables.resolve_skill("贤者罩子") == 24298 and log_tables.resolve_skill("学者罩子") == 188

    def test_overview_roles_shares_death_cap_and_zeroes(self):
        info = dict(FIGHTS, fights=[dict(FIGHT, kill=True, friendlyPlayers=[1, 2, 4, 5])], masterData={"actors": [
            *FIGHTS["masterData"]["actors"], {"id": 4, "name": "丁", "subType": "Dancer"},
            {"id": 5, "name": "戊", "subType": "Paladin"},
        ]})
        data = dict(TABLES, healing={"data": [{"id": 1, "total": 3000}, {"id": 2, "total": 1000},
                                              {"id": 5, "total": 10000}]},
                    deaths={"data": [dict(DEATH, timestamp=10000 + i) for i in range(8)]})
        result = self.ask(report(META | info), report(data))
        tank, a, b, dps = result["队员"]
        assert [row["职能"] for row in (tank, a, b, dps)] == ["T", "H", "H", "D"]
        assert tank.get("有效治疗") is None and tank["死亡次数"] == 0
        assert a["DPS"] == 2000 and a["rDPS"] == 2300 and a["rDPS分位"] == 0
        assert a["双奶有效治疗占比%"] == 75 and b["双奶有效治疗占比%"] == 25
        assert result["死亡总数"] == 8 and len(result["死亡"]) == 5
        targeted = self.ask(mode="overview", player="乙")
        assert len(targeted["队员"]) == 1 and targeted["选手死亡数"] == 0
        assert "死亡" not in targeted

    def test_death_events_pair_snapshots_without_losing_multihits(self):
        heal = {"type": "heal", "sourceID": 2, "targetID": 1, "timestamp": 8500, "amount": 500,
                "abilityGameID": 20, "targetResources": {"hitPoints": 7000, "maxHitPoints": 10000}}
        hit = {"type": "damage", "sourceID": 100, "targetID": 1, "timestamp": 10100, "amount": 7000,
               "packetID": 20, "abilityName": "全屏", "overkill": 500, "absorbed": 500}
        death = dict(DEATH, events=[
            dict(heal, type="calculatedheal", timestamp=8300), heal, heal,
            dict(hit, type="calculateddamage", timestamp=9700, unmitigatedAmount=10000), hit,
            {"type": "absorbed", "timestamp": 10100, "amount": 500},
        ])
        result = self.ask(report(META | FIGHTS), report({"deaths": {"data": [death]}}), mode="deaths")
        assert len(result["死前8秒"]) == 4
        totals = result["首死摘要"]
        assert totals["承伤"] == 7000 and totals["有效治疗"] == 1000 and totals["护盾吸收"] == 500
        assert totals["末击前采样血量%"] == 70 and totals["末击估算减伤%"] == 20

    def test_death_summary_uses_all_events_before_clipping(self):
        events = [{"type": "calculateddamage", "timestamp": 4000 + i, "amount": 5} for i in range(30)]
        death = dict(DEATH, events=events)
        data = {"deaths": {"data": [death, dict(death, id=2, timestamp=4000)]}}
        result = self.ask(report(META | FIGHTS), report(data), mode="deaths", player="甲")
        assert len(result["死亡"]) == 1 and result["复盘对象"] == "甲"
        assert len(result["死前8秒"]) == 24 and result["首死摘要"]["承伤"] == 150
        assert result["首死摘要"]["含快照回退"] and "末击估算减伤%" not in result["首死摘要"]

    def test_successful_bridge_omits_duplicate_teammates_and_url(self):
        rank = {"rankPercent": 90.348, "report": {"code": CODE, "fightID": 4},
                "otherPlayers": [{"name": "搭档", "spec": "Sage"}]}
        result = self.ask({"data": {"rateLimitData": RATE}}, {"data": {"characterData": {"character": {
            "r0": {"ranks": [rank]}}}}}, report(META | savage_clear()), report(TABLES),
            character_name="甲", server_name="白银乡", report="", duty="M1S")
        assert result["定位"]["最佳分位"] == 90.3
        assert "队友" not in result["定位"] and "战报" not in result["定位"]
        assert result["战报"].endswith("?fight=4")
