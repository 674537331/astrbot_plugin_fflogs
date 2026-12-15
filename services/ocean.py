"""Ocean Fishing departure calculations and lightweight route matching."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .schedule import CHINA_TZ, format_countdown, normalize_now

OCEAN_ROTATION_VERSION = "7.5-cn"
OCEAN_REFERENCE_DATE = datetime.fromtimestamp(748800, tz=CHINA_TZ)
OCEAN_INTERVAL = timedelta(hours=2)
# CN IKDRouteTable has twelve blocks of twelve departures, each shifted
# one slot. The two columns are simultaneous voyages. Three IDs per route.
SLOTS = (
    (7, 19),
    (10, 13),
    (1, 19),
    (4, 16),
    (8, 20),
    (11, 14),
    (2, 20),
    (5, 17),
    (9, 21),
    (12, 15),
    (3, 21),
    (6, 18),
)
DEFAULT_ROUTES = (
    ("梅尔托尔海峡北", ("梅尔托尔北", "北洋", "冰海", "冰海的传说", "海之都")),
    ("罗塔诺海", ("罗塔诺",)),
    ("绯汐海", ("绯汐",)),
    ("罗斯利特湾", ("罗斯利特",)),
    ("无二江", ("无二江下游",)),
    ("红玉海", ("赤海", "红玉海的传说")),
    ("萨维奈岛", ("萨维奈", "萨维奈的传说")),
)


@dataclass(frozen=True)
class OceanVoyage:
    depart_at: datetime
    route: str
    matched_target: str = ""


class OceanService:
    def __init__(self, config: dict[str, Any]):
        self.config = config

    def routes(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        configured = self.config.get("ocean_routes")
        if not isinstance(configured, list):
            return DEFAULT_ROUTES
        result = []
        for item in configured:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            keywords = item.get("keywords", [])
            if not isinstance(keywords, list):
                keywords = []
            result.append((str(item["name"]), tuple(str(value) for value in keywords)))
        return tuple(result) or DEFAULT_ROUTES

    def _rotation_config(self) -> dict[str, Any]:
        value = self.config.get("ocean_rotation")
        return value if isinstance(value, dict) else {}

    def rotation_version(self) -> str:
        value = self._rotation_config().get("version")
        return str(value).strip() if value else OCEAN_ROTATION_VERSION

    def reference_date(self) -> datetime:
        value = self._rotation_config().get("reference_date")
        if isinstance(value, str) and value.strip():
            try:
                return normalize_now(datetime.fromisoformat(value.replace("Z", "+00:00")))
            except ValueError:
                pass
        if self.routes() is not DEFAULT_ROUTES:
            return datetime(2020, 2, 18, tzinfo=CHINA_TZ)
        return OCEAN_REFERENCE_DATE

    def matching_routes(self, query: str) -> set[str]:
        routes = self.routes()
        if not query.strip():
            return {name for name, _ in routes}
        key = query.strip().casefold().removesuffix("航线")
        if not key:
            return set()
        if routes is DEFAULT_ROUTES and key in ("近海", "远洋"):
            return {name for name, _ in (routes[:4] if key == "近海" else routes[4:])}
        for partial in (False, True):
            found = {
                name
                for name, aliases in routes
                if any(
                    (key in label.casefold() if partial else key == label.casefold())
                    for label in (name, *aliases)
                )
            }
            if found:
                return found if len(found) == 1 else set()
        return set()

    def future_voyages(
        self, query: str = "", now: datetime | None = None, count: int = 3
    ) -> list[OceanVoyage]:
        matches = self.matching_routes(query)
        if not matches or count <= 0:
            return []
        routes = self.routes()
        reference = self.reference_date()
        first = math.floor((normalize_now(now) - reference) / OCEAN_INTERVAL) + 1
        output = []
        for index in range(first, first + max(144, len(routes)) * count):
            if routes is DEFAULT_ROUTES:
                slot = index % 144
                ids = SLOTS[(slot + slot // 12) % 12]
                options = [routes[(r - 1) // 3][0] for r in ids]
            else:
                options = [routes[index % len(routes)][0]]
            selected = [v for v in options if v in matches]
            if selected:
                output.append(
                    OceanVoyage(
                        reference + index * OCEAN_INTERVAL, " / ".join(selected), query.strip()
                    )
                )
                if len(output) == count:
                    break
        return output

    def format_voyages(
        self,
        query: str = "",
        now: datetime | None = None,
    ) -> str:
        current = normalize_now(now)
        target = query.strip()
        voyages = self.future_voyages(query, current, 3)
        if target and not voyages:
            return f"❌ 未识别海钓路线或成就鱼“{query.strip()}”，请改用路线名或成就鱼名。"
        if not voyages:
            return "🌊 未来没有匹配的海钓航班。"
        heading = "🌊 未来3班海钓航班"
        if target:
            heading += f"（匹配：{target}）"
        lines = [heading]
        for voyage in voyages:
            lines.append(
                f"{voyage.depart_at:%m-%d %H:%M} {voyage.route}"
                f"（倒计时 {format_countdown(voyage.depart_at - current)}）",
            )
        lines.append(
            f"时间按北京时间计算；轮换数据版本 {self.rotation_version()}，"
            "路线/成就鱼数据可由后台配置覆盖。"
        )
        return "\n".join(lines)
