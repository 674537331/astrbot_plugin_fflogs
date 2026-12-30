"""Offline model tool contract, independent of any FFLogs credentials."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock

from services import log_tools
from services.fflogs import FFLogsService
from services.log_data import encode


def response(character):
    return {"data": {"characterData": {"character": character}}}


def quota(spent=1):
    return {"data": {"rateLimitData": {
        "limitPerHour": 1000, "pointsSpentThisHour": spent, "pointsResetIn": 200,
        "databaseLimitPerHour": 300, "databasePointsSpentThisHour": 1,
    }}}


def zone(score, eid=93):
    return {"difficulty": 101, "rankings": [{
        "rankPercent": score, "totalKills": 6, "medianPercent": 0, "bestAmount": 18432.1,
        "fastestKill": 156500, "encounter": {"id": eid}, "spec": "Scholar",
    }]}


class TestLogTools(unittest.TestCase):
    def setUp(self):
        self.svc = FFLogsService({})
        self.tools = log_tools.FFLogsTools(self.svc)
        self.svc._post = AsyncMock()

    def query(self, **kwargs):
        args = {"character_name": "测试角色", "server_name": "白银乡", "duty": "M1S"}
        return json.loads(asyncio.run(self.tools.run(log_tools.search, **(args | kwargs))))

    def test_field_projection_and_query(self):
        self.svc._post.side_effect = [quota(), response({
            "r0": zone(0), "r1": zone(99.5), "r2": zone(None), "r3": zone(90), "r4": zone(80),
        })]
        data = self.query(job="学者", metric="rdps,ndps,cdps,hps,双奶rdps", timeframe="Historical")
        q, var = self.svc._post.await_args.args
        assert "测试角色" not in q and var["job"] == "Scholar" and 'serverRegion: "CN"' in q
        assert q.count("specName: $job") == q.count("timeframe: Historical") == 5
        assert q.count("difficulty: 101") == 5 and "partition" not in q
        assert "metric: healercombinedrdps" in q and "characterRankings" not in q
        table = data["战绩"]
        ranks = [{k: v for k, v in zip(table["列"], r, strict=True) if v is not None} for r in table["行"]]
        assert len(ranks) == 5 and ranks[0]["最佳分位"] == ranks[1]["中位分位"] == 0
        assert "最佳分位" not in ranks[2] and ranks[2]["通关次数"] == 6
        assert ranks[0]["最快"] == "2:37" and ranks[0]["最佳数值"] == 18432

    def test_invalid_inputs_never_call_fflogs(self):
        for args in [
            {"job": "自定义"}, {"job": "战士", "metric": "healercombinedrdps"},
            {"metric": "rdps) { token }"}, {"mode": "leaderboard"}, {"timeframe": "}"}, {"mode": None},
            {"character_name": "id:123"}, {"server_name": "陆行鸟"}, {"duty": "8人"},
            {"metric": "hps,rdps", "mode": "best"},
        ]:
            assert "错误" in self.query(**args)
        self.svc._post.assert_not_awaited()

    def test_budget_reserve_shared(self):
        self.svc._post.side_effect = [quota(950)]
        assert "额度" in self.query()["错误"]
        assert "额度" in self.query(mode="recent")["错误"]
        self.svc._post.assert_awaited_once()

    def test_budget_db_reserve(self):
        result = quota()
        result["data"]["rateLimitData"]["databasePointsSpentThisHour"] = 299
        self.svc._post.side_effect = [result]
        assert "额度" in self.query()["错误"]
        self.svc._post.assert_awaited_once()

    def test_recent_skips_non_cn_and_does_not_open_reports(self):
        sample = {"region": {"slug": "cn"}, "code": "123456789abcdefg", "startTime": 1700000000000,
                  "zone": {"name": "绝本"}, "archiveStatus": {"isArchived": True, "isAccessible": False}}
        self.svc._post.side_effect = [quota(), response({"recentReports": {"data": [
            sample, {**sample, "region": {"slug": "jp"}}, {**sample, "code": "untrusted/../path"},
        ]}})]
        data = self.query(mode="recent")["近期战报"]
        assert len(data) == 1 and data[0]["已归档"] and not data[0]["可访问"]
        assert data[0]["开始"].endswith("+08:00")
        assert self.svc._post.await_count == 2

    def test_ultimate_best_and_teammate(self):
        rank = {"rankPercent": 40, "report": {"code": "123456789abcdefg", "fightID": 12},
                "otherPlayers": [{"name": "搭档", "spec": "Sage"}]}
        self.svc._post.side_effect = [quota(), response({
            "r0": {"ranks": []}, "r1": {"ranks": [rank]},
            "r2": {"ranks": [dict(rank, rankPercent=98.5, spec="Scholar", rDPS=9000)]},
            "r3": {"ranks": []},
        })]
        result = self.query(duty="绝神兵", job="治疗", mode="best")
        assert result["最佳分位"] == 98.5 and result["编号"] == "43/1061"
        assert result["数值"] == 9000 and result["战报"].endswith("?fight=12")
        assert result["队友"][0] == {"角色": "搭档", "职业": "贤者"}
        q = self.svc._post.await_args.args[0]
        assert q.count("includeOtherPlayers: true") == q.count("partition: -1") == 4
        assert "role: Healer" in q

    def test_best_cannot_substitute_another_pull(self):
        rank = {"rankPercent": 40, "report": {"code": "123456789abcdefg", "fightID": 12}}
        self.svc._post.side_effect = [quota(), response({"r0": {"ranks": [rank, {"rankPercent": 99}]}})]
        result = self.query(mode="best")
        assert result["最佳分位"] == 99 and "战报" not in result and result["警告"]

    def test_empty_and_partial(self):
        self.svc._post.side_effect = [quota(), response({"r0": zone(95), "r1": None}),
                                     response({"hidden": True}), response(None)]
        result = self.query(metric="rdps,hps")
        assert result["警告"] and len(result["战绩"]) == 1
        assert "隐藏" in self.query()["错误"]
        assert "白银乡" in self.query(server_name="白银香")["错误"]

    def test_batch_preserves_earlier_results(self):
        self.svc._load_directory = AsyncMock()
        self.svc._directory_ok = True
        self.svc._post.side_effect = [quota(), response({"r0": zone(90, 105)}), TimeoutError()]
        result = self.query(duty="", metric="rdps,hps")
        assert self.svc._post.await_count == 3
        assert self.svc._post.await_args_list[1].args[0].count("zoneRankings") == 24
        assert result["战绩"][0]["副本"] == "M12S" and result["警告"]

    def test_bounded_json(self):
        data = encode({"战绩": [{"角色": "测试" * 80}] * 500})
        assert len(data) <= 14000 and json.loads(data)["输出截断"]

    def test_db_quota_schema_fallback_http200_and_http400(self):
        import httpx

        err_body = {"errors": [{"message": 'Cannot query field "databaseLimitPerHour" on type "RateLimitData".'}]}
        basic_quota = {"data": {"rateLimitData": {"limitPerHour": 3600, "pointsSpentThisHour": 10, "pointsResetIn": 300}}}
        self.svc._post.side_effect = [err_body, basic_quota, response({"r0": zone(88)})]
        data = self.query()
        assert data["战绩"][0]["最佳分位"] == 88
        assert not self.tools.budget.supports_db_quota
        assert "databaseLimitPerHour" not in self.svc._post.await_args.args[0]

        # Also verify HTTP 400 GraphQL validation error falls back cleanly.
        self.tools = log_tools.FFLogsTools(self.svc)
        req = httpx.Request("POST", "https://cn.fflogs.com/api/v2/client")
        resp = httpx.Response(400, json=err_body, request=req)
        self.svc._post.reset_mock()
        self.svc._post.side_effect = [
            httpx.HTTPStatusError("bad request", request=req, response=resp),
            basic_quota,
            response({"r0": zone(92)}),
        ]
        data = self.query()
        assert data["战绩"][0]["最佳分位"] == 92 and not self.tools.budget.supports_db_quota

    def test_parallel_queries_queue_and_succeed(self):
        async def slow_post(query, variables):
            await asyncio.sleep(0.02)
            if "query Budget" in query:
                return quota()
            return response({"r0": zone(91 if variables["name"] == "甲" else 84)})

        self.svc._post.side_effect = slow_post

        async def run():
            a, b = await asyncio.gather(
                self.tools.run(log_tools.search, character_name="甲", server_name="白银乡", duty="M1S"),
                self.tools.run(log_tools.search, character_name="乙", server_name="白银乡", duty="M1S"),
            )
            return json.loads(a), json.loads(b)

        first, second = asyncio.run(run())
        assert first["战绩"][0]["最佳分位"] == 91
        assert second["战绩"][0]["最佳分位"] == 84

    def test_cn_job_aliases_and_viper_name(self):
        from services.fflogs import JOB_MAP

        assert JOB_MAP["Viper"] == "蝰蛇"
        for alias, expected in (
            ("蝰蛇", "Viper"), ("蝰蛇剑士", "Viper"), ("蛇镰", "Viper"),
            ("绘灵法师", "Pictomancer"), ("龙骑士", "Dragoon"),
            ("钐镰客", "Reaper"), ("黑骑", "DarkKnight"), ("枪刃", "Gunbreaker"),
        ):
            _, spec, _ = log_tools.options(alias, "", "")
            assert spec == expected

    def test_recent_non_archived_client_auth_is_accessible(self):
        sample = {"region": {"slug": "cn"}, "code": "123456789abcdefg", "startTime": 1700000000000,
                  "zone": {"name": "零式"}, "archiveStatus": {"isArchived": False, "isAccessible": False}}
        self.svc._post.side_effect = [quota(), response({"recentReports": {"data": [sample]}})]
        data = self.query(mode="recent")["近期战报"]
        assert len(data) == 1 and data[0]["已归档"] is False and data[0]["可访问"] is True


    def test_cache_reuses_raw_rows_and_protects_key_dimensions(self):
        self.svc._post.side_effect = [
            quota(), response({"r0": zone(94.738291)}),
            response({"r0": zone(21)}), response({"r0": zone(31)}),
            response({"r0": zone(41)}), response({"r0": zone(51)}),
            response({"r0": zone(61)}),
        ]
        first = self.query(detail="brief")
        assert first["战绩"][0]["最佳分位"] == 94.7 and "通关次数" not in first["战绩"][0]
        assert self.query(detail="kills")["战绩"][0]["通关次数"] == 6
        assert self.query(detail="full")["战绩"][0]["最佳数值"] == 18432
        assert self.svc._post.await_count == 2
        for score, kw in [(21, {"server_name": "白金幻象"}), (31, {"character_name": "他人"}),
                          (41, {"metric": "hps"}), (51, {"job": "学者"}), (61, {"timeframe": "Today"})]:
            assert self.query(**kw)["战绩"][0]["最佳分位"] == score

    def test_no_cache_for_errors_and_partial_results(self):
        self.svc._post.side_effect = [quota(), response({"r0": zone(90), "r1": None}),
                                     response({"r0": zone(92), "r1": zone(63)})]
        assert "警告" in self.query(metric="rdps,hps")
        second = self.query(metric="rdps,hps")
        assert len(second["战绩"]) == 2 and second["战绩"][0]["最佳分位"] == 92

    def test_best_grouping_default_keeps_old_ultimates_explicitly(self):
        fights = [{"副本": "绝神兵", "指标": "rdps", "分组": version, "职业": "学者",
                   "最佳分位": pct, "通关次数": 5} for version, pct in [("4.x", 90), ("6.x", 55)]]
        brief = log_tools.project_summary(fights, False, "")["战绩"]
        assert len(brief) == 1 and brief[0]["最佳分位"] == 90
        assert log_tools.project_summary(fights, True, "")["战绩"] == fights
        assert len(log_tools.project_summary(fights, False, "full")["战绩"]) == 2

    def test_column_output_keeps_null_positions_and_limits_whole_rows(self):
        rows = [{"副本": f"第{i}关", "分组": "万魔殿", "指标": "rdps", "职业": "学者",
                 "最佳分位": None if i == 1 else i, "中位分位": None if i == 0 else 24}
                for i in range(2500)]
        result = json.loads(encode({"战绩": rows, "警告": ["测试"]}))
        table = result["战绩"]
        assert result["输出截断"] and result["警告"] == ["测试"]
        assert table["指标"] == "rdps" and table["分组"] == "万魔殿"
        assert all(len(row) == len(table["列"]) for row in table["行"])
        assert table["行"][0][table["列"].index("最佳分位")] == 0
        assert table["行"][1][table["列"].index("最佳分位")] is None

    def test_two_concurrent_reads_share_one_preflight(self):
        active = peak = checks = 0

        async def post(query, variables):
            nonlocal active, peak, checks
            if "query Budget" in query:
                checks += 1
                await asyncio.sleep(0.005)
                return quota()
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return response({"r0": zone(10)})

        self.svc._post.side_effect = post

        async def run():
            return await asyncio.gather(*(self.tools.run(
                log_tools.query, character_name=name, server_name="白银乡", duty="M1S",
            ) for name in "甲乙丙丁戊"))

        answers = asyncio.run(run())
        assert sum("排队" in text for text in answers) == 1
        assert checks == 1 and peak == 2 and not self.tools.budget.pending

    def test_ttl_and_lru_eviction(self):
        from services.log_data import MemoryCache

        cache = MemoryCache(max_entries=2)
        cache.put("first", [1], 10)
        cache.put("second", [2], 10)
        assert cache.get("first") == [1]
        cache.put("third", [3], 10)
        assert cache.get("second") is None
        cache.put("first", [4], 0)
        assert cache.get("first") is None
