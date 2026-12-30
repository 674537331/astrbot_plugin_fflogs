"""Project FFLogs JSON tables onto explicit report-local actor IDs and safe fields."""

from collections import Counter

from .fflogs import JOB_MAP
from .log_data import LogError, label, number, obj, rows
from .rankings import percentile

HEALERS = {"WhiteMage", "Scholar", "Astrologian", "Sage", "白魔", "学者", "占星", "贤者"}
PENALTIES = {
    "伤害降低": ("伤害降低", "damage down"),
    "易伤": ("受伤加重", "易伤", "vulnerability up"),
    "衰弱": ("衰弱", "weakness"),
    "濒死": ("濒死", "brink of death"),
}


def table_rows(value, *keys):
    data = obj(value).get("data", value)
    if isinstance(data, list):
        return rows(data)
    for key in (*keys, "entries"):
        if isinstance(obj(data).get(key), list):
            return rows(data[key])
    return []


def ability(event):
    value = event.get("ability") or event.get("killingBlow") or event.get("abilityName")
    return label(obj(value).get("name") or value) or label(event.get("name"))


def actor_name(actors, actor_id):
    return actors.get(actor_id, {}).get("name", "") if type(actor_id) is int else ""


def identify(actors, row, *, target=False):
    # Report rankings use global character IDs, distinct from combat actor IDs.
    other = obj(row.get("target"))
    key = row.get("targetID") or other.get("id")
    if not target:
        key = key or row.get("id")
    if type(key) is int and key in actors:
        return key
    name = label(other.get("name") or row.get("targetName") or row.get("name"))
    matches = [k for k, a in actors.items() if name and a["name"] == name]
    return matches[0] if len(matches) == 1 else None


def roster(report, fight, details=None):
    all_actors = rows(obj(report.get("masterData")).get("actors"))
    ids = fight.get("friendlyPlayers")
    participants = {i for i in ids if type(i) is int} if isinstance(ids, list) else set()
    if details is not None:
        groups = obj(obj(details).get("data")).get("playerDetails")
        players = [p for group in obj(groups).values() for p in rows(group) if type(p.get("id")) is int]
        confirmed = {p["id"] for p in players}
        participants = participants & confirmed if participants else confirmed
        # Prefer masterData when present, otherwise keep a named player from
        # fight-scoped details. A whole-report actor alone never proves attendance.
        all_actors = [dict(p, subType=p.get("type")) for p in players if label(p.get("name"))] + all_actors
    return {
        a["id"]: {"name": label(a.get("name")), "job": label(a.get("subType")),
                  "server": label(a.get("server"))}
        for a in all_actors if type(a.get("id")) is int and a["id"] in participants
    }


def select_actor(actors, player):
    if not player:
        return None
    matches = [
        k for k, a in actors.items()
        if player in {a["name"], str(k), a["name"] + "@" + a["server"]}
    ]
    if len(matches) != 1:
        raise LogError("未唯一匹配本场玩家，请核对名字，重名时用 角色名@服务器 或本场队员编号。")
    return matches[0]


def ranking_rows(report, actors):
    details = obj(obj(obj(report.get("details")).get("data")).get("playerDetails"))
    by_guid = {}
    for group in details.values():
        for d in rows(group):
            aid = identify(actors, d)
            if aid and type(d.get("guid")) is int:
                by_guid[d["guid"]] = aid
    individual, pairs = {}, []

    def resolve(entry, suffix=""):
        code = entry.get("id" + suffix)
        if type(code) is int and code in by_guid:
            return by_guid[code]
        name = label(entry.get("name" + suffix))
        job = label(entry.get("class" + suffix) or entry.get("spec" + suffix))
        matches = [k for k, a in actors.items() if (name and a["name"] == name)
                   or (not name and job and a["job"] == job)]
        return matches[0] if len(matches) == 1 else None

    def collect(field, pct_key, amount_key=None, *, include_pairs=False):
        data = obj(report.get(field)).get("data")
        if data is None:
            return
        for block in rows(data) or [obj(data)]:
            for group in obj(block.get("roles")).values():
                for rank in rows(obj(group).get("characters")):
                    key = resolve(rank)
                    pct = percentile(rank.get("rankPercent"))
                    amount = number(rank, "amount")
                    if rank.get("id_2") is not None or rank.get("class_2"):
                        if include_pairs and rank.get("class") in HEALERS and rank.get("class_2") in HEALERS:
                            pairs.append({"成员": [actor_name(actors, key), actor_name(actors, resolve(rank, "_2"))],
                                          "合计rDPS": amount, "双奶分位": pct})
                    elif key:
                        target = individual.setdefault(key, {})
                        if amount_key:
                            target[amount_key] = amount
                        target[pct_key] = pct

    collect("rankings", "rDPS分位", "rDPS", include_pairs=True)
    collect("hpsRankings", "HPS分位")
    return individual, pairs


def healing(row, seconds):
    effective = number(row, "total", "effectiveHealing", "amount")
    over = number(row, "overheal", "overhealing", "overHeal")
    shield = number(row, "totalAbsorbed", "absorbed", "absorb", "shielding")
    # Absorbs may already be included in the reported total.
    result = {"有效治疗": effective, "过量治疗": over, "护盾吸收": shield}
    if effective is not None and seconds > 0:
        result["HPS"] = round(effective / seconds, 1)
        if effective and shield is not None and shield <= effective:
            result["护盾占有效治疗%"] = round(100 * shield / effective, 1)
    if over is not None and effective is not None and over + effective:
        result["过量占比%"] = round(100 * over / (effective + over), 1)
    return result


def resources(table, actors):
    values = {}
    for row in table_rows(table, "series"):
        actor = identify(actors, row)
        if not actor:
            continue
        for mp in [row, *rows(row.get("resources"))]:
            kind = label(mp.get("resourceType") or mp.get("resourceName") or mp.get("type")).lower()
            if kind not in {"mana", "mp", "魔力", "魔法值"}:
                continue
            values[actor] = {"最低MP": number(mp, "min", "minimum", "minValue"),
                             "结束MP": number(mp, "end", "last", "endValue"),
                             "恢复MP": number(mp, "gained", "gain", "totalGain"),
                             "消耗MP": number(mp, "spent", "used", "totalSpent")}
    return {k: v for k, v in values.items() if any(i is not None for i in v.values())}


def mp_samples(page, actors):
    samples = {}
    for event in rows(obj(page).get("data")):
        key = event.get("targetID")
        if type(key) is not int or key not in actors or actors[key]["job"] not in HEALERS:
            continue
        value = number(obj(event.get("targetResources")), "mp", "mana")
        if value is not None:
            samples.setdefault(key, []).append(value)
    return {k: {"受击采样最低MP": min(v), "末次采样MP": v[-1], "采样数": len(v)}
            for k, v in samples.items()}


def penalty(name):
    return next((k for k, words in PENALTIES.items() if any(w in name.lower() for w in words)), None)


def penalties(report, actors):
    counts = {}
    unknown = []
    for aura in table_rows(report.get("debuffs"), "auras"):
        kind = penalty(ability(aura))
        if not kind:
            continue
        target = identify(actors, aura, target=True)
        count = number(aura, "totalUses", "count", "uses")
        if target and count is not None:
            counts.setdefault(target, Counter())[kind] += count
        else:
            unknown.append({"状态": kind, "全队次数": count})
    return counts, unknown


def applications(page, actors):
    counts = {}
    for event in rows(obj(page).get("data")):
        kind = penalty(ability(event))
        if kind and event.get("type") in ("applydebuff", "applydebuffstack"):
            key = identify(actors, event, target=True)
            if key:
                counts.setdefault(key, Counter())[kind] += 1
    return counts


def team(report, actors, seconds, deaths, counts, mp):
    rankings, pairs = ranking_rows(report, actors)
    heals = {}
    for row in table_rows(report.get("healing")):
        actor = identify(actors, row)
        if actor:
            heals[actor] = healing(row, seconds)
    damage = {identify(actors, r): number(r, "total", "amount")
              for r in table_rows(report.get("damage"))}
    died = Counter(d["编号"] for d in deaths)
    healers = [k for k, a in actors.items() if a["job"] in HEALERS]
    total = None
    if len(healers) == 2 and all(heals.get(k, {}).get("有效治疗") is not None for k in healers):
        total = sum(heals[k]["有效治疗"] for k in healers)
    members = []
    for key, actor in actors.items():
        job = actor["job"]
        role = "H" if job in HEALERS else "T" if job in TANKS.split() else "D"
        amount = damage.get(key)
        members.append({
            "职能": role, "DPS": amount / seconds if amount is not None and seconds else None,
            "双奶有效治疗占比%": 100 * heals[key]["有效治疗"] / total if total and role == "H" else None,
            "编号": key, "角色": actor["name"], "职业": JOB_MAP.get(job, job),
            **rankings.get(key, {}), **(heals.get(key, {}) if role == "H" else {}),
            "死亡次数": died[key] if obj(report.get("deaths")).get("data") is not None else None,
            "减益次数": dict(counts[key]) if key in counts else None, **mp.get(key, {}),
        })
    members.sort(key=lambda row: "THD".index(row["职能"]))
    return members, pairs


def death_rows(table, actors, start):
    result = []
    for entry in table_rows(table, "deaths"):
        at = number(entry, "timestamp", "time")
        key = identify(actors, entry)
        if at is None:
            continue
        cause = entry.get("killingBlow") or entry.get("ability")
        source = (label(obj(entry.get("source")).get("name") or entry.get("sourceName"))
                  or actor_name(actors, entry.get("sourceID")))
        result.append({
            "编号": key, "角色": actor_name(actors, key) or label(entry.get("name")),
            "秒": round((at - start) / 1000, 3),
            "致死技": label(obj(cause).get("name") or cause) or label(entry.get("abilityName")),
            "来源": source,
            "伤害": number(entry, "killingBlowAmount", "amount"),
            "溢出": number(entry, "overkill"),
            "_time": at, "_events": rows(entry.get("events")),
        })
    return sorted(result, key=lambda d: d["_time"])


def _settled(events, target, when, start):
    """Match a snapshot to at most one settlement, never collapse actual multi-hits."""
    actual, snapshots = [], []
    for event in events:
        at = number(event, "timestamp", "time")
        if at is None or not max(start, when - 8000) <= at <= when:
            continue
        if target and event.get("targetID") not in (None, target):
            continue
        kind = event.get("type")
        if kind in ("damage", "heal", "absorbed", "absorb"):
            actual.append(event)
        elif kind in ("calculateddamage", "calculatedheal"):
            snapshots.append(event)

    unmatched = set(range(len(actual)))
    snapshots.sort(key=lambda row: (row.get("packetID") is None, number(row, "timestamp", "time")))
    for snap in snapshots:
        kind = snap["type"].removeprefix("calculated")
        ts = number(snap, "timestamp", "time")
        matches = []
        for i in unmatched:
            event = actual[i]
            if event["type"] != kind or event.get("sourceID") != snap.get("sourceID"):
                continue
            delta = number(event, "timestamp", "time") - ts
            if event.get("targetID", target) != snap.get("targetID", target):
                continue
            if snap.get("packetID") is not None and event.get("packetID") is not None:
                if snap["packetID"] == event["packetID"]:
                    matches.append((0, abs(delta), i))
                continue
            # Without a packet ID a snapshot cannot explain an earlier hit.
            if not 0 <= delta <= 2000 or (delta and snap.get("amount") != event.get("amount")):
                continue
            if (ability_id(snap) or ability(snap)) == (ability_id(event) or ability(event)):
                matches.append((1, delta, i))
        if matches:
            _, _, index = min(matches)
            unmatched.remove(index)
            # Preserve damage fields available only on the snapshot, never its HP.
            event = actual[index]
            actual[index] = {**{k: snap[k] for k in ("unmitigatedAmount", "absorbed") if k in snap}, **event}
        else:
            actual.append(snap)
    return actual


def death_history(events, target, when, start, actors=None):
    lines = []
    for event in _settled(events, target, when, start):
        at = number(event, "timestamp", "time")
        kind = event["type"]
        info = obj(event.get("targetResources"))
        source = label(obj(event.get("source")).get("name") or event.get("sourceName"))
        if not source and actors:
            source = actor_name(actors, event.get("sourceID"))
        lines.append({"距死亡秒": round((at - when) / 1000, 3), "事件": kind,
                      "技能": ability(event), "数值": number(event, "amount"),
                      "未减伤": number(event, "unmitigatedAmount"),
                      "溢出": number(event, "overkill"),
                      "吸收": number(event, "absorbed"), "过量": number(event, "overheal"),
                      "生命": number(info, "hitPoints", "hp") if info else number(event, "hitPoints", "hp"),
                      "最大生命": number(info, "maxHitPoints", "maxHP"),
                      "来源": source})
    return sorted(lines, key=lambda r: r["距死亡秒"])


def death_summary(history, cause, reported_overkill=None):
    """Summarize all observed rows before trimming the displayed timeline."""
    damage = [r for r in history if r["事件"] in {"damage", "calculateddamage"}]
    heals = [r for r in history if r["事件"] in {"heal", "calculatedheal"}]
    absorbs = [r for r in history if r["事件"] in {"absorb", "absorbed"}]
    summary = {}
    for key, group, field in (("承伤", damage, "数值"), ("有效治疗", heals, "数值"),
                              ("护盾吸收", damage, "吸收")):
        values = [r[field] for r in group if r[field] is not None]
        if key == "护盾吸收" and not any(values) and absorbs:
            values = [r["数值"] for r in absorbs if r["数值"] is not None]
        if values:
            summary[key] = sum(values)
    if any(r["事件"].startswith("calculated") for r in history):
        summary["含快照回退"] = True
    if len(history) > 24:
        summary["仅展示末条数"] = 24
    if not damage:
        return summary
    hit = damage[-1]
    if (hit["事件"] != "damage" or hit["距死亡秒"] < -1
            or not (hit["溢出"] or (cause and hit["技能"] == cause))):
        return summary
    before = next((r for r in reversed(history) if r["距死亡秒"] < hit["距死亡秒"]
                   and r["生命"] is not None and r["最大生命"] and r["事件"] in ("damage", "heal")), None)
    if before:
        summary["末击前采样血量%"] = before["生命"] * 100 / before["最大生命"]
        summary["采样距死亡秒"] = before["距死亡秒"]
    # Sparse damage events omit zero absorption/overkill. Never attribute an
    # independent shield event to a specific hit using a timestamp alone.
    raw = hit["未减伤"]
    ambiguous = not hit["吸收"] and any(r["距死亡秒"] == hit["距死亡秒"] for r in absorbs)
    if raw and hit["数值"] is not None and not ambiguous:
        overkill = hit["溢出"] if hit["溢出"] is not None else reported_overkill
        taken = hit["数值"] + (hit["吸收"] or 0) + (overkill or 0)
        if taken <= raw:
            summary["末击估算减伤%"] = (raw - taken) * 100 / raw
    return summary


# PvE base recasts are an upper-bound reference, not evidence of a missed use.
# job list is used only when a complete single-player cast stream confirms zero.
TANKS = "Paladin Warrior DarkKnight Gunbreaker"
SKILLS = {
    7535: ("雪仇", "Reprisal", 60, TANKS),
    7549: ("牵制", "Feint", 90, "Monk Dragoon Ninja Samurai Reaper Viper"),
    7560: ("昏乱", "Addle", 90, "BlackMage Summoner RedMage Pictomancer"),
    188: ("野战治疗阵", "Sacred Soil", 30, "Scholar"),
    25868: ("疾风怒涛之计", "Expedient", 120, "Scholar"),
    16538: ("异想的幻光", "Fey Illumination", 120, "Scholar"),
    24298: ("坚角清汁", "Kerachole", 30, "Sage"),
    24310: ("整体论", "Holos", 120, "Sage"),
    24311: ("泛输血", "Panhaima", 120, "Sage"),
    16536: ("节制", "Temperance", 120, "WhiteMage"),
    3613: ("命运之轮", "Collective Unconscious", 60, "Astrologian"),
    7385: ("武装戍卫", "Passage of Arms", 120, "Paladin"),
    3540: ("圣光幕帘", "Divine Veil", 90, "Paladin"),
    7388: ("摆脱", "Shake It Off", 90, "Warrior"),
    16471: ("暗黑布道", "Dark Missionary", 90, "DarkKnight"),
    16160: ("光之心", "Heart of Light", 90, "Gunbreaker"),
    7405: ("行吟", "Troubadour", 90, "Bard"),
    16889: ("策动", "Tactician", 90, "Machinist"),
    2887: ("武装解除", "Dismantle", 120, "Machinist"),
    16012: ("防守之桑巴", "Shield Samba", 90, "Dancer"),
    25857: ("抗死", "Magick Barrier", 120, "RedMage"),
    34686: ("油性坦培拉涂层", "Tempera Grassa", 90, "Pictomancer"),
    65: ("真言", "Mantra", 90, "Monk"),
    7436: ("连环计", "Chain Stratagem", 120, "Scholar"),
    16552: ("占卜", "Divination", 120, "Astrologian"),
    3557: ("战斗连祷", "Battle Litany", 120, "Dragoon"),
    7396: ("义结金兰", "Brotherhood", 120, "Monk"),
    118: ("战斗之声", "Battle Voice", 120, "Bard"),
    25785: ("光明神的最终乐章", "Radiant Finale", 110, "Bard"),
    16196: ("技巧舞步结束", "Quadruple Technical Finish", 120, "Dancer"),
    7520: ("鼓励", "Embolden", 120, "RedMage"),
    24405: ("神秘环", "Arcane Circle", 120, "Reaper"),
    25801: ("灼热之光", "Searing Light", 120, "Summoner"),
    34675: ("星空构想", "Starry Muse", 120, "Pictomancer"),
    36957: ("介毒之术", "Dokumori", 120, "Ninja"),
}
FINISH_STEPS = {16004: 0, 16193: 1, 16194: 2, 16195: 3, 16196: 4}
# Legacy / alternate action IDs that share the same cooldown slot.
SKILL_ALIASES = {
    **{code: 16196 for code in FINISH_STEPS if code != 16196},
    2248: 36957,   # Mug (pre-7.0 / synced) -> Dokumori
}
TRACKED_CAST_IDS = tuple(sorted((*SKILLS, *SKILL_ALIASES)))
# FFLogs encodes FFXIV status IDs as 1_000_000 + in-game Status ID.
FOOD_STATUS_ID = 1000048
POTION_STATUS_ID = 1000049
STATUS_SKILLS = {
    FOOD_STATUS_ID: "食物", POTION_STATUS_ID: "爆发药",
    1000102: 65, 1000141: 118, 1000299: 188, 1000317: 16538,
    1000786: 3557, 1000849: 3613, 1000860: 2887, 1001176: 7385,
    1001185: 7396, 1001193: 7535, 1001195: 7549, 1001203: 7560,
    1001221: 7436, 1001239: 7520, 1001297: 7520, 1001362: 3540,
    1001457: 7388, 1001822: 16196, 1001826: 16012, 1001839: 16160,
    1001873: 16536, 1001875: 16538, 1001878: 16552, 1001894: 16471,
    1001934: 7405, 1001951: 16889, 1002174: 7396, 1002599: 24405,
    1002613: 24311, 1002618: 24298, 1002703: 25801, 1002707: 25857,
    1002711: 25868, 1002712: 25868, 1002964: 25785, 1003003: 24310,
    1003365: 24310, 1003685: 34675, 1003687: 34686, 1003849: 36957,
}
SKILL_NAMES = {name.lower(): k for k, values in SKILLS.items() for name in values[:2]}
SKILL_NAMES.update({
    "怒涛之计": 25868, "疾风之计": 25868, "desperate measures": 25868, "expedience": 25868,
    "炽天的幻光": 16538, "seraphic illumination": 16538,
    "整体盾": 24310, "holosakos": 24310,
    "泛输血【效果】": 24311, "panhaimatinon": 24311,
    "命运之轮【效果】": 3613, "wheel of fortune": 3613,
    "武装": 7385, "arms up": 7385,
    "圣光幕帘【效果】": 3540,
    "义结金兰：攻击": 7396, "义结金兰：斗气": 7396, "meditative brotherhood": 7396,
    "技巧舞步结束": 16196, "四色技巧舞步结束": 16196, "technical finish": 16196,
    "神秘纹": 24405,
    "星空": 34675,
    "夺取": 36957, "mug": 36957,
})
MEDICINE = ("medicated", "tincture", "gemdraught", "potion", "强化药", "宝药", "幻药", "药汤", "爆发药")
FOOD = ("well fed", "进食", "食事")


def ability_id(row):
    return number(row, "abilityGameID", "guid") or number(obj(row.get("ability")), "guid", "id")


def skill_id(row):
    code = ability_id(row)
    if code in SKILLS:
        return code
    if code in SKILL_ALIASES:
        return SKILL_ALIASES[code]
    if code in STATUS_SKILLS:
        return STATUS_SKILLS[code]
    name = ability(row).lower()
    if any(s in name for s in MEDICINE):
        return "爆发药"
    if any(s in name for s in FOOD):
        return "食物"
    return SKILL_NAMES.get(name)


RAID_BUFFS = {7436, 16552, 3557, 7396, 118, 25785, 16196, 7520, 24405, 25801, 34675, 36957}


def resolve_skill(value):
    if not value.strip():
        return None
    key = value.strip().lower()
    action = {"土阵": 188, "罩子": (188, 24298), "学者罩子": 188, "贤者罩子": 24298,
              "药": "爆发药", "食物": "食物",
              "技巧舞步": 16196, "桑巴": 16012, "疾风": 25868}.get(key) or skill_id({"name": key})
    if action is None:
        raise LogError("未收录该技能，请指定关键团减、团辅、食物或爆发药。")
    return action


def matches_skill(action, focus):
    if isinstance(focus, tuple):
        return action in focus
    return focus is None or action == focus


def skill_stats(report, events, actors, selected, start, duration, complete, *, pots, pots_complete, focus=None):
    counts, times = {}, {}
    steps = {}
    for cast in table_rows(report.get("casts")):
        key = selected or identify(actors, cast)
        for item in rows(cast.get("abilities")) or ([cast] if selected else []):
            action = skill_id(item)
            count = number(item, "total", "uses", "count")
            if action and key and count is not None:
                counts[key, action] = counts.get((key, action), 0) + count
    for event in [*events, *pots]:
        kind = event.get("type")
        action = skill_id(event)
        if kind == "cast":
            key = event.get("sourceID")
        elif kind == "applybuff" and action == "爆发药":
            key = event.get("targetID") or event.get("sourceID")
        else:
            continue
        at = number(event, "timestamp")
        if (type(key) is int and key in actors and (not selected or selected == key)
                and action and at is not None):
            sec = round((at - start) / 1000, 2)
            points = times.setdefault((key, action), [])
            if action == "爆发药" and any(abs(sec - prev) <= 2.0 for prev in points):
                continue
            points.append(sec)
            if action == 16196:
                steps.setdefault(key, {})[sec] = FINISH_STEPS.get(ability_id(event))
    for points in times.values():
        points.sort()
    if complete and (selected or isinstance(focus, (int, tuple))):
        for key, actor in actors.items():
            if selected and selected != key:
                continue
            for action, (_, _, _, jobs) in SKILLS.items():
                if actor["job"] in jobs.split() and matches_skill(action, focus):
                    counts.setdefault((key, action), 0)
    for key, points in times.items():
        stream_complete = pots_complete if key[1] == "爆发药" else complete
        if stream_complete or key not in counts:
            counts[key] = len(points)
    out = []
    for (key, action), uses in counts.items():
        if not matches_skill(action, focus):
            continue
        if not uses and not (pots_complete if action == "爆发药" else complete):
            continue
        name, _, recast, _ = SKILLS.get(action, (action, "", 0, ""))
        category = action if isinstance(action, str) else "团辅" if action in RAID_BUFFS else "团减"
        out.append({"类别": category, "角色": actor_name(actors, key), "技能": name, "次数": uses,
                    "施放秒": times.get((key, action), [])[:20], "冷却秒": recast or None,
                    "理论上限": int((duration - 1) // (1000 * recast)) + 1 if recast else None})
        if action == 16196 and key in steps:
            out[-1]["完成步数"] = [steps[key][sec] for sec in out[-1]["施放秒"]]
    out.sort(key=lambda r: ({"团减": 0, "团辅": 1}.get(r["类别"], 2), r["技能"], r["角色"]))
    buffs, seen_buffs = [], set()
    for field in ("buffs", "food", "debuffs"):
        for row in table_rows(report.get(field), "auras"):
            action = skill_id(row)
            if not action or not matches_skill(action, focus):
                continue
            uptime = number(row, "totalUptime", "uptime")
            uses = number(row, "totalUses", "uses")
            status_name = ability(row)
            dedup = (action, uses, uptime, row.get("targetID"), row.get("sourceID"))
            if dedup in seen_buffs:
                continue
            seen_buffs.add(dedup)
            buffs.append({"状态": status_name, "应用次数": uses,
                          "覆盖秒": uptime / 1000 if uptime is not None else None,
                          "覆盖率%": round(uptime * 100 / duration, 2)
                          if uptime is not None and uptime <= duration else None})
    result = {"关键技能": out, "状态汇总": buffs[:40]}
    if len(buffs) > 40 or any(len(points) > 20 for points in times.values()):
        result["技能提示"] = "每技能最多列前20次，状态最多40行。"
    elif not out and not buffs:
        result["技能提示"] = "未查到对应记录，无法确认是否使用。"
    elif out:
        result["技能提示"] = "时间相对开怪，基础冷却上限不代表漏交。"
    return result
