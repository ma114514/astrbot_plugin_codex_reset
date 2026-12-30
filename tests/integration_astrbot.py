"""在独立 AstrBot 数据目录中安装 ZIP，使用内存中的 OneBot 对端。"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

NAME = "astrbot_plugin_codex_reset"


async def exercise(root, archive):
    from aiocqhttp import Event
    from aiocqhttp.api_impl import ResultStore
    from astrbot import __version__
    from astrbot.core import astrbot_config as config
    from astrbot.core import db_helper, sp
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.pipeline.context import PipelineContext
    from astrbot.core.pipeline.process_stage.method.star_request import StarRequestSubStage
    from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter
    from astrbot.core.star.context import Context
    from astrbot.core.star.star_manager import PluginManager
    from astrbot.core.umop_config_router import UmopConfigRouter
    from astrbot.core.utils.metrics import Metric

    print("AstrBot", __version__)
    config["wake_prefix"] = ["/"]
    config["admins_id"] = ["99"]
    router = UmopConfigRouter(sp)
    await router.initialize()
    profiles = AstrBotConfigManager(config, router, sp)
    await profiles.initialize()
    adapter = AiocqhttpAdapter(
        {"id": "test-qq", "ws_reverse_host": "localhost", "ws_reverse_port": 0},
        {},
        asyncio.Queue(),
    )
    platforms = SimpleNamespace(platform_insts=[adapter], get_insts=lambda: [adapter])
    context = Context(
        asyncio.Queue(),
        config,
        db_helper,
        Mock(),
        platforms,
        Mock(),
        Mock(),
        SimpleNamespace(default_persona=""),
        profiles,
        Mock(),
        Mock(),
    )
    manager = PluginManager(context, config)
    manager.reserved_plugin_path = str(root / "no-builtins")
    copy = root / archive.name
    shutil.copyfile(archive, copy)
    pipeline = PipelineContext(config, manager, "default")
    waking, handlers = WakingCheckStage(), StarRequestSubStage()
    await waking.initialize(pipeline)
    await handlers.initialize(pipeline)
    ids = iter(range(1, 100))

    async def dispatch(text, group=1234, sender=99):
        raw = Event(
            {
                "time": 1800000000,
                "self_id": 101,
                "post_type": "message",
                "message_type": "group" if group else "private",
                "sub_type": "normal",
                "message_id": next(ids),
                "group_id": group,
                "user_id": sender,
                "sender": {"user_id": sender, "nickname": "测试成员"},
                "message": [{"type": "text", "data": {"text": text}}],
                "raw_message": text,
            }
        )
        event = adapter.create_event(await adapter.convert_message(raw))
        await waking.process(event)
        replies = []
        if not event.is_stopped():
            async for _ in handlers.process(event):
                if result := event.get_result():
                    replies.extend(part.text for part in result.chain)
        return "\n".join(replies)

    import time

    from common import (
        forecast,
        gem_data,
        gem_event,
        iso,
        next_data,
        next_event,
        reset_row,
        timeline,
    )

    start = clock = int(time.time())
    feeds = {}
    calls, sent = [], []
    reject = {5678}
    ready = asyncio.Event()

    class Peer:
        async def send(self, data):
            request = json.loads(data)
            action, params = request["action"], request["params"]
            assert action in ("send_group_msg", "send_private_msg"), action
            target = params["group_id" if action == "send_group_msg" else "user_id"]
            text = "".join(p["data"]["text"] for p in params["message"])
            failed = target in reject
            if failed:
                reject.remove(target)
                await asyncio.wait_for(ready.wait(), 3)
            else:
                sent.append((target, text))
                if target == 1234:
                    ready.set()
            asyncio.get_running_loop().call_soon(
                ResultStore.add,
                {
                    "status": "failed" if failed else "ok",
                    "retcode": 100 if failed else 0,
                    "data": None if failed else {"message_id": len(sent)},
                    "echo": request["echo"],
                },
            )

    adapter.bot._wsr_api_clients["101"] = Peer()

    def request(url, **kwargs):
        calls.append(url)
        body = feeds[url]
        result = Mock(status=200, headers={}, json=AsyncMock(return_value=body))
        response = AsyncMock()
        response.__aenter__.return_value = result
        return response

    async def control_polling():
        instance = context.get_registered_star(NAME).star_cls
        instance._task.cancel()
        await asyncio.gather(instance._task, return_exceptions=True)
        instance._now = lambda: clock
        instance._client.now = instance._now
        assert not instance._translator.enabled
        return instance

    def preferences(instance):
        return {
            (umo, product): (rule.since, rule.watch_since, rule.mode)
            for umo, rules in instance._subscriptions.items()
            for product, rule in rules.items()
        }

    def messages(target):
        return [text for to, text in sent if to == target]

    with (
        patch.object(Metric, "upload", new=AsyncMock()),
        patch("aiohttp.ClientSession.get", side_effect=request),
    ):
        await manager.install_plugin_from_file(str(copy))
        metadata = context.get_registered_star(NAME)
        assert metadata.initialized
        assert Path(metadata.module.__file__).is_relative_to(root / "data/plugins")
        assert metadata.config["delivery_concurrency"] == 4
        metadata.config.update(ai_translation=False)
        await metadata.config.save_config_async()
        assert await manager.reload(NAME) == (True, None)
        plugin = await control_polling()
        endpoints = sys.modules[type(plugin._client).__module__].ENDPOINTS

        def publish(*events, codex=None):
            forecasts = forecast("test", at=start + 60, window=None) if codex else forecast()
            if not codex:
                forecasts["latest_alert"] = None
            feeds.update(
                {
                    endpoints["timeline"]: dict(
                        timeline(*([codex] if codex else [])), updated_at=iso(clock)
                    ),
                    endpoints["forecast"]: dict(forecasts, updated_at=iso(clock)),
                    endpoints["nextreset"]: next_data(*events, now=clock),
                    endpoints["geminireset"]: gem_data(
                        *([gem_event(at=start + 60)] if events else []), now=clock
                    ),
                }
            )

        publish()
        await dispatch("/额度订阅 Codex", sender=20)
        assert not plugin._subscriptions and not calls
        sent.clear()
        ready.clear()
        reply = await dispatch("/额度重置 Codex", sender=20)
        assert "Codex" in reply and "Gemini" not in reply, reply
        assert set(calls) == {endpoints["forecast"], endpoints["timeline"]}
        assert "Codex（预告和确认）" in await dispatch("/额度订阅 Codex")
        assert "Gemini（仅确认）" in await dispatch("/额度订阅 Gemini 仅确认")
        assert "Gemini（预告和确认）" in await dispatch("/额度订阅 Gemini", group=5678)
        assert "Gemini（预告和确认）" in await dispatch("/额度订阅 Gemini", group=0)
        assert len(plugin._subscriptions) == 3 and not sent, plugin._subscriptions
        assert "Gemini：已订阅（仅确认）" in await dispatch("/额度状态")
        assert "Codex：未订阅" in await dispatch("/额度状态", group=0)
        assert "产品请填" in await dispatch("/额度退订 错字")
        assert "Gemini：已订阅" in await dispatch("/额度状态")

        clock += 300
        codex = reset_row("test", at=start + 60)
        publish(next_event(at=start + 60), codex=codex)
        await plugin._poll_once()
        assert not reject and ready.is_set(), (sent, reject)
        assert len(sent) == 2 and not messages(5678), sent
        assert "Codex 额度已重置" in messages(1234)[0]
        assert "额度重置预告" in messages(99)[0]
        assert "投递" in await dispatch("/额度状态", group=5678)
        await plugin._poll_once()
        assert len(sent) == 3 and messages(5678) == messages(99), sent
        assert not plugin._delivery_errors

        clock += 300
        publish(
            next_event(at=start + 60, state="confirmed", confirmed=clock, revision=2), codex=codex
        )
        await plugin._poll_once()
        assert len(sent) == 6, sent
        for target in (1234, 5678, 99):
            assert "Gemini（Antigravity） 额度已重置" in messages(target)[-1]
        assert "仍订阅 Codex" in await dispatch("/额度退订 Gemini")
        assert "Gemini：未订阅" in await dispatch("/额度状态")

        clock += 300
        publish(
            next_event(at=start + 60, revision=3, modelScope={"gemini": False}, evidence=[]),
            codex=codex,
        )
        await plugin._poll_once()
        assert len(sent) == 8 and len(messages(1234)) == 2, sent
        assert all("不再包括 Gemini" in messages(to)[-1] for to in (5678, 99))
        assert all("https://x.com/official/status/111" in messages(to)[-1] for to in (5678, 99))
        saved = preferences(plugin)
        assert len(saved) == 3
        old = plugin
        assert await manager.reload(NAME) == (True, None)
        assert old._closed
        plugin = await control_polling()
        assert preferences(plugin) == saved, (preferences(plugin), saved)
        clock += 300
        publish(
            next_event(at=start + 60, revision=3, modelScope={"gemini": False}, evidence=[]),
            codex=codex,
        )
        await plugin._poll_once()
        assert len(sent) == 8, sent
        assert all(plugin._client.fresh(name) for name in endpoints), (
            plugin._client.errors,
            plugin._client.next_allowed,
        )
        for target in (1234, 5678, 0):
            assert "已退订" in await dispatch("/额度退订", group=target)
        assert not plugin._store.subscriptions()
        print(
            "OneBot group / group / private deliveries:",
            [len(messages(to)) for to in (1234, 5678, 99)],
        )
        print(
            "Permissions, selective subscriptions, retry, correction and restart deduplication passed"
        )
        await manager.turn_off_plugin(NAME)
        assert plugin._closed and plugin._client._closed


async def run(root, archive):
    from astrbot.core import db_helper, sp

    try:
        await db_helper.initialize()
        await sp.initialize()
        await exercise(root, archive)
    finally:
        await sp.close()
        await db_helper.engine.dispose()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        for item in ("config", "plugins"):
            (Path(directory) / "data" / item).mkdir(parents=True)
        os.environ["ASTRBOT_ROOT"] = directory
        sys.path.insert(0, directory)
        asyncio.run(run(Path(directory), Path(sys.argv[1]).resolve()))
    print(NAME, "ZIP install, commands, simulated OneBot, reload and shutdown passed")
