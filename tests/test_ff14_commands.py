"""Exercise plugin commands against a yielding KV backend without contacting a bot."""

import asyncio
import copy
import importlib
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    package = ModuleType("ff14_test_host")
    package.__path__ = [str(Path(__file__).parents[1])]
    monkeypatch.setitem(sys.modules, package.__name__, package)

    class Star:
        def __init__(self, context):
            self.context = context

    class MessageChain:
        def message(self, text):
            self.text = text
            self.chain = []
            return self

    def decorator(*args, **kwargs):
        return lambda func: func

    api = ModuleType("astrbot.api")
    api.logger = Mock()
    api.AstrBotConfig = dict
    event = ModuleType("astrbot.api.event")
    event.AstrMessageEvent = object
    event.MessageChain = MessageChain
    event.filter = SimpleNamespace(command=decorator, llm_tool=decorator)
    star = ModuleType("astrbot.api.star")
    star.Star = Star
    star.Context = object
    for module in (api, event, star):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    host = importlib.import_module("ff14_test_host.main")
    monkeypatch.setattr(host, "get_plugin_data_dir", lambda: tmp_path)
    app = host.FF14LogsPlugin(SimpleNamespace(send_message=AsyncMock(return_value=True)), {})
    store = {}

    async def read(key, default):
        value = copy.deepcopy(store.get(key, default))
        await asyncio.sleep(0)
        return value

    async def write(key, value):
        await asyncio.sleep(0)
        store[key] = copy.deepcopy(value)

    app.get_kv_data = read
    app.put_kv_data = write
    app.store = store
    app.host = host
    return app


def message(command, group="g", sender="p", admin=True):
    return SimpleNamespace(
        get_message_str=lambda: command,
        get_group_id=lambda: group,
        get_sender_id=lambda: sender,
        get_platform_id=lambda: "platform",
        unified_msg_origin=f"platform:GroupMessage:{group}",
        is_admin=lambda: admin,
        plain_result=str,
        image_result=str,
        send=AsyncMock(),
    )


async def command(app, text, **kwargs):
    return "\n".join([x async for x in app.cmd_ff14(message("/ff14 " + text, **kwargs))])


def test_price_selection_is_scoped_to_chat_and_sender(plugin):
    plugin.ffxiv.find_items = AsyncMock(return_value=[(10, "A"), (20, "B")])
    plugin.ffxiv.prices_for_id = AsyncMock(return_value="已查价")

    async def run():
        assert "#2 B" in await command(plugin, "魔晶石")
        for opts in [{"group": "other"}, {"sender": "other"}]:
            assert "已查价" not in await command(plugin, "price #2", **opts)
        assert "没有找到" in await command(plugin, "wiki #2")
        assert "不存在" in await command(plugin, "price #0")
        assert await command(plugin, "price #2") == "已查价"
        plugin.ffxiv.prices_for_id.assert_awaited_once_with(20, "B")
        plugin.ffxiv.find_items.assert_awaited_once()
        plugin._candidates.clear()
        assert await command(plugin, "price #1") == "已查价"
        for payload in plugin.store.values():
            payload["expires_at"] = time.time() - 1
        plugin._candidates.clear()
        assert "过期" in await command(plugin, "price #1")

    asyncio.run(run())


def test_wiki_duplicate_names_fetch_selected_row_and_keep_price_separate(plugin):
    candidates = [
        plugin.host.WikiResult("同名", "普通", "摘要", sheet=sheet, row_id=i)
        for i, sheet in enumerate(("Item", "Achievement"), 1)
    ]
    plugin.wiki.search_ff14_wiki = AsyncMock(return_value=candidates)
    plugin.wiki.detail = AsyncMock(return_value=plugin.host.WikiResult("同名", "成就", "成就详情"))

    async def run():
        assert "#2" in await command(plugin, "wiki 同名")
        assert "先使用" in await command(plugin, "price #2")
        assert "成就详情" in await command(plugin, "wiki #2")
        plugin.wiki.detail.assert_awaited_once_with(candidates[1])

    asyncio.run(run())


def test_admin_diagnostic_hides_credentials_and_identities(plugin):
    plugin.config.update(
        client_id="private_id",
        client_secret="secret_value",
        reminder_types=["fish"],
        reminder_targets=[{"type": "fish", "name": "鱼名", "et_window": "02:00-04:00"}],
    )
    plugin._diagnostics.sources = AsyncMock(return_value=["FFLogs · 可用"])
    plugin.store["subscriptions"] = [{"origin": "platform:GroupMessage:private_group"}]

    async def run():
        assert "管理员" in await command(plugin, "diag", admin=False)
        plugin._diagnostics.sources.assert_not_awaited()
        answer = await command(plugin, "diag", group="private_group")
        assert "已订阅" in answer and "未识别" in answer
        assert all(token not in answer for token in ("private_id", "secret_value", "private_group"))
        assert "暂无有效" in await command(plugin, "subscribe")

    asyncio.run(run())


def test_fflogs_routes_and_disabled_llm(plugin):
    plugin.fflogs.query = AsyncMock(return_value="成绩")

    async def run():
        assert await command(plugin, "logs 角色 白银乡 M12S") == "成绩"
        plugin.fflogs.query.assert_awaited_once_with("角色", "白银乡", "M12S")
        assert await command(plugin, "logs First Last 白银乡") == "成绩"
        plugin.fflogs.query.assert_awaited_with("First Last", "白银乡", "")
        event = message("/fflogs 角色 白银乡")
        assert [r async for r in plugin.cmd_fflogs(event)] == ["成绩"]
        plugin.fflogs.query.reset_mock()
        plugin.config["feature_switches"] = {"logs": False}
        reply = await plugin.tool_fflogs(event, "角色", "白银乡")
        assert "已发送" not in reply and "成绩" not in reply
        event.send.assert_not_awaited()
        plugin.fflogs.query.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("name", ["角色", "First Last", '"First Last"'])
def test_fflogs_both_commands_preserve_duty_with_spaces(plugin, name):
    plugin.fflogs.query = AsyncMock(return_value="成绩")
    duty = "阿卡狄亚零式登天斗技场 轻量级1"

    async def run():
        args = f"{name} 白银乡 {duty}"
        assert await command(plugin, f"logs {args}") == "成绩"
        event = message(f"/fflogs {args}")
        assert [r async for r in plugin.cmd_fflogs(event)] == ["成绩"]
        assert [c.args for c in plugin.fflogs.query.await_args_list] == [
            (name.strip('"'), "白银乡", duty)
        ] * 2

    asyncio.run(run())


def test_racing_subscribers_and_unsubscribers(plugin):
    plugin.config["reminder_types"] = ["daily_refresh"]

    async def run():
        await asyncio.gather(*(command(plugin, "subscribe", group=g) for g in ("a", "b", "a")))
        assert sorted(s["group_id"] for s in plugin.store["subscriptions"]) == ["a", "b"]
        await asyncio.gather(
            command(plugin, "unsubscribe", group="a"), command(plugin, "subscribe", group="c")
        )
        assert sorted(s["group_id"] for s in plugin.store["subscriptions"]) == ["b", "c"]

    asyncio.run(run())


def test_no_subscribers_or_daily_only_skips_news(plugin):
    plugin.config.update(reminder_types=["event_start", "fashion"], calendar_sections=["daily"])
    plugin._render_image = AsyncMock(return_value="")
    plugin.ffxiv.get_event_items = AsyncMock(return_value=[])
    plugin.fashion.query = AsyncMock()

    async def run():
        await plugin._dispatch_reminders()
        await command(plugin, "calendar")
        plugin.ffxiv.get_event_items.assert_not_awaited()
        plugin.fashion.query.assert_not_awaited()
        plugin.config["calendar_sections"] = ["events"]
        await asyncio.gather(command(plugin, "calendar"), command(plugin, "events"))
        plugin.ffxiv.get_event_items.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("outcome", [asyncio.CancelledError(), False, RuntimeError("failed")])
def test_persist_success_before_next_group_and_retry_only_failed(plugin, monkeypatch, outcome):
    now = plugin.host.normalize_now(datetime(2026, 12, 15, 22, 30, 10))
    monkeypatch.setattr(plugin.host, "normalize_now", lambda value=None: value or now)
    plugin.config["reminder_types"] = ["daily_refresh"]
    plugin.store["reminder_last_checked_at"] = (now - timedelta(minutes=1)).isoformat()
    plugin.store["subscriptions"] = [
        {"origin": "a"},
        {"origin": "b"},
        {"origin": "new", "subscribed_at": now.isoformat()},
    ]
    send = plugin.context.send_message
    send.side_effect = [True, outcome, True]

    async def run():
        nonlocal now
        if isinstance(outcome, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await plugin._dispatch_reminders()
        else:
            await plugin._dispatch_reminders()
            assert plugin.store["reminder_last_checked_at"] == now.isoformat()
            await plugin._dispatch_reminders()
            assert send.await_count == 2
        assert len(plugin.store["sent_reminders"]) == 1
        now += timedelta(minutes=1)
        await plugin._dispatch_reminders()
        await plugin._dispatch_reminders()
        assert [c.args[0] for c in send.await_args_list] == ["a", "b", "b"]
        assert not plugin.store.get("reminder_retries")

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["event_start", "event_end", "pvp_weekly", "fashion"])
def test_failed_reminder_backoff_is_bounded_per_origin(plugin, monkeypatch, kind):
    start = now = plugin.host.normalize_now(datetime(2026, 12, 14, 9))
    monkeypatch.setattr(plugin.host, "normalize_now", lambda value=None: value or now)
    plugin.config["reminder_types"] = [kind]
    plugin.store.update(
        subscriptions=[{"origin": "bad"}, {"origin": "good"}],
        reminder_last_checked_at=(start - timedelta(minutes=1)).isoformat(),
    )
    plugin.pvp.local_image_path = AsyncMock(return_value="")
    plugin._cached_fashion = AsyncMock(
        return_value=SimpleNamespace(confirmed=True, week="500", theme="本周", image_url="")
    )
    event_start = start if kind == "event_end" else start + timedelta(days=1)
    event = SimpleNamespace(
        title="活动",
        url="/event",
        date_confirmed=True,
        start_at=event_start,
        end_at=event_start + timedelta(days=1),
    )
    plugin._cached_events = AsyncMock(return_value=[event])
    attempts = {"bad": [], "good": []}

    def send(origin, chain):
        if kind == "pvp_weekly":
            assert plugin.pvp.current_frontline(start).name in chain.text
        attempts[origin].append((now - start).total_seconds() // 60)
        return origin == "good"

    plugin.context.send_message.side_effect = send

    async def run():
        nonlocal now
        for minute in range(45):
            now = start + timedelta(minutes=minute)
            await plugin._dispatch_reminders()
            assert plugin.store["reminder_last_checked_at"] == now.isoformat()
        assert attempts == {"bad": [0, 1, 4, 12], "good": [0]}
        if kind != "fashion":
            assert not plugin.store["reminder_retries"]

    asyncio.run(run())


def test_failed_reminder_expires_and_next_occurrence_still_sends(plugin, monkeypatch):
    now = plugin.host.normalize_now(datetime(2026, 12, 15, 22, 30))
    monkeypatch.setattr(plugin.host, "normalize_now", lambda value=None: value or now)
    plugin.config["reminder_types"] = ["daily_refresh"]
    plugin.store.update(subscriptions=[{"origin": "a"}], reminder_retries={"bad": None})
    plugin.context.send_message.side_effect = [False, True]

    async def run():
        nonlocal now
        await plugin._dispatch_reminders()
        assert len(plugin.store["reminder_retries"]) == 1
        now += timedelta(minutes=15)
        await plugin._dispatch_reminders()
        assert not plugin.store["reminder_retries"]
        assert plugin.context.send_message.await_count == 1
        now += timedelta(days=1, minutes=-15)
        await plugin._dispatch_reminders()
        assert plugin.context.send_message.await_count == 2

    asyncio.run(run())


@pytest.mark.parametrize("keep_target", [True, False])
def test_gather_retry_checks_current_targets_and_original_recipient(
    plugin, monkeypatch, keep_target
):
    plugin.config.update(
        reminder_types=["gather"],
        reminder_targets=[{"type": "gather", "name": "矿石", "et_window": "02:00-04:00"}],
    )
    start = plugin.host.normalize_now(datetime(2026, 12, 15, 10))
    (reminder,) = plugin.host.build_reminder_events(
        plugin.config, plugin.pvp, plugin.ocean, now=start
    )
    now = reminder.trigger_at
    monkeypatch.setattr(plugin.host, "normalize_now", lambda value=None: value or now)
    plugin.store["subscriptions"] = [{"origin": "a"}]
    send = plugin.context.send_message
    send.side_effect = [False, True]

    async def run():
        nonlocal now
        await plugin._dispatch_reminders()
        assert send.await_count == 1
        plugin.store["subscriptions"].append({"origin": "b"})
        if not keep_target:
            plugin.config["reminder_targets"].clear()
        now += timedelta(minutes=1)
        await plugin._dispatch_reminders()
        assert [c.args[0] for c in send.await_args_list] == (["a", "a"] if keep_target else ["a"])

    asyncio.run(run())


def test_duty_directory_shares_logs_switch(plugin):
    plugin.fflogs.list_duties = AsyncMock(return_value="目录结果")

    async def run():
        assert "目录结果" in await command(plugin, "副本 8人 #2")
        plugin.config["feature_switches"] = {"logs": False}
        assert "关闭" in await command(plugin, "duties 7.x")
        plugin.fflogs.list_duties.assert_awaited_once_with("8人 #2")

    asyncio.run(run())


def test_logs_model_tools_share_switch_and_never_send(plugin):
    event = message("复盘")
    plugin.log_tools.run = AsyncMock(return_value="模型结果")

    async def run():
        assert await plugin.tool_fflogs(event, "角色", "白银乡", job="学者", metric="hps") == "模型结果"
        assert plugin.log_tools.run.await_args.kwargs["job"] == "学者"
        assert await plugin.tool_fflogs(event, report="123456789abcdefg", mode="skills") == "模型结果"
        assert plugin.log_tools.run.await_args.kwargs["mode"] == "skills"
        plugin.config["feature_switches"] = {"logs": False}
        assert "关闭" in await plugin.tool_fflogs(event, report="123456789abcdefg")
        assert "关闭" in await plugin.tool_fflogs(event, "角色", "白银乡")
        assert plugin.log_tools.run.await_count == 2
        event.send.assert_not_awaited()

    asyncio.run(run())


def test_info_tool_price_uses_scoped_candidates_and_world(plugin):
    plugin.ffxiv.find_items = AsyncMock(return_value=[(10, "A"), (20, "B")])
    plugin.ffxiv.prices_for_id = AsyncMock(return_value="白银乡单价")
    event = message("查价")

    async def run():
        assert "#2" in await plugin.tool_info(event, "price", "物品", world="  白银乡  ")
        assert "白银乡单价" not in await plugin.tool_info(message("", sender="乙"), "price", "#2")
        assert "白银乡单价" == await plugin.tool_info(event, "price", "#2")
        plugin.ffxiv.prices_for_id.assert_awaited_once_with(20, "B", world="白银乡")
        event.send.assert_not_awaited()

    asyncio.run(run())


def test_info_tool_routes_text_without_rendering_or_sending(plugin):
    event = message("今日日历")
    plugin.wiki.search_ff14_wiki = AsyncMock(return_value=[plugin.host.WikiResult("物品", "装备", "摘要")])
    plugin._cached_events = AsyncMock(return_value=[])
    plugin.ffxiv.format_events = Mock(return_value="最新活动")
    plugin._render_image = AsyncMock()
    plugin.pvp.format_status = Mock(return_value="轮换文本")
    plugin.ocean.format_voyages = Mock(return_value="近海")
    plugin.fflogs.list_duties = AsyncMock(return_value="副本清单")
    plugin.ffxiv.query_patch = AsyncMock(return_value="更新公告")
    plugin._fashion_result = AsyncMock(return_value=("时尚评鉴", "image"))

    async def run():
        for mode, term in [("wiki", "摘要"), ("events", "最新活动"), ("calendar", "日常清单"),
                           ("patch", "更新公告"), ("pvp", "轮换文本"), ("ocean", "近海"),
                           ("duties", "副本清单"), ("fashion", "时尚评鉴")]:
            assert term in await plugin.tool_info(event, mode, "物品" if mode == "wiki" else "")
        plugin._render_image.assert_not_awaited()
        event.send.assert_not_awaited()
        for name in ("subscribe", "unsubscribe", "diag"):
            assert "未知" in await plugin.tool_info(event, name)
        assert "最新活动" in await plugin.tool_info(event, "events", world=" 　 ")
        assert "只用于查价" in await plugin.tool_info(event, "events", world=" 白银乡 ")

    asyncio.run(run())


@pytest.mark.parametrize("mode,feature", [
    ("price", "price"), ("wiki", "wiki_llm_tool"), ("events", "events"), ("calendar", "calendar"),
    ("duties", "logs"), ("pvp", "pvp"), ("patch", "patch"), ("ocean", "ocean"), ("fashion", "fashion"),
])
def test_info_switches(plugin, mode, feature):
    plugin.config["feature_switches"] = {feature: False}
    assert "关闭" in asyncio.run(plugin.tool_info(message("查询"), mode, "物品"))


def test_logs_pool_closes_on_terminate(plugin):
    async def run():
        client = plugin.fflogs._http()
        assert plugin.fflogs._http() is client
        await plugin.terminate()
        assert client.is_closed
        await plugin.terminate()

    asyncio.run(run())
