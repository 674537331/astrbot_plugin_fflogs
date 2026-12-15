"""Reminder event generation and duplicate-safe scheduling primitives."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .config import reminder_targets, reminder_types
from .fashion import FashionReport
from .ffxiv import EventItem
from .ocean import OceanService
from .pvp import PvpService
from .schedule import (
    ET_SPEED,
    future_et_windows,
    next_daily_reset,
    next_weekly_reset,
    normalize_now,
    parse_et_window,
    weather_matches,
    weather_tables,
)

RETRY_DELAYS = (60, 180, 480)
RETRY_WINDOW = timedelta(minutes=15)
MAX_RETRY_ENTRIES = 2000

DEFAULT_LEADS = {
    "daily_refresh": 30,
    "weekly_refresh": 30,
    "ocean": 15,
    "gather": 10,
    "fish": 10,
    "event_start": 24 * 60,
    "event_end": 24 * 60,
    "pvp_weekly": 0,
    "fashion": 0,
}


@dataclass(frozen=True)
class ReminderEvent:
    event_id: str
    reminder_type: str
    title: str
    trigger_at: datetime
    target_at: datetime
    message: str
    image_url: str = ""


def active_retries(stored: object, now: datetime) -> dict[str, dict]:
    """Discard corrupt/old state. Fashion's trigger changes every tick, but its ID is weekly."""
    if not isinstance(stored, dict):
        return {}
    retries = {}
    for key, state in stored.items():
        if not isinstance(key, str) or not isinstance(state, dict):
            continue
        if (
            type(state.get("attempts")) is not int
            or not 1 <= state["attempts"] <= len(RETRY_DELAYS) + 1
        ):
            continue
        if any(type(state.get(field)) not in (float, int) for field in ("trigger", "after")):
            continue
        lifetime = timedelta(days=8) if "|fashion:" in key else RETRY_WINDOW
        if now.timestamp() - lifetime.total_seconds() < state["trigger"] <= now.timestamp():
            retries[key] = state
    return retries


def retry_ready(state: dict, now: datetime) -> bool:
    return (
        state["attempts"] <= len(RETRY_DELAYS)
        and state["after"] <= now.timestamp() < state["trigger"] + RETRY_WINDOW.total_seconds()
    )


def record_failure(retries: dict, key: str, reminder: ReminderEvent, now: datetime) -> None:
    prior = retries.get(key, {})
    attempts = prior.get("attempts", 0) + 1
    delay = RETRY_DELAYS[attempts - 1] if attempts <= len(RETRY_DELAYS) else 0
    retries[key] = {
        "attempts": attempts,
        "trigger": prior.get("trigger", reminder.trigger_at.timestamp()),
        "after": now.timestamp() + delay,
    }
    if len(retries) > MAX_RETRY_ENTRIES:
        retries.pop(next(iter(retries)))


def _lead(target: dict[str, Any], reminder_type: str) -> int:
    value = target.get("lead_minutes", DEFAULT_LEADS.get(reminder_type, 10))
    try:
        return min(max(int(value), 0), 7 * 24 * 60)
    except (TypeError, ValueError):
        return DEFAULT_LEADS.get(reminder_type, 10)


def _current_or_next_pvp_weekly(now: datetime) -> datetime:
    """Return this Monday 09:00, or next Monday before the first one.

    The old implementation always called ``next_weekday_at`` and therefore
    skipped the occurrence when the scheduler restarted after Monday 09:00.
    Persistent last-check state in ``due_events`` now decides whether a past
    occurrence still needs delivery.
    """

    monday = now.date() - timedelta(days=now.weekday())
    target = now.replace(
        year=monday.year,
        month=monday.month,
        day=monday.day,
        hour=9,
        minute=0,
        second=0,
        microsecond=0,
    )
    if target < now - timedelta(days=6):
        target += timedelta(days=7)
    return target


def target_issue(target: dict, ocean: OceanService) -> str:
    kind = target.get("type") or target.get("__template_key")
    name = str(target.get("name", "")).strip()
    if not name:
        return "目标名为空"
    if kind == "ocean":
        return "" if ocean.matching_routes(name) else "航线未识别"
    if kind not in ("fish", "gather"):
        return "类型未识别"
    if not parse_et_window(str(target.get("et_window") or target.get("window") or "")):
        return "ET 时间无效"
    if kind == "fish":
        key = weather_tables().get("zones", {}).get(str(target.get("zone", "")).strip())
        if not key:
            return "钓场或地图未识别"
        names = {row[0] for row in weather_tables()["rates"][key]}
        if str(target.get("weather", "")).strip() not in names:
            return "目标天气缺失或无效"
        if str(target.get("previous_weather", "")).strip() not in names | {""}:
            return "前置天气无效"
    return ""


def fish_start(
    zone: str, start: datetime, end: datetime, weather: str, prior: str, after: datetime
) -> datetime | None:
    point = start
    step = 8 * 3600 / ET_SPEED
    matched = False
    while point < end:
        previous = matched
        matched = weather_matches(zone, point, weather, prior)
        if matched and not previous and point > after:
            return point
        point = datetime.fromtimestamp((int(point.timestamp() // step) + 1) * step, tz=start.tzinfo)
    return None


def build_reminder_events(
    config: dict[str, Any],
    pvp: PvpService,
    ocean: OceanService,
    events: list[EventItem] | None = None,
    fashion: FashionReport | None = None,
    now: datetime | None = None,
    last_checked_at: datetime | None = None,
) -> list[ReminderEvent]:
    current = normalize_now(now)
    enabled = reminder_types(config)
    output: list[ReminderEvent] = []

    if "daily_refresh" in enabled:
        target = next_daily_reset(current)
        lead = DEFAULT_LEADS["daily_refresh"]
        output.append(
            ReminderEvent(
                event_id=f"daily-refresh:{target.date().isoformat()}",
                reminder_type="daily_refresh",
                title="日常刷新提醒",
                trigger_at=target - timedelta(minutes=lead),
                target_at=target,
                message=f"日常内容将在 {target:%m-%d %H:%M} 刷新。",
            ),
        )

    if "weekly_refresh" in enabled:
        target = next_weekly_reset(current)
        lead = DEFAULT_LEADS["weekly_refresh"]
        output.append(
            ReminderEvent(
                event_id=f"weekly-refresh:{target.date().isoformat()}",
                reminder_type="weekly_refresh",
                title="周常刷新提醒",
                trigger_at=target - timedelta(minutes=lead),
                target_at=target,
                message=f"周常内容将在 {target:%m-%d %H:%M} 刷新。",
            ),
        )

    if "pvp_weekly" in enabled:
        target = _current_or_next_pvp_weekly(current)
        current_frontline = pvp.current_frontline(target)
        output.append(
            ReminderEvent(
                event_id=f"pvp-weekly:{target.date().isoformat()}",
                reminder_type="pvp_weekly",
                title="PvP周历提醒",
                trigger_at=target,
                target_at=target,
                message=f"本周PvP轮换已更新，当前纷争前线为：{current_frontline.name}。",
                # The dispatcher downloads this map and uses
                # Image.fromFileSystem; remote image URLs are unreliable for
                # proactive QQ/OneBot messages.
                image_url="",
            ),
        )

    if "fashion" in enabled and fashion and fashion.confirmed:
        output.append(
            ReminderEvent(
                event_id=f"fashion:{fashion.week}",
                reminder_type="fashion",
                title="时尚评鉴已确认",
                trigger_at=current,
                target_at=current,
                message=f"本周主题：{fashion.theme}。已确认80分方案，请查看 /ff14 fashion。",
                image_url=fashion.image_url,
            ),
        )

    for target in reminder_targets(config):
        target_type = str(
            target.get("type") or target.get("__template_key") or "",
        ).strip()
        if (
            target_type not in enabled
            or not target.get("enabled", True)
            or target_issue(target, ocean)
        ):
            continue
        name = str(target["name"]).strip()
        lead = timedelta(minutes=_lead(target, target_type))
        previous = (
            normalize_now(last_checked_at) if last_checked_at else current - timedelta(minutes=1)
        )
        earliest = max(previous, current - RETRY_WINDOW) + lead
        if target_type == "ocean":
            for voyage in ocean.future_voyages(name, earliest, 1):
                if voyage.depart_at < current - timedelta(minutes=1):
                    continue
                output.append(
                    ReminderEvent(
                        f"ocean:{name}:{voyage.depart_at.isoformat()}",
                        "ocean",
                        f"海钓：{name}",
                        voyage.depart_at - lead,
                        voyage.depart_at,
                        f"海钓航班 {voyage.depart_at:%m-%d %H:%M} 出发：{voyage.route}。",
                    )
                )
        else:
            et_range = str(target.get("et_window") or target.get("window") or "")
            zone = str(target.get("zone", "")).strip()
            # Include ongoing ET windows if a change of weather opens a fish window.
            base = earliest - timedelta(minutes=70) if target_type == "fish" else earliest
            for start, end, label in future_et_windows(et_range, base, 3):
                if end <= current:
                    continue
                condition = ""
                if target_type == "fish":
                    weather = str(target["weather"]).strip()
                    start = fish_start(
                        zone,
                        start,
                        end,
                        weather,
                        str(target.get("previous_weather", "")).strip(),
                        earliest,
                    )
                    if not start:
                        continue
                    condition = f" · {weather}"
                suffix = "采集" if target_type == "gather" else "天气鱼"
                output.append(
                    ReminderEvent(
                        f"{target_type}:{zone}:{name}:{start.isoformat()}",
                        target_type,
                        f"{suffix}：{name}",
                        start - lead,
                        start,
                        f"{zone}的{name} · {label}{condition}（北京时间 {start:%m-%d %H:%M}）进入窗口。",
                    )
                )
                break

    for event in events or []:
        if not event.date_confirmed or event.start_at is None or event.end_at is None:
            continue
        for reminder_type, target_at in (
            ("event_start", event.start_at),
            ("event_end", event.end_at),
        ):
            if reminder_type not in enabled:
                continue
            lead = _lead({}, reminder_type)
            output.append(
                ReminderEvent(
                    event_id=f"{reminder_type}:{event.url}:{target_at.isoformat()}",
                    reminder_type=reminder_type,
                    title=event.title,
                    trigger_at=target_at - timedelta(minutes=lead),
                    target_at=target_at,
                    message=f"活动“{event.title}”将在 {target_at:%m-%d %H:%M}"
                    f"{'开始' if reminder_type == 'event_start' else '结束'}。",
                ),
            )
    return output


def due_events(
    events: list[ReminderEvent],
    now: datetime | None = None,
    last_checked_at: datetime | None = None,
    tolerance: timedelta = timedelta(minutes=1),
) -> list[ReminderEvent]:
    current = normalize_now(now)
    previous = normalize_now(last_checked_at) if last_checked_at else None
    return [
        event
        for event in events
        if event.trigger_at <= current
        and (
            (previous is None and current < event.trigger_at + tolerance)
            or (previous is not None and event.trigger_at > previous)
        )
    ]
