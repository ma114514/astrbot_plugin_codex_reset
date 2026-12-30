import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

from common import NOW

from astrbot_plugin_codex_reset.models import Notice
from astrbot_plugin_codex_reset.translation import Translator, clean


class TranslationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = Mock(
            llm_generate=AsyncMock(return_value=Mock(completion_text="NONE")),
            get_using_provider_async=AsyncMock(return_value=None),
        )
        self.config = {"translation_provider_id": "custom-model"}
        self.notice = Notice("reset", "1", NOW, "Enjoy!")

    async def test_custom_model_omits_empty_translation_and_caches_none(self):
        ai = Translator(self.context, self.config)
        for _ in range(2):
            self.assertEqual(await ai.translate(self.notice), "")
        self.context.llm_generate.assert_awaited_once()
        self.assertEqual(
            self.context.llm_generate.await_args.kwargs["chat_provider_id"], "custom-model"
        )
        self.context.get_using_provider_async.assert_not_awaited()
        self.assertFalse(ai.error)

    async def test_off_or_missing_text_never_calls_provider(self):
        self.assertFalse(
            await Translator(self.context, {"ai_translation": False}).translate(self.notice)
        )
        self.assertFalse(
            await Translator(self.context, {}).translate(Notice("watch", "2", NOW, ""))
        )
        self.context.get_using_provider_async.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()

    async def test_missing_default_model(self):
        ai = Translator(self.context, {})
        self.assertFalse(await ai.translate(self.notice))
        self.assertIn("未找到可用模型", ai.error)
        self.context.llm_generate.assert_not_awaited()

    async def test_timeout_cooldown(self):
        async def stalled(**kwargs):
            await asyncio.Event().wait()

        self.context.llm_generate.side_effect = stalled
        ai = Translator(self.context, self.config)
        ai.timeout = 0.02
        for _ in range(2):
            self.assertFalse(await ai.translate(self.notice))
        self.assertIn("超时", ai.error)
        self.context.llm_generate.assert_awaited_once()

    def test_invalid_or_contradictory_output_is_rejected(self):
        for candidate in (
            "English",
            "预计明天",
            "现在已重置",
            "点击 https://example.org",
            "下午四点前重置",
            "请享用",
            "注意\n所有人",
            "你的额度已到账",
            "说明" * 50,
        ):
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                clean(candidate)
        self.assertEqual(clean("仅涉及 Gemini 3.5 的周额度。"), "仅涉及 Gemini 3.5 的周额度。")
