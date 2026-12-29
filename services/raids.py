"""FFLogs zones and encounters. ContentFinderCondition IDs are not FFLogs IDs."""

from __future__ import annotations

import re
from dataclasses import dataclass

SAVAGE_DIFFICULTY_ID = 101
ULTIMATE = "绝境战"
SAVAGE = "7.x 阿卡狄亚"
EXTREME = "7.x 极神"
UNREAL = "7.x 幻巧"
CHAOTIC = "7.x 诛灭"
BLOOD = "7.x 新月岛·血塔"
MAGIC = "7.x 新月岛·魔塔"
CRITERION = "7.x 异闻"
ADVANCED = "7.x 深读"
QUANTUM = "7.x 深想"
OLD = "6.x 万魔殿"
ALL_7 = {"7", "7.0", "7.x", "7x", "金曦之遗辉", "dawntrail"}
GROUPS = {
    ULTIMATE: ("绝", "绝本", "ultimate"),
    SAVAGE: ("零式", "7.x零式", "阿卡狄亚", "M1S-M12S", "savage"),
    EXTREME: ("极", "极神", "EX", "极本", "极讨伐", "extreme"),
    UNREAL: ("幻", "幻巧", "幻巧战", "unreal"),
    CHAOTIC: ("诛灭", "混沌", "灭", "chaotic"),
    BLOOD: ("血塔", "两歧塔血之塔", "两歧塔红之塔", "血之塔"),
    MAGIC: ("魔塔", "两歧塔超魔之塔", "超魔之塔"),
    CRITERION: ("异闻", "异闻商客奇谭", "商客奇谭", "criterion", "Another Merchant's Tale"),
    ADVANCED: ("深读", "深读商客奇谭", "advanced"),
    QUANTUM: ("深想", "卓异的悲寂深想战", "量子", "quantum", "The Final Verse"),
    OLD: ("6.x零式", "万魔殿"),
}
SIDE = (CRITERION, ADVANCED, QUANTUM)
# Legacy encounters were given new IDs in each expansion. Keep old query aliases stable.
ULT_KEYS = {
    19: "u_sb_ucob", 23: "u_sb_uwu", 30: "u_shb_legacy", 32: "u_shb_tea",
    43: "u_3x", 45: "u_4x", 53: "u_5x", 59: "u_7x_legacy", 65: "u_fru", 76: "u_dmu",
}
ULT_VERSIONS = {19: 4, 23: 4, 30: 5, 32: 5, 43: 6, 45: 6, 53: 6, 59: 7, 65: 7, 76: 7}


@dataclass(frozen=True)
class Fight:
    name: str
    zone: int
    encounter: int
    group: str
    aliases: tuple[str, ...] = ()
    savage: bool = False
    ranking_difficulty: int | None = None
    ultimate: bool = False

    @property
    def is_ultimate(self):
        return self.group == ULTIMATE or self.ultimate

    @property
    def difficulty(self):
        if self.savage or self.group in (SAVAGE, OLD):
            return SAVAGE_DIFFICULTY_ID
        return self.ranking_difficulty

    @property
    def key(self):
        if self.difficulty == SAVAGE_DIFFICULTY_ID:
            return f"s{self.zone}"
        if self.difficulty is not None:
            return f"z{self.zone}_d{self.difficulty}"
        if self.is_ultimate:
            return ULT_KEYS.get(self.zone, f"u_zone{self.zone}")
        return f"z{self.zone}"


def savage():
    for zone, first, last, base in (
        (73, 9, 12, 101),
        (68, 5, 8, 97),
        (62, 1, 4, 93),
        (54, 9, 12, 89),
        (49, 5, 8, 84),
        (44, 1, 4, 79),
    ):
        group, letter = (SAVAGE, "M") if zone >= 62 else (OLD, "P")
        for floor in range(last, first - 1, -1):
            short = f"{letter}{floor}"
            names = [short]
            if group == SAVAGE:
                tier = ("轻量级", "中量级", "重量级")[(floor - 1) // 4]
                label = f"{tier}{(floor - 1) % 4 + 1}"
                names += [label, "阿卡狄亚零式登天斗技场" + label]
            if short == "M12":
                yield Fight(
                    "M12S", 73, 105, group, (*names, "M12S本体", "M12S-本体", "M12SP2", "M12本体")
                )
                yield Fight("M12S-门", 73, 104, group, ("M12S门", "M12SP1", "M12门"))
            else:
                yield Fight(short + "S", zone, base + floor - first, group, tuple(names))


FIGHTS = [
    *savage(),
    Fight(
        "绝妖星乱舞", 76, 1085, ULTIMATE, ("DMU", "UMAD", "绝妖星", "妖星乱舞绝境战", "妖星乱舞")
    ),
    Fight("绝伊甸", 65, 1079, ULTIMATE, ("FRU", "绝光暗", "光暗未来绝境战", "光暗未来")),
    *[
        Fight(name, z, e, ULTIMATE, aliases)
        for name, aliases, editions in (
            ("绝欧", ("TOP", "欧米茄绝境验证战"), ((53, 1068), (59, 1077))),
            ("绝龙诗", ("DSR", "幻想龙诗绝境战"), ((45, 1065), (59, 1076))),
            ("绝亚", ("TEA", "亚历山大绝境战"), ((32, 1050), (43, 1062), (59, 1075))),
            (
                "绝神兵", ("UWU", "究极神兵绝境战", "神兵绝"),
                ((23, 1042), (30, 1048), (43, 1061), (59, 1074)),
            ),
            (
                "绝巴哈", ("UCOB", "巴哈姆特绝境战"),
                ((19, 1039), (30, 1047), (43, 1060), (59, 1073)),
            ),
        )
        for z, e in editions
    ],
    Fight(
        "极艳翼蛇鸟", 58, 1071, EXTREME, ("极鸟", "极蛇鸟", "艳翼蛇鸟歼殛战", "Valigarmanda", "EX1")
    ),
    Fight("极佐拉加", 58, 1072, EXTREME, ("极爹", "佐拉加歼殛战", "Zoraal Ja", "EX2")),
    Fight("极永恒女王", 58, 1078, EXTREME, ("极女王", "永恒女王忆想歼灭战", "Sphene", "EX3")),
    Fight("极泽莲尼娅", 67, 1080, EXTREME, ("极花", "极泽莲", "泽莲尼娅歼殛战", "Zelenia", "EX4")),
    Fight("极永远之暗", 67, 1081, EXTREME, ("极永暗", "永远之暗悲惶歼灭战", "Necron", "EX5")),
    Fight(
        "护锁刃龙上位",
        67,
        1082,
        EXTREME,
        ("极护锁刃龙", "护锁刃龙上位狩猎战", "极锁刃龙", "Arkveld"),
    ),
    Fight(
        "极格莱杨拉波尔", 72, 1083, EXTREME, ("极火车", "格莱杨拉波尔歼殛战", "Doomtrain", "EX6")
    ),
    Fight("极恩欧", 72, 1084, EXTREME, ("恩欧歼殛战", "Enuo", "EX7")),
    Fight("幻白虎", 64, 3009, UNREAL, ("白虎幻巧战", "Byakko")),
    Fight("幻朱雀", 64, 3010, UNREAL, ("朱雀幻巧战", "Suzaku")),
    Fight("幻青龙", 64, 3011, UNREAL, ("青龙幻巧战", "Seiryu")),
    Fight("幻月读", 64, 3012, UNREAL, ("月读幻巧战", "Tsukuyomi")),
    Fight("幻神龙", 64, 3013, UNREAL, ("神龙幻巧战", "Shinryu")),
    Fight(
        "暗黑之云诛灭战",
        66,
        2061,
        CHAOTIC,
        ("灭云", "暗黑之云", "混沌云", "灭暗黑之云", "COD", "Cloud of Darkness"),
    ),
    Fight("血塔1·恶魔板", 69, 2062, BLOOD, ("血塔1", "Demon Tablet")),
    Fight("血塔2", 69, 2063, BLOOD, ("Dead Stars",)),
    Fight("血塔3·大理石龙", 69, 2065, BLOOD, ("血塔3", "Marble Dragon")),
    Fight("血塔4·魔陶洛斯", 69, 2066, BLOOD, ("血塔4", "Magitaur")),
    Fight("魔塔1", 77, 2075, MAGIC, ("Two-headed Aevis",)),
    Fight("魔塔2·剑舞者", 77, 2076, MAGIC, ("魔塔2", "Sword Dancer")),
    Fight("魔塔3", 77, 2077, MAGIC, ("Necrophobia",)),
    Fight("魔塔4·目录", 77, 2078, MAGIC, ("魔塔4", "Index")),
]


def normalize(text: str) -> str:
    return re.sub(r"[\s_·（）()：:’']+", "", text).casefold()


def group_for(key):
    return next(
        (
            group
            for group, aliases in GROUPS.items()
            if key in {normalize(n) for n in (group, *aliases)}
        ),
        None,
    )


def select_fights(fights: list[Fight], query: str) -> list[Fight]:
    key = normalize(query)
    if not key:
        return [] if query.strip() else fights
    if key in ALL_7:
        return [f for f in fights if f.group != OLD and (f.group != ULTIMATE or f.zone in (65, 76))]
    if key in ("新月岛", "两歧塔"):
        return [f for f in fights if f.group in (BLOOD, MAGIC)]
    if group := group_for(key):
        return [f for f in fights if f.group == group]
    if key in ("m12", "m12s", "重量级4", "阿卡狄亚零式登天斗技场重量级4"):
        return [f for f in fights if f.name.startswith("M12S")]
    if key in ("轻量级", "中量级", "重量级"):
        return [
            f
            for f in fights
            if any(a.startswith(key) for a in f.aliases) or (key == "重量级" and f.encounter == 104)
        ]
    return [
        f
        for f in fights
        if str(f.encounter) == key or key in {normalize(n) for n in (f.name, *f.aliases)}
    ]


def is_dawntrail(expansion):
    return normalize(expansion.get("name") or "") in ALL_7 or any(
        z.get("id") == 62 for z in expansion.get("zones") or []
    )


def optional_fights(expansions: list[dict]) -> list[Fight]:
    """Read ranked side duties from the Dawntrail directory, excluding normal variants."""
    output = []
    for expansion in expansions:
        zones = expansion.get("zones") or []
        if not is_dawntrail(expansion):
            continue
        for zone in zones:
            title = normalize(zone.get("name") or "")
            for boss in zone.get("encounters") or []:
                name = boss.get("name")
                if not name or type(zone.get("id")) is not int or type(boss.get("id")) is not int:
                    continue
                label = title + normalize(name)
                if any(s in label for s in ("深想", "quantum", "thefinalverse", "eminentsgrief")):
                    group = QUANTUM
                elif any(
                    s in label
                    for s in (
                        "深读",
                        "深讀",
                        "variantadvanced",
                        "advancedvariant",
                        "merchantstaleadvanced",
                    )
                ):
                    group = ADVANCED
                elif any(s in label for s in ("criterion", "anothermerchant", "异闻", "異聞")):
                    group = CRITERION
                else:
                    continue
                output.append(Fight(name, zone["id"], boss["id"], group))
    return output
