"""FFLogs encounter catalogue. Only numeric API IDs are used in ranking queries."""

import re
from collections import Counter
from dataclasses import dataclass, replace

from . import raids
from .raids import FIGHTS, Fight, normalize

QUERY = """
query DutyDirectory {
  worldData {
    expansions {
      id name
      zones {
        id name
        difficulties { id name sizes }
        encounters { id name }
      }
    }
  }
}
"""

TITLES = {
    2: ("重生之境", "A Realm Reborn"),
    3: ("苍穹之禁城", "Heavensward"),
    4: ("红莲之狂潮", "Stormblood"),
    5: ("暗影之逆焰", "Shadowbringers"),
    6: ("晓月之终途", "Endwalker"),
    7: ("金曦之遗辉", "Dawntrail"),
}
VERSIONS = {normalize(s): n for n, names in TITLES.items() for s in names}
# Fallback only. Old ultimates have separate original and legacy ranking zones.
LEGACY = {**raids.ULT_VERSIONS, 44: 6, 49: 6, 54: 6}
PAGE_SIZE = 12
SIZE_FILTER = re.compile(r"(\d{1,3})人(?:本)?")
# Only generic category names span expansions. Keep tier and duty aliases specific.
CATEGORY_ALIASES = {
    normalize(alias): kind
    for kind, aliases in (
        ("绝本", (*raids.GROUPS[raids.ULTIMATE], "绝境战")),
        ("零式", ("savage",)),
        ("极神", raids.GROUPS[raids.EXTREME]),
        ("幻巧", raids.GROUPS[raids.UNREAL]),
        ("异闻", ("criterion",)),
        ("诛灭", raids.GROUPS[raids.CHAOTIC]),
    )
    for alias in aliases
}


def browse_only(key):
    return key == "其他" or SIZE_FILTER.fullmatch(key) is not None


@dataclass(frozen=True)
class Entry:
    fight: Fight
    expansion: str
    zone_name: str
    sizes: tuple[int, ...]
    kind: str


def version(title):
    key = normalize(title)
    if re.fullmatch(r"[1-9]\d?\.x", key):
        return int(key[:-2])
    return VERSIONS.get(key)


def heading(title):
    n = version(title)
    return f"{n}.x {TITLES[n][0]}" if n in TITLES else title


def category(fight):
    if fight.difficulty:
        return "零式"
    if fight.group == raids.ULTIMATE:
        return "绝本"
    return fight.group.removeprefix("7.x ")


def fallback(f):
    size = 24 if f.group == raids.CHAOTIC else 48 if f.group in (raids.BLOOD, raids.MAGIC) else 8
    return Entry(f, TITLES[LEGACY.get(f.zone, 7)][0], f.group, (size,), category(f))


def valid_id(value):
    return type(value) is int and 0 < value <= 2147483647


def build(expansions):
    """Enrich the stable aliases by (zone, encounter), then include new entries."""
    if not isinstance(expansions, list) or not expansions:
        raise ValueError("empty FFLogs directory")
    fixed = {(f.zone, f.encounter): f for f in FIGHTS}
    side = {(f.zone, f.encounter): f for f in raids.optional_fights(expansions)}
    rows = {}
    for exp in expansions:
        title = (exp.get("name") or "").strip()
        if not title:
            title = "Dawntrail" if raids.is_dawntrail(exp) else f"资料片 {exp.get('id', '?')}"
        for zone in exp.get("zones") or []:
            zid = zone.get("id")
            label = (zone.get("name") or "").strip()
            if not valid_id(zid) or not label:
                continue
            difficulties = zone.get("difficulties") or []
            sizes = tuple(sorted({
                s for d in difficulties for s in d.get("sizes") or [] if valid_id(s)
            }))
            savage = any(d.get("id") == raids.SAVAGE_DIFFICULTY_ID for d in difficulties)
            for boss in zone.get("encounters") or []:
                eid = boss.get("id")
                name = (boss.get("name") or "").strip()
                if not valid_id(eid) or not name:
                    continue
                key = (zid, eid)
                f = fixed.get(key) or side.get(key)
                if f:
                    f = replace(f, aliases=(*f.aliases, name))
                    kind = category(f)
                else:
                    group = f"{heading(title)} · {label}"
                    kind = classify(label, name, difficulties, savage)
                    f = Fight(
                        name, zid, eid, group,
                        savage=savage and kind == "零式", ultimate=kind == "绝本",
                    )
                if kind == "异闻":
                    f = replace(f, ranking_difficulty=criterion_difficulty(difficulties))
                rows[key] = Entry(f, title, label, sizes, kind)
    if not rows:
        raise ValueError("no usable FFLogs encounters")
    for key, fight in fixed.items():
        if key not in rows:
            rows[key] = fallback(fight)
    # Results are keyed by display name. Keep separate variants apart while
    # preserving intentional merging of the original and legacy ultimate ranks.
    counts = Counter(e.fight.name for e in rows.values())
    for key, entry in rows.items():
        f = entry.fight
        if key not in fixed and counts[f.name] > 1:
            f = replace(f, name=f"{f.name} [{f.zone}/{f.encounter}]", aliases=(f.name,))
            rows[key] = replace(entry, fight=f)
    return list(rows.values())


def criterion_difficulty(difficulties):
    # Omitting difficulty selects the highest difficulty, including Criterion Savage.
    choices = {d["id"]: (d.get("name") or "").casefold()
               for d in difficulties if valid_id(d.get("id"))}
    if len(choices) < 2:
        return None
    for did, title in choices.items():
        if any(s in title for s in ("criterion", "异闻", "異聞")) and not any(
            s in title for s in ("savage", "零式")
        ):
            return did
    return 100 if 100 in choices and 101 in choices else None


def classify(label, name, difficulties, savage):
    text = " ".join([label, name, *(d.get("name") or "" for d in difficulties)]).casefold()
    for group, words in (
        ("异闻", ("criterion", "异闻", "異聞", "another sil'dihn subterrane",
                "another mount rokkon", "another aloalo island")),
        ("绝本", ("ultimate", "绝境", "絕境")),
        ("幻巧", ("unreal", "幻巧")),
        ("极神", ("extreme", "极神", "极讨伐", "极蛮神")),
        ("诛灭", ("chaotic", "诛灭")),
    ):
        if any(word in text for word in words):
            return group
    if savage or "savage" in text or "零式" in text:
        return "零式"
    return "其他"


def matches_version(entry, key):
    n = version(entry.expansion)
    return key == normalize(entry.expansion) or (
        n is not None and (VERSIONS.get(key) == n or key in (f"{n}.x", f"{n}x", f"{n}.0"))
    )


def select(entries, query):
    key = normalize(query)
    if not key:
        return []
    if key in raids.ALL_7:
        key = "7.x"
    by_version = [e for e in entries if matches_version(e, key)]
    if by_version:
        return by_version
    size = SIZE_FILTER.fullmatch(key)
    if size:
        return [e for e in entries if int(size[1]) in e.sizes]
    key = CATEGORY_ALIASES.get(key, key)
    by_kind = [e for e in entries if normalize(e.kind) == key]
    if by_kind:
        return by_kind
    zones = [e for e in entries if normalize(e.zone_name) == key]
    if zones:
        return zones
    if re.fullmatch(r"\d+/\d+", key):
        return [e for e in entries if key == f"{e.fight.zone}/{e.fight.encounter}"]
    fights = raids.select_fights([e.fight for e in entries], query)
    return [e for e in entries if e.fight in fights]


def render(entries, argument):
    match = re.fullmatch(r"(.*?)(?:\s+#(\d{1,5}))?", " ".join(argument.split()))
    query, page = match.groups()
    page = int(page or 1)
    if not query:
        groups = {}
        for entry in entries:
            groups.setdefault((version(entry.expansion) or 0, heading(entry.expansion)), Counter())[entry.kind] += 1
        lines = ["📚 FFLogs 副本目录 · 按战斗条目统计"]
        for (_, title), counts in sorted(groups.items(), reverse=True):
            lines.append(title + "  " + "、".join(f"{k} {n}" for k, n in counts.items()))
        lines.append("用法：/ff14 副本 7.x、绝本、零式、8人或分区名")
        return "\n".join(lines)
    rows = select(entries, query)
    if not rows:
        return "未找到该副本或分类，请用 /ff14 副本 查看目录。"
    pages = (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE
    if not 1 <= page <= pages:
        return f"页码超出范围，共 {pages} 页。"
    lines = [f"📚 {query} · {len(rows)} 条 · {page}/{pages} 页"]
    last = None
    for entry in rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]:
        f = entry.fight
        sizes = "/".join(map(str, entry.sizes))
        title = f"{heading(entry.expansion)} · {entry.zone_name}" + (f" · {sizes}人" if sizes else "")
        if title != last:
            lines.append(f"【{title}】")
            last = title
        identifier = f"{f.zone}/{f.encounter}"
        name = f.name.removesuffix(f" [{identifier}]")
        lines.append(f"{identifier}  {name}")
    lines.append("查战绩：/ff14 logs 角色名 服务器 副本名或分区ID/BossID")
    if page < pages:
        lines.append(f"下一页：/ff14 副本 {query} #{page + 1}")
    return "\n".join(lines)
