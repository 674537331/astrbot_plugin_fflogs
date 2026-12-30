"""One CN report at a time. Fetch metadata before tables, then only bounded detail."""

import re
from urllib.parse import parse_qs, urlsplit

from . import log_tables as tables
from .log_data import (
    CODE,
    REPORT_CACHE_TTL,
    LogError,
    chinese,
    label,
    link,
    number,
    obj,
    rows,
    timestamp,
)

INFO = """region { slug compactName name } startTime
    archiveStatus { isArchived isAccessible }
"""
FIGHTS = """fights {
    id name encounterID difficulty startTime endTime kill inProgress friendlyPlayers
    lastPhase lastPhaseAsAbsoluteIndex lastPhaseIsIntermission bossPercentage fightPercentage
}
phases { encounterID phases { id name isIntermission } }
"""
PLAYERS = 'masterData { actors(type: "Player") { id name server subType } }'
SECTIONS = {
    "overview": {"damage": "DamageDone", "healing": "Healing", "debuffs": "Debuffs", "deaths": "Deaths"},
    "healing": {"healing": "Healing", "resources": "Resources", "deaths": "Deaths"},
    "deaths": {"deaths": "Deaths"},
    "skills": {"casts": "Casts", "buffs": "Buffs", "enemyDebuffs": "Debuffs"},
    "progress": {},
}


def parse_modes(mode, skill=""):
    names = set(re.split(r"[,，、\s]+", mode.strip().lower())) if mode.strip() else set()
    if "wipe" in names:
        names.remove("wipe")
        names.update(("overview", "deaths"))
    if skill.strip():
        tables.resolve_skill(skill)
        names.add("skills")
    if not names:
        names.add("overview")
    if not names <= SECTIONS.keys():
        raise LogError("复盘支持 overview、progress、deaths、healing、skills、wipe，可逗号组合。")
    return tuple(m for m in SECTIONS if m in names)


def cast_filter(focus):
    ids = [i for i in tables.TRACKED_CAST_IDS if tables.matches_skill(tables.SKILL_ALIASES.get(i, i), focus)]
    return "type = 'cast' and ability.id in (" + ",".join(map(str, ids)) + ")"


DEBUFF_FILTER = "type in ('applydebuff','applydebuffstack')"
FFLOGS_HOST = re.compile(r"(?:[a-z]{2,3}\.)?fflogs\.com")
ANON_CODE = re.compile(r"a:[A-Za-z0-9]+")


def parse_report(value, fight=""):
    value = value.strip()
    if ANON_CODE.fullmatch(value):
        raise LogError("暂不支持匿名战报，请提供公开的非匿名国服战报链接或 16 位战报代码。")
    if CODE.fullmatch(value):
        return value, fight_number(fight)
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise LogError("战报链接格式错误。") from exc
    host = parts.netloc.lower()
    if parts.scheme == "https" and FFLOGS_HOST.fullmatch(host) and re.fullmatch(
        r"/reports/a:[a-zA-Z0-9]+/?", parts.path
    ):
        raise LogError("暂不支持匿名战报链接，请提供公开的非匿名国服战报链接。")
    path = re.fullmatch(r"/reports/([a-zA-Z0-9]{16})/?", parts.path)
    if not path or parts.scheme != "https" or not FFLOGS_HOST.fullmatch(host):
        raise LogError("请输入 FFLogs 国服战报链接或 16 位战报代码。")
    choices = [n for field in (parts.query, parts.fragment.lstrip("?"))
               for n in parse_qs(field, keep_blank_values=True).get("fight", [])]
    if not fight and (len(set(choices)) > 1 or "" in choices):
        raise LogError("战斗编号缺失或冲突，请指定 fight。")
    return path[1], fight_number(fight or (choices[0] if choices else ""))


def fight_number(value):
    if value in ("", "last"):
        return value
    if re.fullmatch(r"[1-9][0-9]{0,8}", value):
        return int(value)
    raise LogError("fight 请填写正整数或 last。")


async def get_report(req, code, fields, *, optional=False):
    # Cached metadata may lead straight to a table, or even to an event fallback.
    # Only recheck quota when that first network read is actually needed.
    if optional and not req.calls:
        await req.preflight()
    query = f"""query SingleReport($code: String!) {{
      {req.budget.quota_fields()}
      reportData {{ report(code: $code) {{ {fields} }} }}
    }}"""
    response = await req.fetch(query, {"code": code}, optional=optional)
    report = obj(obj(response.get("reportData")).get("report"))
    if not report:
        if optional:
            req.warnings.append("附加明细不可用。")
        else:
            raise LogError("战报不存在、未公开或无权访问。")
    return report


def select_fights(report, wanted):
    fights = [f for f in rows(report.get("fights"))
              if type(f.get("id")) is int and type(f.get("encounterID")) is int
              and f["encounterID"] > 0 and number(f, "startTime") is not None
              and number(f, "endTime") is not None and f["endTime"] > f["startTime"]]
    if not fights:
        raise LogError("战报中没有可用的首领战斗。")
    fights.sort(key=lambda f: f["startTime"])
    if wanted in ("", "last"):
        return fights, fights[-1]
    for fight in fights:
        if fight["id"] == wanted:
            return fights, fight
    raise LogError("战报中没有指定编号的首领战斗。")


def phase_name(fight, phases):
    # lastPhase counts normal phases and intermissions separately. Metadata
    # can instead number the entire chronological sequence.
    index = fight.get("lastPhase")
    if type(index) is not int or index < 1:
        return None
    sequence = phases.get(fight["encounterID"], [])
    intermission = fight.get("lastPhaseIsIntermission")
    if isinstance(intermission, bool):
        sequence = [p for p in sequence if bool(p.get("isIntermission")) == intermission]
        # Full ordered metadata is unambiguous even when phase IDs are
        # absolute (e.g. P1, I1, P2, I2, P3 have IDs 1..5).
        if index <= len(sequence):
            return label(sequence[index - 1].get("name"))
    matches = [p for p in sequence if p.get("id") == index]
    if len(matches) == 1:
        return label(matches[0].get("name"))
    return None


def describe(fight, phases):
    phase = fight.get("lastPhase")
    return {"场次": fight["id"], "首领": label(fight.get("name")),
            "进行中": fight.get("inProgress"), "通关": None if fight.get("inProgress") else fight.get("kill"),
            "时长秒": (fight["endTime"] - fight["startTime"]) / 1000, "阶段": phase,
            "阶段名": phase_name(fight, phases), "转场": fight.get("lastPhaseIsIntermission"),
            "Boss剩余%": number(fight, "bossPercentage"), "fightPercentage": number(fight, "fightPercentage")}


def progress(fights, phases):
    groups = {}
    for f in fights:
        groups.setdefault((f["encounterID"], f.get("difficulty")), []).append(f)

    def fallback(f):
        index = number(f, "lastPhaseAsAbsoluteIndex", "lastPhase")
        hp = number(f, "bossPercentage")
        return (index if index is not None else -1,
                -(hp if hp is not None else 101), f["endTime"] - f["startTime"])

    result = []
    for (eid, difficulty), attempts in groups.items():
        clears = [f for f in attempts if f.get("kill") is True and not f.get("inProgress")]
        # Compare whole-fight remaining percentages only on a common scale.
        # A boss HP percentage may reset between phases and is not interchangeable.
        if clears:
            best = clears[-1]
        elif all(number(f, "fightPercentage") is not None for f in attempts):
            best = max(attempts, key=lambda f: (-f["fightPercentage"], fallback(f)))
        else:
            best = max(attempts, key=fallback)
        result.append({"首领ID": eid, "难度": difficulty, "尝试": len(attempts),
                       "团灭": sum(f.get("kill") is False and not f.get("inProgress") for f in attempts),
                       "通关": len(clears),
                       "最远": describe(best, phases),
                       "最后": "同最远" if best is attempts[-1] else describe(attempts[-1], phases)})
    return {"进度": result, "依据": "通关优先，整场剩余比例越低越远，缺失时按阶段和血量估计。"}


def selection(modes, fight, selected, focus, *, include_details=True):
    """A single union of projections. Keep friendly and enemy debuffs distinct."""
    ids = [fight["id"]]
    fields = {}
    if fight.get("kill") is not False and ("overview" in modes or "healing" in modes):
        fields["rankings"] = f"rankings(fightIDs: {ids}, playerMetric: rdps)"
        if "healing" in modes:
            fields["hpsRankings"] = f"hpsRankings: rankings(fightIDs: {ids}, playerMetric: hps)"
        if include_details:
            fields["details"] = f"details: playerDetails(fightIDs: {ids})"
    source = f", sourceID: {selected}" if selected else ""
    target = f", targetID: {selected}" if selected else ""
    for mode in modes:
        for alias, kind in SECTIONS[mode].items():
            if mode == "skills" and isinstance(focus, str) and alias != "casts":
                continue
            if focus == "食物" and alias == "casts":
                continue
            extra = source if mode == "skills" else ""
            if alias == "enemyDebuffs":
                extra += ", hostilityType: Enemies"
            fields[alias] = f"{alias}: table(dataType: {kind}, fightIDs: {ids}{extra})"
    if "skills" in modes:
        if (selected and not focus) or focus == "食物":
            fields["food"] = (f"food: table(dataType: Buffs, fightIDs: {ids}"
                              f"{target}, abilityID: {tables.FOOD_STATUS_ID})")
        if focus in (None, "爆发药"):
            fields["pots"] = (f"pots: events(fightIDs: {ids}, dataType: Buffs, "
                              f"abilityID: {tables.POTION_STATUS_ID}, limit: 200{target}) {{ data nextPageTimestamp }}")
        if not isinstance(focus, str):
            fields["castPage"] = event_field(
                "castPage", "Casts", fight["id"], fight["startTime"], fight["endTime"],
                source, filter_expression=cast_filter(focus),
            )
    return fields


async def fetch_sections(req, code, fields, cache_key):
    """Reuse only matching aliases, fight, player and filters across follow-up questions."""
    data, missing = {}, {}
    cache = req.budget.cache
    for alias, query in fields.items():
        value = cache.get(("field", cache_key, query)) if cache_key else None
        if value is None:
            missing[alias] = query
        else:
            data[alias] = value
    if missing:
        previous = len(req.warnings)
        fresh = await get_report(req, code, "\n".join(missing.values()), optional=True)
        for alias, query in missing.items():
            value = fresh.get(alias)
            if obj(value).get("data") is None:
                req.warnings.append(f"{alias} 数据不可用。")
                continue
            data[alias] = value
        if cache_key and previous == len(req.warnings):
            for alias, query in missing.items():
                if not obj(data[alias]).get("nextPageTimestamp"):
                    cache.put(("field", cache_key, query), data[alias], REPORT_CACHE_TTL)
    return data


def event_field(
    alias, kind, fight, start, end, extra="", limit=5000, *,
    include_resources=False, filter_expression="",
):
    parts = [
        f"fightIDs: [{fight}]",
        f"dataType: {kind}",
        f"startTime: {start}",
        f"endTime: {end}",
        f"limit: {limit}",
        "useAbilityIDs: false",
    ]
    if include_resources:
        parts.append("includeResources: true")
    if filter_expression:
        parts.append(f'filterExpression: "{filter_expression}"')
    return f"{alias}: events({', '.join(parts)}{extra}) {{ data nextPageTimestamp }}"


async def events(
    req, code, fight, kind, extra="", pages=1, *,
    limit=5000, include_resources=False, filter_expression="", first_page=None,
):
    data = []
    start = fight["startTime"]
    for i in range(pages):
        if i == 0 and first_page is not None:
            page = first_page
        else:
            fields = event_field(
                "page", kind, fight["id"], start, fight["endTime"], extra, limit,
                include_resources=include_resources, filter_expression=filter_expression,
            )
            page = obj((await get_report(req, code, fields, optional=True)).get("page"))
        if not isinstance(page.get("data"), list):
            break
        data.extend(rows(page["data"]))
        next_start = number(page, "nextPageTimestamp")
        if page.get("nextPageTimestamp") is None:
            return data, True
        if next_start is None or next_start <= start or next_start > fight["endTime"]:
            break
        start = next_start
    if kind == "Buffs":
        req.warnings.append("爆发药事件不完整，优先保留汇总表次数，时间仅列出已读取部分。")
    else:
        req.warnings.append(f"{kind} 事件不完整，次数只代表已读取部分。")
    return data, False


async def sample_healer_mp(req, code, fight, missing):
    if len(missing) == 1:
        samples, _ = await events(
            req, code, fight, "DamageTaken", f", targetID: {missing[0]}", include_resources=True
        )
        return samples
    targets = missing[:2]
    fields = "\n".join(
        event_field(
            f"mp{i}", "DamageTaken", fight["id"], fight["startTime"], fight["endTime"],
            f", targetID: {actor_id}", 2500, include_resources=True,
        )
        for i, actor_id in enumerate(targets)
    )
    data = await get_report(req, code, fields, optional=True)
    samples = []
    incomplete = False
    for i in range(len(targets)):
        page = obj(data.get(f"mp{i}"))
        if not isinstance(page.get("data"), list) or page.get("nextPageTimestamp"):
            incomplete = True
        samples.extend(rows(page.get("data")))
    if incomplete:
        req.warnings.append("DamageTaken 事件不完整，次数只代表已读取部分。")
    return samples


async def review_death(req, code, fight, deaths, selected, actors):
    relevant = [d for d in deaths if not selected or d["编号"] == selected]
    if not relevant:
        return {"说明": "死亡表没有返回该范围的死亡记录。"}
    first = relevant[0]
    when, target = first["_time"], first["编号"]
    history = tables.death_history(first["_events"], target, when, fight["startTime"], actors)
    if not history and target:
        # Inspect the first selected death only. No full fight event scans.
        begin = max(fight["startTime"], when - 8000)
        args = f", targetID: {target}"
        fields = "\n".join(
            event_field(alias, kind, fight["id"], begin, when + 1, args, 100, include_resources=True)
            for alias, kind in (("hurt", "DamageTaken"), ("care", "Healing"))
        )
        data = await get_report(req, code, fields, optional=True)
        timeline = []
        for key in ("hurt", "care"):
            page = obj(data.get(key))
            if page.get("nextPageTimestamp") or not isinstance(page.get("data"), list):
                req.warnings.append("死前明细不完整，不能据此推断无人治疗。")
            timeline.extend(rows(page.get("data")))
        history = tables.death_history(timeline, target, when, fight["startTime"], actors)
    summary = tables.death_summary(history, first["致死技"], first["溢出"])
    limits = {r["最大生命"] for r in history if r["最大生命"] is not None}
    if len(limits) == 1:
        summary["最大生命"] = limits.pop()
        for r in history:
            r.pop("最大生命", None)
    for row in history:
        for field in ("溢出", "过量", "吸收"):
            if row[field] == 0:
                del row[field]
    return {"复盘对象": first["角色"], "死亡秒": first["秒"], "死前8秒": history[-24:],
            "首死摘要": summary, "死亡提示": "仅统计可见事件，缺失不代表零。"}


async def report_info(req, code, wanted, need_players):
    cached = req.budget.get_report_cache(code)
    meta = cached.get("meta") if cached else None
    info = cached.get("info") if cached and need_players and type(wanted) is int else None
    if not info or not any(f.get("id") == wanted and f.get("inProgress") is False
                           for f in rows(info.get("fights"))):
        # Validate region, archive and quota before any tables or events. Fetch
        # the fight list and access metadata in one round trip, including live reads.
        previous = len(req.warnings)
        info = await get_report(req, code, (INFO if meta is None else "") + FIGHTS + (PLAYERS if need_players else ""))
        if meta is None:
            meta = {key: info.get(key) for key in ("archiveStatus", "region", "startTime")}
            status = obj(meta.get("archiveStatus"))
            if status.get("isArchived") and status.get("isAccessible") is not True:
                raise LogError("此战报已归档，当前公开接口不可读取。")
            if not chinese(meta):
                raise LogError("仅支持可确认属于国服的战报。")
        if previous == len(req.warnings):
            updates = {"meta": meta}
            if need_players and obj(info.get("masterData")).get("actors"):
                updates["info"] = info
            req.budget.put_report_cache(code, **updates)
        await req.preflight()
    return meta, info


async def analyze_report(req, report, fight, modes, player, *, expected=None, skill=""):
    code, wanted = parse_report(report, fight.strip())
    focus = tables.resolve_skill(skill)
    meta, info = await report_info(req, code, wanted, need_players=modes != ("progress",))
    try:
        fights, chosen = select_fights(info, wanted)
    except LogError:
        if expected is not None:
            return {"提示": "战报中未找到最佳成绩对应的场次，未自动复盘。"}
        raise
    if expected is not None:
        if chosen["encounterID"] != expected.encounter:
            return {"提示": "战报首领与最佳成绩不符，未自动复盘。"}
        if expected.difficulty is not None and chosen.get("difficulty") != expected.difficulty:
            return {"提示": "无法确认战报难度与最佳成绩一致，未自动复盘。"}
        if chosen.get("kill") is not True or chosen.get("inProgress"):
            return {"提示": "无法确认最佳成绩对应的场次已通关，未自动复盘。"}
    phases = {group.get("encounterID"): rows(group.get("phases")) for group in rows(info.get("phases"))}
    result = {"战报开始": timestamp(meta.get("startTime")), "战报": link(code), "模式": ",".join(modes)}
    if "progress" in modes:
        if wanted:
            fights = [f for f in fights if f["encounterID"] == chosen["encounterID"]
                      and f.get("difficulty") == chosen.get("difficulty")]
        result.update(progress(fights, phases))
        if len(modes) == 1:
            return result

    fid = chosen["id"]
    start, end = chosen["startTime"], chosen["endTime"]
    result.update(describe(chosen, phases))
    result["战报"] = link(code, fid)
    if not wanted:
        result["选择"] = "未指定场次，取最后一场首领战斗"
    if chosen.get("inProgress"):
        req.warnings.append("本场尚未上传完毕，数据仅反映当前进度。")
    cache_key = None
    if chosen.get("inProgress") is False and not req.warnings:
        cache_key = (code, fid, start, end, chosen["encounterID"], chosen.get("kill"))
    result_key = ("result", cache_key, modes, player.strip(), focus)
    reusable = cache_key and "progress" not in modes
    if reusable:
        cached = req.budget.cache.get(result_key)
        if cached is not None:
            return {**result, **cached}
    actors = tables.roster(info, chosen)
    details = None
    if not actors:
        fallback = await fetch_sections(
            req, code, {"details": f"details: playerDetails(fightIDs: [{fid}])"}, cache_key,
        )
        details = fallback.get("details")
        actors = tables.roster(info, chosen, details)
        if not actors:
            req.warnings.append("无法确认本场参战名单，已跳过个人统计。")
            return result
    selected = tables.select_actor(actors, player.strip())
    fields = selection(modes, chosen, selected, focus, include_details=details is None)
    data = await fetch_sections(req, code, fields, cache_key)
    if not data:
        return result
    if details is not None:
        data["details"] = details
    analysis = {}
    if "deaths" in data:
        deaths = tables.death_rows(data["deaths"], actors, start)
        relevant = [d for d in deaths if not selected or d["编号"] == selected]
        limit = 30 if "deaths" in modes else 5
        analysis["死亡总数" if not selected else "选手死亡数"] = len(relevant)
        analysis["死亡"] = [{k: v for k, v in d.items() if not k.startswith("_")} for d in relevant[:limit]]
        if len(relevant) > limit:
            analysis["死亡列表上限"] = limit
        if "deaths" in modes:
            analysis.update(await review_death(req, code, chosen, deaths, selected, actors))
    else:
        deaths = []
    if "overview" in modes or "healing" in modes:
        analysis.update(await team_report(req, code, chosen, data, modes, actors, selected, deaths))
    if "skills" in modes:
        analysis.update(await skill_report(req, code, chosen, data, actors, selected, focus))
    if reusable and not req.warnings and analysis:
        req.budget.cache.put(result_key, analysis, 1800)
    return {**result, **analysis}


async def team_report(req, code, chosen, data, modes, actors, selected, deaths):
    result = {}
    counts, aggregate = tables.penalties(data, actors)
    mp = tables.resources(data.get("resources"), actors)
    if "overview" in modes and aggregate:
        debuffs, _ = await events(req, code, chosen, "Debuffs", filter_expression=DEBUFF_FILTER)
        observed = tables.applications({"data": debuffs}, actors)
        for key, effects in observed.items():
            for effect, count in effects.items():
                counts.setdefault(key, {}).setdefault(effect, count)
        result["未归属减益汇总"] = aggregate
    missing = [k for k, a in actors.items() if a["job"] in tables.HEALERS and k not in mp
               and (selected is None or selected == k)]
    if "healing" in modes and missing:
        samples = await sample_healer_mp(req, code, chosen, missing)
        observed = tables.mp_samples({"data": samples}, {k: actors[k] for k in missing})
        if observed:
            mp.update(observed)
            result["蓝量提示"] = "受击采样仅反映采样点。"
    seconds = (chosen["endTime"] - chosen["startTime"]) / 1000
    members, pairs = tables.team(data, actors, seconds, deaths, counts, mp)
    if "overview" not in modes:
        members = [m for m in members if m["职能"] == "H"]
    if selected:
        members = [m for m in members if m["编号"] == selected]
    result.update({"队员": members, "双奶": pairs})
    return result


async def skill_report(req, code, fight, data, actors, selected, focus):
    casts, complete = [], False
    if not isinstance(focus, str):
        extra = f", sourceID: {selected}" if selected else ""
        casts, complete = await events(
            req, code, fight, "Casts", extra, pages=2, filter_expression=cast_filter(focus),
            first_page=obj(data.get("castPage")),
        )
    pots, pots_complete = [], False
    if focus in (None, "爆发药"):
        extra = f", abilityID: {tables.POTION_STATUS_ID}"
        if selected:
            extra += f", targetID: {selected}"
        pots, pots_complete = await events(
            req, code, fight, "Buffs", extra, pages=2, limit=200, first_page=obj(data.get("pots")),
        )
    return tables.skill_stats(
        {**data, "debuffs": data.get("enemyDebuffs")}, casts, actors, selected,
        fight["startTime"], fight["endTime"] - fight["startTime"], complete and not fight.get("inProgress"),
        pots=pots, pots_complete=pots_complete, focus=focus,
    )
