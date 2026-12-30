"""Command and delivery tests use AstrBot API stubs, never real IM targets."""

import asyncio
import importlib
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from common import NOW, forecast, gem_data, gem_event, next_data, next_event, reset_row, timeline

from astrbot_plugin_codex_reset.client import Snapshot
from astrbot_plugin_codex_reset.models import parse_forecast, parse_timeline
from astrbot_plugin_codex_reset.storage import ResetStore
from astrbot_plugin_codex_reset.subscriptions import (
    CONFIRMED,
    FULL,
    PRODUCTS,
    Subscription,
    subscribe_to,
)


def command(name):
    def decorate(function):
        function.command_name = name
        return function

    return decorate


def permission(value):
    def decorate(function):
        function.permission = value
        return function

    return decorate


class Star:
    def __init__(self, context):
        self.context = context


class Plain:
    def __init__(self, text):
        self.text = text


class MessageChain:
    def __init__(self, chain):
        self.chain = chain


def load_plugin():
    modules = {
        name: types.ModuleType(name)
        for name in (
            "astrbot",
            "astrbot.api",
            "astrbot.api.event",
            "astrbot.api.star",
            "astrbot.api.message_components",
        )
    }
    modules["astrbot.api"].AstrBotConfig = dict
    modules["astrbot.api"].logger = logging.getLogger("reset-tests")
    event = modules["astrbot.api.event"]
    event.AstrMessageEvent = object
    event.MessageChain = MessageChain
    event.filter = types.SimpleNamespace(
        command=command,
        permission_type=permission,
        PermissionType=types.SimpleNamespace(ADMIN="admin"),
    )
    star = modules["astrbot.api.star"]
    star.Star = Star
    star.Context = object
    star.StarTools = object
    star.register = lambda *args: lambda cls: cls
    modules["astrbot.api.message_components"].Plain = Plain
    with patch.dict(sys.modules, modules):
        return importlib.import_module("astrbot_plugin_codex_reset.main")


plugin_module = load_plugin()


async def collect(generator):
    return [value async for value in generator]


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = NOW
        self.context = Mock(
            send_message=AsyncMock(return_value=True),
            get_using_provider_async=AsyncMock(return_value=None),
        )
        self.plugin = await self.make_plugin()
        self.prime()

    async def make_plugin(self):
        plugin = plugin_module.CodexResetPlugin(self.context, {})
        plugin._now = lambda: self.now
        plugin._data_dir = lambda: Path(self.temp.name)
        await plugin.initialize()
        plugin._task.cancel()
        await asyncio.gather(plugin._task, return_exceptions=True)
        plugin._client.refresh = AsyncMock()
        self.addAsyncCleanup(plugin.terminate)
        return plugin

    @staticmethod
    def event(umo="qq:GroupMessage:123"):
        return Mock(unified_msg_origin=umo, plain_result=lambda text: text)

    def prime(self, resets=(), watch=None, plugin=None):
        plugin = plugin or self.plugin
        plugin._client.snapshots = {
            "timeline": Snapshot(timeline(*resets), self.now, self.now + 180, True),
            "forecast": Snapshot(
                watch or {"updated_at": timeline()["updated_at"], "latest_alert": None},
                self.now,
                self.now + 180,
                True,
            ),
        }

    def add_subscription(
        self, umo="qq:GroupMessage:123", at=NOW - 3600, plugin=None, products=PRODUCTS, mode=""
    ):
        plugin = plugin or self.plugin
        rules = subscribe_to(plugin._subscriptions.get(umo, {}), products, mode, at)
        plugin._store.save_subscriptions(umo, rules, [])
        plugin._subscriptions[umo] = rules

    async def test_query_is_public_management_commands_are_admin_only(self):
        self.assertFalse(hasattr(self.plugin.query, "permission"))
        for method in (self.plugin.subscribe, self.plugin.unsubscribe, self.plugin.status):
            self.assertEqual(method.permission, "admin")
        response = await collect(self.plugin.query(self.event()))
        self.assertIn("Codex 暂无重置记录", response[0])
        self.assertIn("Gemini 暂无重置记录", response[0])

    async def test_first_subscription_replies_current_status_without_history_push(self):
        self.prime([reset_row("previous", at=NOW - 60)], forecast(at=NOW - 30))
        response = await collect(self.plugin.subscribe(self.event()))
        self.assertIn("历史不补发", response[0])
        self.assertIn("约每 2 分钟检查一次", response[0])
        self.assertIn("Codex（预告和确认）", response[0])
        self.assertIn("Gemini（预告和确认）", response[0])
        self.assertIn("额度重置预告", response[0])
        await self.plugin._poll_once()
        self.context.send_message.assert_not_awaited()
        self.assertEqual(
            self.plugin._subscriptions[self.event().unified_msg_origin],
            {p: Subscription(NOW, NOW) for p in PRODUCTS},
        )

    async def test_duplicate_subscription_keeps_original_time_and_receipts(self):
        self.add_subscription()
        await collect(self.plugin.subscribe(self.event()))
        self.assertEqual(
            self.plugin._subscriptions[self.event().unified_msg_origin],
            {p: Subscription(NOW - 3600, NOW - 3600) for p in PRODUCTS},
        )
        self.plugin._client.refresh.assert_not_awaited()

    def configure_ai(self, result="本次重置是为了补偿服务中断造成的影响。"):
        default = Mock()
        default.meta.return_value.id = "default-id"
        self.context.get_using_provider_async.return_value = default
        self.context.llm_generate = AsyncMock(return_value=Mock(completion_text=result))

    async def test_one_translation_for_concurrent_queries_and_two_push_targets(self):
        self.configure_ai()
        self.add_subscription("private-chat-1")
        self.add_subscription("private-chat-2")
        self.prime(
            [
                reset_row("old", NOW - 9000),
                reset_row(summary="To make up for an outage.", localized_summary="机翻"),
            ]
        )
        _, a, b = await asyncio.gather(
            self.plugin._poll_once(),
            collect(self.plugin.query(self.event())),
            collect(self.plugin.query(self.event())),
        )
        self.assertEqual(len(self.sent_texts()), 2)
        for message in a + b + self.sent_texts():
            self.assertIn("公告要点：本次重置是为了补偿服务中断造成的影响。", message)
        self.context.llm_generate.assert_awaited_once()
        kwargs = self.context.llm_generate.await_args.kwargs
        self.assertEqual(kwargs["chat_provider_id"], "default-id")
        self.assertIn("To make up for an outage.", kwargs["prompt"])
        for unwanted in ("private-chat", "机翻", "GroupMessage", "Reset & enjoy"):
            self.assertNotIn(unwanted, kwargs["prompt"])

    async def test_expired_during_ai_never_sent(self):
        self.configure_ai()
        self.add_subscription()
        self.prime(watch=forecast())

        async def delayed(**kwargs):
            self.now += 181
            return Mock(completion_text="NONE")

        self.context.llm_generate.side_effect = delayed
        await self.plugin._poll_once()
        self.assertFalse(self.sent_texts())

    async def test_model_error_does_not_block_notification_or_expose_error(self):
        self.configure_ai()
        self.add_subscription()
        self.prime([reset_row(localized_summary="机翻")])
        self.context.llm_generate.side_effect = RuntimeError("secret")
        await self.plugin._poll_once()
        status = (await collect(self.plugin.status(self.event())))[0]
        self.assertIn("模型调用失败", status)
        self.assertIn("额度已重置", self.sent_texts()[0])
        for unwanted in ("机翻", "secret", "Reset & enjoy"):
            self.assertNotIn(unwanted, self.sent_texts()[0] + status)

    async def test_termination_stops_query_translation(self):
        self.configure_ai()
        self.prime([reset_row()])
        started = asyncio.Event()

        async def delayed(**kwargs):
            started.set()
            await asyncio.Event().wait()

        self.context.llm_generate.side_effect = delayed
        task = asyncio.create_task(collect(self.plugin.query(self.event())))
        await asyncio.wait_for(started.wait(), 2)
        await self.plugin.terminate()
        self.assertEqual(await task, [])

    async def test_subscription_succeeds_with_partial_outage(self):
        self.plugin._client.errors["forecast"] = "HTTP 503"
        response = await collect(self.plugin.subscribe(self.event()))
        self.assertIn("HTTP 503", response[0])
        self.assertIn("已订阅", response[0])
        self.assertEqual(
            self.plugin._store.subscriptions(),
            {self.event().unified_msg_origin: {p: Subscription(NOW, NOW) for p in PRODUCTS}},
        )

    async def test_same_id_watch_then_confirmed_is_delivered_twice(self):
        self.add_subscription()
        self.prime(watch=forecast())
        await self.plugin._poll_once()
        await self.plugin._poll_once()
        self.assertEqual(self.context.send_message.await_count, 1)
        self.prime([reset_row()], forecast(kind="reset", state="confirmed"))
        await self.plugin._poll_once()
        self.assertEqual(self.context.send_message.await_count, 2)
        texts = [call.args[1].chain[0].text for call in self.context.send_message.await_args_list]
        self.assertIn("额度重置预告", texts[0])
        self.assertIn("额度已重置", texts[1])

    async def test_first_snapshot_with_both_stages_shows_only_confirmation(self):
        self.add_subscription()
        self.prime([reset_row()], forecast(at=NOW - 30))
        await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 1)
        self.assertIn("额度已重置", self.sent_texts()[0])
        self.assertNotIn("额度重置预告", await self.plugin._query_text())

    async def test_watch_summary_edit_does_not_repeat_push(self):
        self.add_subscription()
        self.prime(watch=forecast())
        await self.plugin._poll_once()
        self.prime(watch=forecast(summary="Updated wording", corrected=True))
        await self.plugin._poll_once()
        self.assertEqual(self.context.send_message.await_count, 1)

    async def test_only_failed_target_is_retried(self):
        self.add_subscription("a")
        self.add_subscription("b")
        self.prime([reset_row()])
        self.context.send_message.side_effect = [True, False, True]
        await self.plugin._poll_once()
        await self.plugin._poll_once()
        self.assertEqual(
            [c.args[0] for c in self.context.send_message.await_args_list], ["a", "b", "b"]
        )
        self.assertEqual(self.plugin._delivery_errors, {})

    async def test_exception_and_timeout_never_mark_delivered(self):
        self.add_subscription()
        self.prime([reset_row()])
        notice = parse_timeline(timeline(reset_row()))[0]
        for failure in (RuntimeError("adapter error"), asyncio.TimeoutError()):
            self.context.send_message.side_effect = failure
            await self.plugin._poll_once()
            self.assertFalse(self.plugin._store.seen(self.event().unified_msg_origin, notice))

    async def test_restart_recovers_24_hours_but_not_older_or_pre_subscription(self):
        self.add_subscription(at=NOW - 30 * 3600)
        await self.plugin.terminate()
        restored = await self.make_plugin()
        rows = [reset_row("old", NOW - 25 * 3600), reset_row("new", NOW - 3600)]
        self.prime(rows, forecast(at=NOW - 1800), restored)
        await restored._poll_once()
        self.assertEqual(self.context.send_message.await_count, 2)
        await restored.terminate()
        again = await self.make_plugin()
        self.prime(rows, forecast(at=NOW - 1800), again)
        await again._poll_once()
        self.assertEqual(self.context.send_message.await_count, 2)

    async def test_events_older_than_subscription_and_future_events_are_excluded(self):
        self.add_subscription(at=NOW - 60)
        self.prime([reset_row("before", NOW - 120), reset_row("future", NOW + 1)])
        await self.plugin._poll_once()
        self.context.send_message.assert_not_awaited()

    async def test_endpoint_failure_does_not_block_other_endpoint(self):
        self.add_subscription()
        self.prime([reset_row()], forecast())
        self.plugin._client.errors["timeline"] = "HTTP 503"
        await self.plugin._poll_once()
        self.assertEqual(self.context.send_message.await_count, 1)
        self.assertIn("额度重置预告", self.context.send_message.await_args.args[1].chain[0].text)

    async def test_no_subscriptions_no_background_request(self):
        await self.plugin._poll_once()
        self.plugin._client.refresh.assert_not_awaited()
        self.context.send_message.assert_not_awaited()

    async def test_stale_snapshot_only_appears_in_query_with_timestamp(self):
        self.add_subscription()
        self.prime([reset_row()])
        self.plugin._client.snapshots["timeline"].verified = False
        await self.plugin._poll_once()
        self.context.send_message.assert_not_awaited()
        text = (await collect(self.plugin.query(self.event())))[0]
        self.assertIn("缓存，可能已过期", text)
        self.assertIn("获取于", text)

    async def test_unsubscribe_during_fetch_prevents_send(self):
        self.add_subscription()
        self.prime([reset_row()])

        async def refresh(names):
            await collect(self.plugin.unsubscribe(self.event()))

        self.plugin._client.refresh.side_effect = refresh
        await self.plugin._poll_once()
        self.context.send_message.assert_not_awaited()
        self.assertEqual(self.plugin._store.subscriptions(), {})

    async def test_unsubscribe_cancels_inflight_send_and_later_notices(self):
        self.add_subscription()
        self.prime([reset_row(), reset_row("two")])
        entered = asyncio.Event()

        async def send(*args):
            entered.set()
            await asyncio.Event().wait()

        self.context.send_message.side_effect = send
        polling = asyncio.create_task(self.plugin._poll_once())
        await asyncio.wait_for(entered.wait(), 2)
        await collect(self.plugin.unsubscribe(self.event()))
        await asyncio.wait_for(polling, 2)
        self.assertEqual(self.context.send_message.await_count, 1)
        self.assertFalse(self.plugin._sending)

    async def test_terminate_cancels_send_and_blocks_commands(self):
        self.add_subscription()
        self.prime([reset_row()])
        entered = asyncio.Event()

        async def send(*args):
            entered.set()
            await asyncio.Event().wait()

        self.context.send_message.side_effect = send
        polling = asyncio.create_task(self.plugin._poll_once())
        await asyncio.wait_for(entered.wait(), 2)
        await self.plugin.terminate()
        await asyncio.gather(polling, return_exceptions=True)
        self.assertEqual(await collect(self.plugin.query(self.event())), [])
        self.assertTrue(self.plugin._client._closed)
        self.assertFalse(self.plugin._sending)

    async def test_concurrent_poll_cycles_do_not_duplicate(self):
        self.add_subscription()
        self.prime([reset_row()])
        await asyncio.gather(*(self.plugin._poll_once() for _ in range(5)))
        self.assertEqual(self.context.send_message.await_count, 1)

    async def test_status_reports_subscription_fetch_and_delivery_errors(self):
        self.add_subscription()
        self.plugin._delivery_errors[(self.event().unified_msg_origin, "Codex")] = "发送失败"
        self.plugin._client.errors["timeline"] = "HTTP 503"
        text = (await collect(self.plugin.status(self.event())))[0]
        self.assertIn("已订阅", text)
        self.assertIn("最近成功获取", text)
        self.assertIn("HTTP 503", text)
        self.assertIn("发送失败", text)

    async def test_initialize_is_idempotent_and_starts_only_one_scheduler(self):
        await self.plugin.terminate()
        plugin = plugin_module.CodexResetPlugin(self.context, {"poll_interval_seconds": 1})
        plugin._data_dir = lambda: Path(self.temp.name)
        self.addAsyncCleanup(plugin.terminate)
        await asyncio.gather(plugin.initialize(), plugin.initialize())
        task = plugin._task
        await plugin.initialize()
        self.assertIs(plugin._task, task)
        self.assertEqual(plugin._int_config("poll_interval_seconds", 120, 60, 86400), 60)
        await asyncio.sleep(0)
        self.assertFalse(task.done())

    async def test_unsubscribe_cleans_persistent_receipts(self):
        self.add_subscription()
        notice = parse_forecast(forecast(), NOW)[0]
        self.plugin._store.mark_sent(self.event().unified_msg_origin, notice)
        await collect(self.plugin.unsubscribe(self.event()))
        restored = ResetStore(Path(self.temp.name))
        self.assertEqual(restored.subscriptions(), {})
        self.assertFalse(restored.seen(self.event().unified_msg_origin, notice))

    async def test_slow_target_does_not_make_expired_snapshot_send_to_later_target(self):
        self.plugin.config["delivery_concurrency"] = 1
        self.add_subscription("a")
        self.add_subscription("b")
        self.prime([reset_row()])

        async def slow_send(*args):
            self.now += 181
            return True

        self.context.send_message.side_effect = slow_send
        await self.plugin._poll_once()
        self.assertEqual([c.args[0] for c in self.context.send_message.await_args_list], ["a"])
        notice = parse_timeline(timeline(reset_row()))[0]
        self.assertFalse(self.plugin._store.seen("b", notice))

    async def test_superseded_watch_is_not_sent_to_later_target(self):
        self.plugin.config["delivery_concurrency"] = 1
        self.add_subscription("a")
        self.add_subscription("b")
        self.prime(watch=forecast())

        async def new_watch_during_send(*args):
            self.prime(watch=forecast("new"))
            return True

        self.context.send_message.side_effect = new_watch_during_send
        await self.plugin._poll_once()
        self.assertEqual(self.context.send_message.await_count, 1)

    async def test_scheduler_automatically_resumes_existing_subscriptions(self):
        self.add_subscription()
        self.prime([reset_row()])
        sent = asyncio.Event()

        async def send(*args):
            sent.set()
            return True

        self.context.send_message.side_effect = send
        self.plugin._task = asyncio.create_task(self.plugin._scheduler())
        await asyncio.wait_for(sent.wait(), 2)
        await self.plugin.terminate()
        self.assertTrue(self.plugin._task.done())

    async def test_manual_query_finishes_without_reply_during_unload(self):
        self.plugin._client.refresh = types.MethodType(
            type(self.plugin._client).refresh, self.plugin._client
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def get(name):
            entered.set()
            await release.wait()
            data = timeline() if name == "timeline" else forecast()
            return data, None

        self.plugin._client._get = get
        querying = asyncio.create_task(collect(self.plugin.query(self.event())))
        await asyncio.wait_for(entered.wait(), 2)
        closing = asyncio.create_task(self.plugin.terminate())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(closing, 2)
        self.assertEqual(await querying, [])

    def gemini(self, next_rows=(), other_rows=(), plugin=None):
        plugin = plugin or self.plugin
        plugin._client.snapshots.update(
            {
                "nextreset": Snapshot(
                    next_data(*next_rows, now=self.now), self.now, self.now + 300, True
                ),
                "geminireset": Snapshot(
                    gem_data(*other_rows, now=self.now), self.now, self.now + 60, True
                ),
            }
        )

    def sent_texts(self):
        return [c.args[1].chain[0].text for c in self.context.send_message.await_args_list]

    async def test_known_session_gets_both_products_and_no_historical_gemini(self):
        self.add_subscription(products=("Codex",))
        self.add_subscription(at=NOW, products=("Gemini",))
        restored = await self.make_plugin()
        self.prime([reset_row()], plugin=restored)
        self.gemini([next_event("110", at=NOW - 10), next_event()], [gem_event()], restored)
        await restored._poll_once()
        texts = self.sent_texts()
        self.assertEqual(len(texts), 2)
        self.assertIn("Codex", texts[0])
        self.assertIn("Gemini", texts[1])
        await collect(restored.unsubscribe(self.event()))
        self.now += 5
        self.prime([reset_row("new", self.now)], plugin=restored)
        self.gemini([next_event("333", at=self.now)], plugin=restored)
        await restored._poll_once()
        self.assertEqual(self.sent_texts(), texts)

    async def test_recovery_after_complete_outage_preserves_stage_time_and_restart(self):
        self.plugin._client.snapshots.clear()
        self.plugin._client.errors = dict.fromkeys(
            ("timeline", "forecast", "nextreset", "geminireset"), "HTTP 503"
        )
        reply = (await collect(self.plugin.subscribe(self.event())))[0]
        self.assertIn("近 24 小时", reply)
        self.assertIn("NextReset", reply)
        self.now += 1800
        restored = await self.make_plugin()
        self.gemini(
            [next_event(state="confirmed", at=NOW - 600, confirmed=NOW + 1200)],
            [gem_event(at=NOW - 600)],
            restored,
        )
        await restored._poll_once()
        self.assertEqual(len(self.sent_texts()), 1)
        self.assertIn("额度已重置", self.sent_texts()[0])
        self.assertIn("15:20", self.sent_texts()[0])
        self.assertIn("/222", self.sent_texts()[0])

    async def test_two_feeds_merge_after_restart_and_later_confirmation(self):
        self.add_subscription()
        self.gemini(other_rows=[gem_event()])
        self.plugin._client.errors["nextreset"] = "HTTP 503"
        await self.plugin._poll_once()
        self.assertIn("geminireset.com", self.sent_texts()[0])
        self.now += 600
        plugin = await self.make_plugin()
        self.gemini([next_event(state="rolling_out")], [gem_event()], plugin)
        await plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 1)
        self.gemini([next_event(state="confirmed", confirmed=self.now)], [gem_event()], plugin)
        await plugin._poll_once()
        self.assertIn("nextreset.org", self.sent_texts()[1])
        self.gemini([], [gem_event("222")], plugin)
        await plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 2)

    async def test_gemini_24h_boundary_and_independent_retries(self):
        self.add_subscription("a")
        self.add_subscription("b")
        self.now += 90000
        self.gemini(
            [
                next_event("old", "confirmed", NOW, NOW + 3599),
                next_event("valid", "confirmed", NOW, NOW + 3600),
            ]
        )
        self.context.send_message.side_effect = [False, True, True]
        await self.plugin._poll_once()
        await self.plugin._poll_once()
        self.assertEqual(
            [c.args[0] for c in self.context.send_message.await_args_list], ["a", "b", "a"]
        )

    async def test_stale_confirmation_suppresses_secondary_watch_until_recovery(self):
        self.add_subscription()
        self.gemini([next_event(state="confirmed", confirmed=NOW)], [gem_event()])
        self.plugin._client.errors["nextreset"] = "HTTP 503"
        await self.plugin._poll_once()
        self.assertFalse(self.sent_texts())
        self.plugin._client.errors.clear()
        await self.plugin._poll_once()
        self.assertIn("额度已重置", self.sent_texts()[0])

    async def test_public_query_shows_both_without_sending_and_unified_commands(self):
        self.prime([reset_row()])
        self.gemini([next_event()], [gem_event()])
        reply = (await collect(self.plugin.query(self.event())))[0]
        self.assertIn("Codex", reply)
        self.assertIn("Gemini", reply)
        self.assertIn("nextreset.org", reply)
        self.assertIn("codex-reset.com", reply)
        self.assertEqual(
            [
                getattr(self.plugin, n).command_name
                for n in ("query", "subscribe", "unsubscribe", "status")
            ],
            ["额度重置", "额度订阅", "额度退订", "额度状态"],
        )
        self.assertFalse(self.sent_texts())

    async def test_slow_group_does_not_hold_successful_delivery_or_repeat_it(self):
        self.add_subscription("slow")
        self.add_subscription("ok")
        self.gemini(other_rows=[gem_event()])
        blocked = asyncio.Event()
        delivered = asyncio.Event()
        release = asyncio.Event()

        async def send(umo, chain):
            if umo == "slow":
                blocked.set()
                await release.wait()
                self.now += 60
                raise TimeoutError()
            delivered.set()
            return True

        self.context.send_message.side_effect = send
        task = asyncio.create_task(self.plugin._poll_once())
        try:
            await asyncio.wait_for(blocked.wait(), 2)
            await asyncio.wait_for(delivered.wait(), 2)
            self.assertFalse(task.done())
        finally:
            release.set()
            await asyncio.wait_for(task, 2)
        self.assertIn(("slow", "Gemini"), self.plugin._delivery_errors)
        self.now += 60
        self.gemini(other_rows=[gem_event()])
        self.context.send_message.side_effect = None
        await self.plugin._poll_once()
        self.assertEqual(
            [c.args[0] for c in self.context.send_message.await_args_list], ["slow", "ok", "slow"]
        )
        self.assertFalse(self.plugin._delivery_errors)

    async def test_saturated_workers_prioritize_untried_targets_after_expiry(self):
        self.plugin.config["delivery_concurrency"] = 2
        for name in ("slow-1", "slow-2", "normal"):
            self.add_subscription(name)
        failed = asyncio.Event()
        calls = []

        async def send(umo, chain):
            calls.append(umo)
            if umo.startswith("slow"):
                if len(calls) == 2:
                    self.now += 60
                    failed.set()
                await failed.wait()
                raise TimeoutError()
            return True

        self.context.send_message.side_effect = send
        self.gemini(other_rows=[gem_event()])
        await asyncio.wait_for(self.plugin._poll_once(), 2)
        self.assertEqual(calls, ["slow-1", "slow-2"])
        self.now = NOW + 120
        self.gemini(other_rows=[gem_event()])
        await self.plugin._poll_once()
        self.assertEqual(calls[2], "normal")
        self.assertEqual(calls.count("normal"), 1)

    async def test_bound_and_order_with_many_chats(self):
        self.plugin.config["delivery_concurrency"] = 3
        for i in range(13):
            self.add_subscription(str(i))
        self.prime([reset_row("first", NOW - 10), reset_row("second", NOW)])
        active = set()
        counts = {}
        peak = 0

        async def send(umo, chain):
            nonlocal peak
            self.assertNotIn(umo, active)
            active.add(umo)
            peak = max(peak, len(active))
            counts.setdefault(umo, []).append(chain.chain[0].text.splitlines()[1])
            await asyncio.sleep(0.004)
            active.remove(umo)
            return True

        self.context.send_message.side_effect = send
        await self.plugin._poll_once()
        await self.plugin._poll_once()
        self.assertEqual(peak, 3)
        self.assertEqual(len(counts), 13)
        self.assertTrue(
            all(len(v) == 2 and "14:59" in v[0] and "15:00" in v[1] for v in counts.values())
        )

    async def test_independent_subscriptions_filters_modes_and_feed_requests(self):
        self.gemini()
        reply = (await collect(self.plugin.subscribe(self.event("a"), "cOdEX")))[0]
        self.assertNotIn("Gemini", reply)
        self.plugin._client.refresh.assert_awaited_once_with(("timeline", "forecast"))
        await self.plugin._poll_once()
        self.plugin._client.refresh.assert_awaited_with(("timeline", "forecast"))
        self.now += 5
        await collect(self.plugin.subscribe(self.event("b"), "Gemini", CONFIRMED))
        self.plugin._client.refresh.assert_awaited_with(("nextreset", "geminireset"))
        self.now += 5
        self.prime(watch=forecast(at=self.now))
        self.gemini([next_event(at=self.now)])
        await self.plugin._poll_once()
        self.assertEqual([c.args[0] for c in self.context.send_message.await_args_list], ["a"])
        self.assertIn("Codex", self.sent_texts()[0])
        self.now += 5
        self.prime([reset_row(at=self.now)])
        self.gemini([next_event(state="confirmed", at=NOW + 10, confirmed=self.now)])
        await self.plugin._poll_once()
        self.assertEqual(
            [c.args[0] for c in self.context.send_message.await_args_list], ["a", "a", "b"]
        )
        self.assertIn("Gemini", self.sent_texts()[-1])
        text = (await collect(self.plugin.status(self.event("b"))))[0]
        self.assertIn("Codex：未订阅", text)
        self.assertIn("Gemini：已订阅（仅确认）", text)
        single = (await collect(self.plugin.query(self.event("b"), "Gemini")))[0]
        self.assertIn("Gemini", single)
        self.assertNotIn("Codex", single)

    async def test_change_mode_and_add_product_preserve_other_start_and_receipts(self):
        event = self.event()
        await collect(self.plugin.subscribe(event, "Codex", CONFIRMED))
        self.now += 10
        self.prime([reset_row(at=self.now)], forecast("other", at=self.now))
        await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 1)
        self.now += 10
        await collect(self.plugin.subscribe(event, "Gemini"))
        await collect(self.plugin.subscribe(event, "Codex", FULL))
        self.now += 10
        await collect(self.plugin.subscribe(event, "全部"))
        expected = {
            "Codex": Subscription(NOW, NOW + 20),
            "Gemini": Subscription(NOW + 20, NOW + 20),
        }
        self.assertEqual(self.plugin._store.subscriptions()[event.unified_msg_origin], expected)
        restored = await self.make_plugin()
        self.prime([reset_row(at=NOW + 10)], forecast("other", at=NOW + 10), restored)
        self.gemini([next_event(at=NOW + 10)], plugin=restored)
        await restored._poll_once()
        self.assertEqual(len(self.sent_texts()), 1)
        self.prime(watch=forecast("third", at=self.now), plugin=restored)
        self.gemini([next_event("444", at=self.now)], plugin=restored)
        await restored._poll_once()
        self.assertEqual(len(self.sent_texts()), 3)
        await collect(restored.unsubscribe(event, "Gemini"))
        self.assertEqual(
            restored._store.subscriptions(),
            {event.unified_msg_origin: {"Codex": expected["Codex"]}},
        )
        self.assertTrue(
            restored._store.seen(event.unified_msg_origin, parse_timeline(timeline(reset_row()))[0])
        )
        await collect(restored.unsubscribe(event, "全部"))
        self.assertFalse(restored._store.subscriptions())

    async def test_invalid_product_and_mode_do_not_change_subscriptions(self):
        event = self.event()
        await collect(self.plugin.subscribe(event, "全部", CONFIRMED))
        before = self.plugin._store.subscriptions()
        for cmd in (
            self.plugin.subscribe(event, "Gemni"),
            self.plugin.subscribe(event, "Codex", "错字"),
            self.plugin.subscribe(event, "Codex", FULL, "额外"),
            self.plugin.unsubscribe(event, "不支持"),
            self.plugin.unsubscribe(event, "全部", "额外"),
        ):
            self.assertTrue(await collect(cmd))
            self.assertEqual(self.plugin._store.subscriptions(), before)
        self.assertEqual({x.mode for x in before[event.unified_msg_origin].values()}, {CONFIRMED})

    async def test_unsubscribe_one_product_during_send_preserves_other(self):
        self.add_subscription("a")
        entered = asyncio.Event()
        sent = []

        async def send(umo, chain):
            if "Codex" in chain.chain[0].text:
                entered.set()
                await asyncio.Event().wait()
            sent.append(chain.chain[0].text)
            return True

        self.context.send_message.side_effect = send
        self.prime([reset_row()])
        self.gemini([next_event()])
        task = asyncio.create_task(self.plugin._poll_once())
        await asyncio.wait_for(entered.wait(), 2)
        await collect(self.plugin.unsubscribe(self.event("a"), "Codex"))
        await asyncio.wait_for(task, 2)
        self.assertEqual(len(sent), 1)
        self.assertIn("Gemini", sent[0])
        self.assertEqual(list(self.plugin._store.subscriptions()["a"]), ["Gemini"])

    async def test_unsubscribe_other_product_while_sending_keeps_first_receipt(self):
        self.add_subscription("a")
        self.prime([reset_row()])
        self.gemini([next_event()])
        entered = asyncio.Event()
        release = asyncio.Event()

        async def send(umo, chain):
            entered.set()
            await release.wait()
            return True

        self.context.send_message.side_effect = send
        task = asyncio.create_task(self.plugin._poll_once())
        await asyncio.wait_for(entered.wait(), 2)
        await collect(self.plugin.unsubscribe(self.event("a"), "Gemini"))
        release.set()
        await asyncio.wait_for(task, 2)
        await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 1)
        self.assertIn("Codex", self.sent_texts()[0])
        self.assertTrue(self.plugin._store.seen("a", parse_timeline(timeline(reset_row()))[0]))

    async def test_mode_change_during_confirmation_does_not_lose_receipt(self):
        self.add_subscription("a")
        self.prime([reset_row()])
        started = asyncio.Event()
        release = asyncio.Event()

        async def send(umo, chain):
            started.set()
            await release.wait()
            return True

        self.context.send_message.side_effect = send
        task = asyncio.create_task(self.plugin._poll_once())
        await asyncio.wait_for(started.wait(), 2)
        await collect(self.plugin.subscribe(self.event("a"), "Codex", CONFIRMED))
        release.set()
        await asyncio.wait_for(task, 2)
        await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 1)

    async def test_retraction_for_only_the_delivered_group_once_across_restart(self):
        self.add_subscription("a")
        self.add_subscription("b")
        self.gemini([next_event()], [gem_event()])
        self.context.send_message.side_effect = [True, False]
        await self.plugin._poll_once()
        await collect(self.plugin.subscribe(self.event("c"), "Gemini"))
        self.now += 30
        self.gemini(
            [next_event(), next_event(revision=2, modelScope={"gemini": False})], [gem_event()]
        )
        self.context.send_message.side_effect = None
        self.context.send_message.reset_mock()
        await self.plugin._poll_once()
        self.assertEqual([c.args[0] for c in self.context.send_message.await_args_list], ["a"])
        self.assertIn("不再包括 Gemini", self.sent_texts()[0])
        self.assertNotIn("额度重置预告", (await collect(self.plugin.query(self.event())))[0])
        restored = await self.make_plugin()
        self.gemini(
            [next_event(), next_event(revision=2, modelScope={"gemini": False})],
            [gem_event()],
            restored,
        )
        await restored._poll_once()
        self.assertEqual(len(self.sent_texts()), 1)

    async def test_retraction_during_translation_cannot_release_old_alert(self):
        self.add_subscription("a")
        row = next_event()
        row["evidence"][0]["text"] = "We are rolling out a quota reset."
        self.gemini([row], [gem_event()])
        self.configure_ai()

        async def revoke(**kwargs):
            self.gemini([next_event(state="cancelled", revision=2)], [gem_event()])
            return Mock(completion_text="NONE")

        self.context.llm_generate.side_effect = revoke
        await self.plugin._poll_once()
        await self.plugin._poll_once()
        self.context.llm_generate.assert_awaited_once()
        self.context.send_message.assert_not_awaited()

    async def test_no_retraction_for_missing_expired_or_inaccessible_source(self):
        self.add_subscription("a")
        self.gemini([next_event()])
        await self.plugin._poll_once()
        self.gemini()
        await self.plugin._poll_once()
        self.gemini([next_event(state="expired_unconfirmed")], [gem_event()])
        await self.plugin._poll_once()
        self.gemini([next_event(state="cancelled")], [gem_event()])
        self.plugin._client.errors["nextreset"] = "HTTP 503"
        await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 1)
        self.plugin._client.errors.clear()
        await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 2)
        self.assertIn("撤回", self.sent_texts()[-1])

    async def test_codex_retraction_retries_then_stops_and_confirmed_takes_precedence(self):
        self.add_subscription()
        self.prime(watch=forecast())
        await self.plugin._poll_once()
        self.prime(watch=forecast(state="expired"))
        await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 1)
        self.prime(watch=forecast(state="withdrawn"))
        self.context.send_message.side_effect = [False, True]
        for _ in range(3):
            await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 3)
        self.assertIn("撤回", self.sent_texts()[-1])
        self.context.send_message.side_effect = None
        self.prime([reset_row()], forecast(state="withdrawn"))
        await self.plugin._poll_once()
        self.assertIn("额度已重置", self.sent_texts()[-1])
        self.assertEqual(len(self.sent_texts()), 4)
        self.prime([reset_row(announcement_state="cancelled")])
        await self.plugin._poll_once()
        await self.plugin._poll_once()
        self.assertIn("撤回", self.sent_texts()[-1])
        self.assertEqual(len(self.sent_texts()), 5)

    async def test_same_second_unsubscribe_and_resubscribe_discards_old_queue(self):
        self.plugin.config["delivery_concurrency"] = 1
        self.add_subscription("a")
        self.add_subscription("b", at=NOW)
        self.prime([reset_row()])

        async def replace(umo, chain):
            await collect(self.plugin.unsubscribe(self.event("b")))
            await collect(self.plugin.subscribe(self.event("b")))
            return True

        self.context.send_message.side_effect = replace
        await self.plugin._poll_once()
        await self.plugin._poll_once()
        self.assertEqual([c.args[0] for c in self.context.send_message.await_args_list], ["a"])

    async def test_simultaneous_product_edits_and_private_sessions_are_isolated(self):
        event = self.event("qq:FriendMessage:123")
        other = self.event("qq:GroupMessage:123")
        await asyncio.gather(
            collect(self.plugin.subscribe(event, "codex", CONFIRMED)),
            collect(self.plugin.subscribe(event, "gemini")),
            collect(self.plugin.subscribe(other, "gemini", CONFIRMED)),
        )
        rules = self.plugin._store.subscriptions()
        self.assertEqual(rules[event.unified_msg_origin]["Codex"].mode, CONFIRMED)
        self.assertEqual(rules[event.unified_msg_origin]["Gemini"].mode, FULL)
        self.assertEqual(list(rules[other.unified_msg_origin]), ["Gemini"])
        self.assertEqual(rules[other.unified_msg_origin]["Gemini"].mode, CONFIRMED)

    async def test_recovered_chat_gets_a_turn_even_after_all_failed(self):
        self.plugin.config["delivery_concurrency"] = 1
        self.add_subscription("still-slow")
        self.add_subscription("recovered")
        self.gemini(other_rows=[gem_event()])
        self.context.send_message.return_value = False
        await self.plugin._poll_once()
        self.assertEqual(len(self.plugin._delivery_errors), 2)
        received = []

        async def deliver(umo, chain):
            if umo == "still-slow":
                self.now += 60
                raise TimeoutError()
            received.append(umo)
            return True

        self.context.send_message.side_effect = deliver
        for i in range(1, 4):
            self.now = NOW + 120 * i
            self.gemini(other_rows=[gem_event()])
            await self.plugin._poll_once()
        self.assertEqual(received, ["recovered"])
        self.assertEqual(set(self.plugin._delivery_errors), {("still-slow", "Gemini")})

    async def test_stopped_notifications_do_not_report_pending_retry(self):
        self.add_subscription(products=("Codex",))
        self.prime(watch=forecast())
        self.context.send_message.return_value = False
        await self.plugin._poll_once()
        self.assertIn("投递", (await collect(self.plugin.status(self.event())))[0])
        self.prime(watch=forecast(state="withdrawn"))
        await self.plugin._poll_once()
        self.assertNotIn("投递", (await collect(self.plugin.status(self.event())))[0])
        self.context.send_message.assert_awaited_once()

    async def test_retracted_watch_after_a_confirmation_does_not_cancel_the_reset(self):
        self.add_subscription()
        self.prime(watch=forecast())
        await self.plugin._poll_once()
        self.prime([reset_row()])
        await self.plugin._poll_once()
        self.prime(watch=forecast(state="withdrawn"))
        await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 2)
        self.assertIn("已重置", self.sent_texts()[-1])
        self.prime([reset_row(announcement_state="retracted")])
        await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 3)
        self.assertIn("撤回", self.sent_texts()[-1])

    async def test_mode_change_keeps_corrections_for_already_delivered_watches(self):
        self.add_subscription(products=("Gemini",))
        self.gemini([next_event()])
        await self.plugin._poll_once()
        self.now += 30
        await collect(self.plugin.subscribe(self.event(), "Gemini", CONFIRMED))
        self.gemini([next_event(state="retracted", revision=2), next_event("333")])
        await self.plugin._poll_once()
        await self.plugin._poll_once()
        self.assertEqual(len(self.sent_texts()), 2)
        self.assertIn("撤回", self.sent_texts()[-1])
