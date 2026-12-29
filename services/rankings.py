"""Format only FFLogs ranking summaries, never individual combat reports."""

from dataclasses import dataclass

from . import directory, raids


@dataclass(frozen=True)
class RankingResult:
    percent: float | None
    job: str
    kills: int | None = None
    median: float | None = None
    amount: float | None = None
    fastest_ms: float | None = None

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


def nonnegative(value):
    if type(value) in (int, float) and 0 <= value < float("inf"):
        return value
    return None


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


def _report(character, server, lines, partial):
    title = f"📊 FFLogs 战绩 · {character} @ {server}"
    if not lines:
        status = "未取得有效记录" if partial else "暂无记录"
        return f"{title} · {status}"
    return "\n".join([title, *lines])


def ultimate_report(character, server, fights, records, partial):
    """Keep median and kills paired with the actual winning row of each expansion."""
    if not records:
        return _report(character, server, [], partial)
    lines = [f"\n【{fights[0].name}】"]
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
    return _report(character, server, lines, partial)


def detailed_report(character, server, fights, results, partial):
    lines = []
    for fight in sorted(fights, key=lambda f: f.encounter):
        row = results.get(fight.name)
        if row is None:
            continue
        label = {"M12S-门": "M12S 门神", "M12S": "M12S 本体"}.get(fight.name, fight.name)
        lines.append(f"\n【{label}】")
        lines.append(f"最佳分位：{row.score()}" if row.percent is not None else row.score())
        if details := row.details():
            lines.append(details)
    return _report(character, server, lines, partial)


def summary(character, server, results, fights, *, partial=False):
    # Keep catalogue order and show a legacy ultimate only once across expansions.
    groups = {group: {} for group in raids.GROUPS}
    for fight in fights:
        if fight.name in results:
            groups.setdefault(fight.group, {})[fight.name] = results[fight.name]
    lines = []
    for group, rows in groups.items():
        if not rows:
            continue
        lines.append(f"\n【{group}】")
        lines.extend(f"  {name.ljust(8)}: {row.score()}" for name, row in rows.items())
    return _report(character, server, lines, partial)
