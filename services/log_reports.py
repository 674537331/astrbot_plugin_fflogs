"""One CN report at a time. Fetch metadata before tables, then only bounded detail."""

import re
from urllib.parse import parse_qs, urlsplit

from . import log_tables as tables
from .log_data import CODE, LogError, chinese, label, link, number, obj, rows, timestamp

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
    "skills": {"casts": "Casts", "buffs": "Buffs", "debuffs": "Debuffs"},
    "progress": {},
}
CAST_FILTER = (
    "type = 'cast' and ability.id in ("
    + ",".join(str(action_id) for action_id in tables.TRACKED_CAST_IDS)
    + ")"
)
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
                       "最后": describe(attempts[-1], phases)})
    return {"进度": result, "依据": "按首领和难度分组。优先通关，再比较整场剩余比例 fightPercentage（越低越远）。"
            "组内比例缺失或相同时按阶段、首领剩余血量和时长估计。进行中的场次不计入团灭。"}


def selection(mode, ids, selected, *, include_details=True):
    fields = []
    if mode in {"overview", "healing"}:
        fields.append(f"rankings(fightIDs: {ids}, playerMetric: rdps)")
        if mode == "healing":
            fields.append(f"hpsRankings: rankings(fightIDs: {ids}, playerMetric: hps)")
        if include_details:
            fields.append(f"details: playerDetails(fightIDs: {ids})")
    for alias, kind in SECTIONS[mode].items():
        extra = ""
        if mode == "skills" and selected:
            extra = f", sourceID: {selected}"
        if mode == "skills" and kind == "Debuffs":
            extra += ", hostilityType: Enemies"
        fields.append(f"{alias}: table(dataType: {kind}, fightIDs: {ids}{extra})")
    if mode == "skills":
        if selected:
            fields.append(
                f"food: table(dataType: Buffs, fightIDs: {ids}, "
                f"targetID: {selected}, abilityID: {tables.FOOD_STATUS_ID})"
            )
        pot_target = f", targetID: {selected}" if selected else ""
        fields.append(
            f"pots: events(fightIDs: {ids}, dataType: Buffs, "
            f"abilityID: {tables.POTION_STATUS_ID}, limit: 200{pot_target}) {{ data nextPageTimestamp }}"
        )
    return "\n".join(fields)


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
    return {"复盘对象": first["角色"], "死亡秒": first["秒"], "死前8秒": history,
            "说明": "仅复盘所选范围首次死亡，最多显示末 24 条。缺失血量或治疗不代表为零。"
                  "首死和最后一击不能单独证明团灭原因。"}


async def report_info(req, code, wanted, need_players):
    cached = req.budget.get_report_cache(code)
    meta = cached.get("meta") if cached else None
    if meta is None:
        meta = await get_report(req, code, INFO)
        status = obj(meta.get("archiveStatus"))
        # Client credentials (/api/v2/client) may report isAccessible=false even for live public logs.
        if status.get("isArchived") and status.get("isAccessible") is not True:
            raise LogError("此战报已归档，当前公开接口不可读取。")
        if not chinese(meta):
            raise LogError("仅支持可确认属于国服的战报。")
        req.budget.put_report_cache(code, meta=meta)
    await req.preflight()
    cached = req.budget.get_report_cache(code)
    # Only an explicitly requested, completed fight is stable. A new pull may
    # change both the last fight and progress for an already known boss.
    info = cached.get("info") if cached and need_players and type(wanted) is int else None
    if not info or not any(f.get("id") == wanted and f.get("inProgress") is False
                           for f in rows(info.get("fights"))):
        info = await get_report(req, code, FIGHTS + (PLAYERS if need_players else ""))
        if need_players and obj(info.get("masterData")).get("actors"):
            req.budget.put_report_cache(code, info=info)
    return meta, info


async def analyze_report(req, report, fight="", mode="", player="", *, expected=None):
    code, wanted = parse_report(report, fight.strip())
    mode = mode.strip().lower() or "overview"
    if mode not in SECTIONS:
        raise LogError("mode 仅支持 overview、progress、deaths、healing、skills。")
    meta, info = await report_info(req, code, wanted, need_players=mode != "progress")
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
    result = {"战报开始": timestamp(meta.get("startTime")), "战报": link(code), "模式": mode}
    if mode == "progress":
        if wanted:
            fights = [f for f in fights if f["encounterID"] == chosen["encounterID"]
                      and f.get("difficulty") == chosen.get("difficulty")]
        result.update(progress(fights, phases))
        return result

    fid = chosen["id"]
    start, end = chosen["startTime"], chosen["endTime"]
    duration = end - start
    result.update(describe(chosen, phases))
    result["战报"] = link(code, fid)
    if not wanted:
        result["选择"] = "未指定场次，取最后一场首领战斗"
    if chosen.get("inProgress"):
        req.warnings.append("本场尚未上传完毕，数据仅反映当前进度。")
    actors = tables.roster(info, chosen)
    details = None
    if not actors:
        fallback = await get_report(req, code, f"details: playerDetails(fightIDs: [{fid}])", optional=True)
        details = fallback.get("details")
        actors = tables.roster(info, chosen, details)
        if not actors:
            req.warnings.append("无法确认本场参战名单，已跳过个人统计。")
            return result
    selected = tables.select_actor(actors, player.strip())
    fields = selection(mode, [fid], selected, include_details=details is None)
    data = await get_report(req, code, fields, optional=True)
    if not data:
        return result
    if details is not None:
        data = {**data, "details": details}
    for field, kind in SECTIONS[mode].items():
        if obj(data.get(field)).get("data") is None:
            req.warnings.append(f"{kind} 表不可用。")
    if mode == "skills":
        extra = f", sourceID: {selected}" if selected else ""
        casts, complete = await events(
            req, code, chosen, "Casts", extra, pages=2, filter_expression=CAST_FILTER
        )
        potion_filter = f", abilityID: {tables.POTION_STATUS_ID}"
        if selected:
            potion_filter += f", targetID: {selected}"
        pots, pots_complete = await events(
            req, code, chosen, "Buffs", potion_filter, pages=2, limit=200, first_page=obj(data.get("pots")),
        )
        result.update(tables.skill_stats(data, casts, actors, selected, start, duration, complete,
                                         pots=pots, pots_complete=pots_complete))
        return result

    deaths = tables.death_rows(data.get("deaths"), actors, start)
    result["死亡"] = [{k: v for k, v in d.items() if not k.startswith("_")} for d in deaths[:30]]
    if len(deaths) > 30:
        req.warnings.append("死亡列表仅展示前 30 次。")
    if mode == "deaths":
        result.update(await review_death(req, code, chosen, deaths, selected, actors))
        return result
    counts, aggregate = tables.penalties(data, actors)
    mp = tables.resources(data.get("resources"), actors)
    if mode == "overview" and aggregate:
        debuffs, _ = await events(req, code, chosen, "Debuffs", filter_expression=DEBUFF_FILTER)
        observed = tables.applications({"data": debuffs}, actors)
        for key, effects in observed.items():
            for effect, count in effects.items():
                counts.setdefault(key, {}).setdefault(effect, count)
        result["未归属减益汇总"] = aggregate
    missing_healers = [k for k, a in actors.items() if a["job"] in tables.HEALERS and k not in mp]
    if mode == "healing" and missing_healers:
        samples = await sample_healer_mp(req, code, chosen, missing_healers)
        for k, values in tables.mp_samples({"data": samples}, actors).items():
            mp.setdefault(k, values)
        req.warnings.append("MP 仅反映可用资源表或受击采样，不代表全程蓝量。")
    members, pairs = tables.team(data, actors, duration / 1000, deaths, counts, mp)
    if mode == "healing":
        members = [m for m in members if m["职业"] in tables.HEALERS]
    result.update({"队员": members, "双奶": pairs,
                   "说明": "分位来自本场公开排名，团灭或未排名时可能缺失。HPS 按本场时长估算。"
                         "缺失字段不是零。死亡、过量率和减益次数不足以单独判定责任。"})
    return result
