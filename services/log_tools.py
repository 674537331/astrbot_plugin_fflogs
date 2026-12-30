"""Character rankings and the two model entry points. Commands keep their short text."""

import asyncio
import re
import time

from . import directory, raids, rankings
from .fflogs import JOB_MAP, OLD_DATA_CENTERS, RateLimited
from .log_data import (
    Budget,
    LogError,
    Request,
    chinese,
    encode,
    label,
    link,
    number,
    obj,
    rows,
    timestamp,
)
from .log_reports import analyze_report

METRICS = {
    "rdps", "ndps", "cdps", "hps", "dps", "bossrdps", "bossndps", "bosscdps",
    "healercombinedrdps", "healercombinedndps", "healercombinedcdps", "healercombinedbossrdps",
}
JOBS = {key.lower(): key for key in JOB_MAP} | {value: key for key, value in JOB_MAP.items()}
JOBS.update(dict(zip(
    "pld war drk gnb whm sch ast sge mnk drg nin sam rpr vpr brd mch dnc blm smn rdm pct".split(),
    JOB_MAP, strict=True,
)))
JOBS.update({
    "白魔法师": "WhiteMage", "占星术士": "Astrologian", "绝枪战士": "Gunbreaker",
    "枪刃": "Gunbreaker", "暗黑骑士": "DarkKnight", "黑骑": "DarkKnight",
    "龙骑士": "Dragoon", "钐镰客": "Reaper", "镰刀": "Reaper",
    "蝰蛇": "Viper", "蝰蛇剑士": "Viper", "蛇镰": "Viper",
    "吟游诗人": "Bard", "机工士": "Machinist", "黑魔法师": "BlackMage",
    "召唤师": "Summoner", "赤魔法师": "RedMage", "绘灵法师": "Pictomancer",
    "绘灵": "Pictomancer",
})
ROLES = {"治疗": "Healer", "奶妈": "Healer", "奶": "Healer", "healer": "Healer",
         "坦克": "Tank", "t": "Tank", "tank": "Tank", "dps": "DPS", "输出": "DPS"}
TIME = {"": "", "today": "Today", "当前": "Today", "historical": "Historical", "历史": "Historical"}
RECENT = """recentReports(limit: 5, page: 1) {
  data { code startTime endTime zone { name } region { slug compactName name }
         archiveStatus { isAccessible isArchived } }
}"""
MAX_PENDING = 4
LOCK_WAIT_SECONDS = 25.0


def options(job, metric, timeframe):
    key = raids.normalize(job)
    spec, role = JOBS.get(key), ROLES.get(key)
    if key and not (spec or role):
        raise LogError("未识别职业，请指定职业、治疗、坦克或输出。")
    metrics = list(dict.fromkeys(
        m.replace("双奶", "healercombined")
        for m in re.split(r"[,，、\s]+", metric.lower().strip()) if m
    )) or ["rdps"]
    if len(metrics) > 5 or not set(metrics) <= METRICS:
        raise LogError("一次最多 5 个指标，支持 rdps、ndps、cdps、hps、双奶rdps 等。")
    if any(m.startswith("healercombined") for m in metrics) and (
        role in {"Tank", "DPS"} or spec and spec not in {"WhiteMage", "Scholar", "Astrologian", "Sage"}
    ):
        raise LogError("双奶指标只适用于治疗职业。")
    when = TIME.get(timeframe.lower().strip())
    if when is None:
        raise LogError("timeframe 仅支持 Historical 或 Today。")
    # Only validated enums and catalogue IDs enter the selection. User strings are variables.
    suffix = ", specName: $job" if spec else (f", role: {role}" if role else "")
    if when:
        suffix += f", timeframe: {when}"
    return metrics, spec, suffix


async def character(req, name, server, fields, spec=None, *, optional=False):
    variables = {"name": name, "server": server}
    extra = ""
    if spec:
        variables["job"] = spec
        extra = ", $job: String!"
    query = f"""query CharacterLogs($name: String!, $server: String!{extra}) {{
      {req.budget.quota_fields()}
      characterData {{ character(name: $name, serverSlug: $server, serverRegion: "CN") {{
        hidden
        {fields}
      }} }}
    }}"""
    data = await req.fetch(query, variables, optional=optional)
    info = obj(data.get("characterData"))
    if not isinstance(info.get("character"), dict):
        if optional:
            req.warnings.append("部分角色战绩未返回。")
            return {}
        if "character" in info and not req.warnings:
            raise LogError(req.budget.service.missing_character(name, server))
        raise LogError("FFLogs 未返回可用的角色数据。")
    if info["character"].get("hidden"):
        raise LogError("该角色的排名已隐藏。")
    return info["character"]


def recent_reports(info):
    reports = []
    for report in rows(obj(info.get("recentReports")).get("data"))[:5]:
        url = link(report.get("code"))
        if not url or not chinese(report):
            continue
        status = obj(report.get("archiveStatus"))
        archived = status.get("isArchived")
        accessible = True if archived is False else status.get("isAccessible")
        reports.append({"战报": url, "分区": label(obj(report.get("zone")).get("name")),
                        "开始": timestamp(report.get("startTime")), "结束": timestamp(report.get("endTime")),
                        "已归档": archived, "可访问": accessible})
    return reports


def arguments(fight, metric, suffix):
    args = f"metric: {metric}{suffix}"
    if fight.difficulty is not None:
        args += f", difficulty: {fight.difficulty}"
    if fight.is_ultimate:
        args += ", partition: -1"
    return args


def identity(fight):
    version = raids.ULT_VERSIONS.get(fight.zone) if fight.is_ultimate else None
    return {"副本": fight.name, "分组": directory.TITLES[version][0] if version else fight.group,
            "编号": f"{fight.zone}/{fight.encounter}"}


async def summaries(req, name, server, fights, metrics, spec, suffix):
    selections = {}
    for fight in fights:
        for metric in metrics:
            selections.setdefault((fight.key, metric), []).append(fight)
    if len(selections) > 96:
        raise LogError("查询范围过大，请减少指标或指定副本、分组。")
    entries = list(selections.items())
    results = []
    for start in range(0, len(entries), 24):
        batch = entries[start:start + 24]
        fields = []
        for i, ((_, metric), group) in enumerate(batch):
            fight = group[0]
            args = arguments(fight, metric, suffix)
            fields.append(f"r{i}: zoneRankings(zoneID: {fight.zone}, {args})")
        info = await character(req, name, server, "\n".join(fields), spec, optional=start > 0)
        if not info:
            break
        for i, ((alias, metric), group) in enumerate(batch):
            zone = obj(info.get(f"r{i}"))
            if not isinstance(zone.get("rankings"), list):
                req.warnings.append("部分战绩分区不可用。")
                continue
            records = req.budget.service._records({alias: zone}, group)
            for fight, row in records.items():
                results.append({**identity(fight), "指标": metric, "职业": row.job,
                                "最佳分位": row.percent, "中位分位": row.median,
                                "最佳数值": row.amount, "通关次数": row.kills,
                                "最快秒": round(row.fastest_ms / 1000, 3) if row.fastest_ms else None})
    return {"战绩": results, "说明": "各指标和资料片独立统计，次数不可跨指标累加。空值不代表未通关。"}


def teammates(value):
    result = []
    if isinstance(value, dict):
        value = list(value.values())
    for item in rows(value)[:24]:
        job = label(item.get("spec") or item.get("class") or item.get("type"))
        result.append({"角色": label(item.get("name")), "职业": JOB_MAP.get(job, job)})
    return result


async def best(req, name, server, fights, metric, spec, suffix):
    if not fights or len({f.name for f in fights}) > 1 or len(fights) > 5:
        raise LogError("定位最佳战报需要单个副本。M12S 请指定门神或本体。")
    fields = []
    for i, fight in enumerate(fights):
        args = arguments(fight, metric, suffix)
        fields.append(f"r{i}: encounterRankings(encounterID: {fight.encounter}, "
                      f"includeOtherPlayers: true, {args})")
    before = len(req.warnings)
    info = await character(req, name, server, "\n".join(fields), spec)
    candidates = []
    for i, fight in enumerate(fights):
        group = obj(info.get(f"r{i}"))
        if not isinstance(group.get("ranks"), list):
            req.warnings.append("部分单场排名不可用。")
            continue
        for row in rows(group["ranks"]):
            percentile = rankings.percentile(row.get("rankPercent"))
            if percentile is not None:
                candidates.append((percentile, fight, row))
    if not candidates:
        raise LogError("没有可定位的公开单场排名，请检查副本、职业或指标。")
    pct, fight, row = max(candidates, key=lambda entry: entry[0])
    report = obj(row.get("report"))
    url = link(report.get("code"), report.get("fightID")) if report.get("fightID") else None
    job = label(row.get("spec"))
    if not url:
        req.warnings.append("最高分记录没有可用的战报链接，未用其他场次替代。")
    if url and len(req.warnings) == before:
        req.best_fight = fight
    return {**identity(fight), "指标": metric, "最佳分位": pct, "职业": JOB_MAP.get(job, job),
            "数值": number(row, "amount", metric[0] + "DPS") if metric in {"rdps", "ndps", "cdps"}
            else number(row, "amount"), "战报": url,
            "队友": teammates(row.get("otherPlayers") or row.get("players"))}


async def search(req, character_name, server_name, duty="", job="", metric="", mode="", timeframe=""):
    name, server = character_name.strip(), server_name.strip()
    mode = mode.lower().strip() or "summary"
    if not name or not server or "://" in name or name.lower().startswith("id:"):
        raise LogError("请提供国服角色名和具体服务器。")
    if server in OLD_DATA_CENTERS:
        raise LogError("请填写具体服务器名（例如白银乡），不要填旧大区名。")
    base = {"角色": name, "服务器": server, "模式": mode}
    if mode == "recent":
        await req.preflight()
        data = await character(req, name, server, RECENT)
        return {**base, "近期战报": recent_reports(data), "范围": "最近五份中的国服战报，未按副本筛选"}
    if mode not in {"summary", "best"}:
        raise LogError("mode 仅支持 summary、best、recent。")
    metrics, spec, suffix = options(job, metric, timeframe)
    if mode == "best" and (not duty.strip() or len(metrics) != 1):
        raise LogError("定位最佳战报需要一个副本和一个指标。")
    if directory.browse_only(raids.normalize(duty)):
        raise LogError("人数与其他分类仅可用 /ff14 副本 浏览。")
    await req.preflight()
    selection = await req.budget.service.resolve_duty(duty)
    if isinstance(selection, str):
        raise LogError(selection)
    fights, uses_directory = selection
    if uses_directory and (notice := req.budget.service._directory_notice()):
        req.warnings.append(notice.strip())
    if mode == "best":
        result = await best(req, name, server, fights, metrics[0], spec, suffix)
    else:
        result = await summaries(req, name, server, fights, metrics, spec, suffix)
    return {**base, "筛选": job, "分位口径": timeframe or "FFLogs 默认", **result}


async def analyze(req, report="", fight="", mode="", player="", character_name="", server_name="",
                  duty="", job="", metric=""):
    source = None
    if not report.strip():
        if fight:
            raise LogError("按角色定位时不可覆盖最佳战斗编号。")
        source = await search(req, character_name, server_name, duty, job, metric, "best")
        report = source.get("战报")
        if not report or req.best_fight is None:
            return {"定位": source, "提示": "无法确认完整最佳场次，未自动复盘。可指定战报继续。"}
    result = await analyze_report(req, report, fight, mode, player, expected=req.best_fight)
    if source:
        result["定位"] = source
    return result


class FFLogsTools:
    def __init__(self, service):
        self.budget = Budget(service)

    async def run(self, operation, **kwargs):
        req = Request(self.budget)
        try:
            if not all(isinstance(v, str) and len(v) <= 1024 for v in kwargs.values()):
                raise LogError("请使用简短的文本参数。")
            if self.budget.pending >= MAX_PENDING:
                raise LogError("当前排队查询过多，请稍后再试。")
            self.budget.pending += 1
            try:
                deadline = time.monotonic() + 45.0
                try:
                    await asyncio.wait_for(self.budget.lock.acquire(), timeout=LOCK_WAIT_SECONDS)
                except asyncio.TimeoutError as exc:
                    raise LogError("排队等待超时，请稍后再试。") from exc
                try:
                    remaining = max(1.0, deadline - time.monotonic())
                    result = await asyncio.wait_for(operation(req, **kwargs), timeout=remaining)
                finally:
                    self.budget.lock.release()
            finally:
                self.budget.pending -= 1
        except (LogError, RateLimited) as exc:
            result = {"错误": str(exc)}
        except asyncio.TimeoutError:
            result = {"错误": "查询超时，请缩小查询范围。"}
        if req.warnings:
            result["警告"] = list(dict.fromkeys(req.warnings))
        return encode(result)
