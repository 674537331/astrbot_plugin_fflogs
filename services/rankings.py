"""Format only FFLogs ranking summaries, never individual combat reports."""

from dataclasses import dataclass

from . import directory, raids


@dataclass(frozen=True)
class RankingResult:
    percent: float | None
    job: str
    kills: int | None = None
    median: float | None = None

    @property
    def sort_key(self):
        return self.percent if self.percent is not None else -1

    def score(self):
        value = "已通关，暂无分位" if self.percent is None else f"{self.percent:.1f}"
        return value + (f"（{self.job}）" if self.job else "")

    def details(self):
        parts = []
        if self.median is not None:
            parts.append(f"中位分位 {self.median:.1f}")
        if self.kills is not None:
            parts.append(f"通关 {self.kills} 次")
        return " · ".join(parts)


def percentile(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 0 <= number <= 100 else None


def best_by_name(records):
    best = {}
    for fight, row in records.items():
        current = best.get(fight.name)
        if current is None or row.sort_key > current.sort_key:
            best[fight.name] = row
    return best


def header(character, server):
    return f"📊 FFLogs 战绩 · {character} @ {server}"


def ultimate_report(character, server, fights, records, partial):
    """Keep median and kills paired with the actual winning row of each expansion."""
    lines = [header(character, server), f"\n【{fights[0].name}】"]
    if not records:
        lines.append("未取得有效记录" if partial else "暂无记录")
        return "\n".join(lines)
    best = max(records.values(), key=lambda row: row.sort_key)
    if best.percent is not None and len(fights) > 1:
        label = "已查最佳" if partial else "历史最佳"
        lines.append(f"{label}：{best.score()}")
    for fight in sorted(records, key=lambda f: raids.ULT_VERSIONS.get(f.zone, 0), reverse=True):
        result = records[fight]
        version = raids.ULT_VERSIONS.get(fight.zone)
        title = f"{version}.x {directory.TITLES[version][0]}" if version else fight.group
        lines.append(f"\n{title}")
        lines.append(f"最佳分位：{result.score()}" if result.percent is not None else result.score())
        if details := result.details():
            lines.append(details)
    return "\n".join(lines)


def detailed_report(character, server, fights, results, failed):
    lines = [header(character, server)]
    for fight in sorted(fights, key=lambda f: f.encounter):
        label = {"M12S-门": "M12S 门神", "M12S": "M12S 本体"}.get(fight.name, fight.name)
        lines.append(f"\n【{label}】")
        row = results.get(fight.name)
        if row is None:
            lines.append("查询未完成" if fight.key in failed else "暂无记录")
            continue
        lines.append(f"最佳分位：{row.score()}" if row.percent is not None else row.score())
        if details := row.details():
            lines.append(details)
    return "\n".join(lines)


def summary(character, server, results, fights, *, collapse=False, failed=frozenset()):
    lines = [header(character, server)]
    groups = {group: [] for group in raids.GROUPS}
    for fight in fights:
        groups.setdefault(fight.group, []).append(fight)
    groups = {group: rows for group, rows in groups.items() if rows}
    compact = collapse and len(groups) > 6 and any(g not in raids.GROUPS for g in groups)
    hidden = set()
    for group, rows in groups.items():
        names = list(dict.fromkeys(f.name for f in rows))
        visible = [f"  {name.ljust(8)}: {results[name].score()}" for name in names if name in results]
        if not visible:
            missing = any(f.key in failed for f in rows)
            if compact:
                if not missing:
                    hidden.update(f.zone for f in rows)
                continue
            label = f"{names[0]} · " if len(names) == 1 else ""
            visible = ["  " + label + ("查询未完成" if missing else "暂无记录")]
        lines.append(f"\n【{group}】")
        lines.extend(visible)
    if compact and len(lines) == 1:
        lines.append("未取得有效记录" if failed else "暂无记录")
    elif hidden:
        lines.append(f"\nℹ️ 另有 {len(hidden)} 个分区暂无记录")
    return "\n".join(lines)
