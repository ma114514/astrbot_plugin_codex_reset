import asyncio
import unittest
from email.utils import formatdate
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from common import NOW, forecast, gem_data, iso, next_data, reset_row, timeline

from astrbot_plugin_codex_reset.client import USER_AGENT, ResetClient


class Response:
    def __init__(self, status=200, data=None, headers=None):
        self.status = status
        self.headers = headers or {}
        self.json = AsyncMock(return_value=data)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = NOW
        self.client = ResetClient(now=lambda: self.now)
        self.addAsyncCleanup(self.client.close)

    async def test_concurrent_queries_share_per_endpoint_request_and_cache(self):
        self.client._get = AsyncMock(
            side_effect=lambda name: (
                {
                    "timeline": timeline(reset_row()),
                    "forecast": forecast(),
                    "nextreset": next_data(),
                    "geminireset": gem_data(),
                }[name],
                None,
            )
        )
        await asyncio.gather(*(self.client.refresh() for _ in range(20)))
        self.assertEqual(self.client._get.await_count, 4)
        self.assertTrue(self.client.fresh("timeline"))
        self.now += 59
        await self.client.refresh()
        self.assertEqual(self.client._get.await_count, 4)
        self.now += 1
        await self.client.refresh()
        self.assertEqual(self.client._get.await_count, 7)
        self.assertTrue(self.client.fresh("nextreset"))
        self.assertEqual(self.client.next_allowed["nextreset"], NOW + 300)

    async def test_failure_keeps_cache_but_prevents_automatic_notification(self):
        self.client._get = AsyncMock(return_value=(timeline(reset_row()), iso(NOW + 180)))
        await self.client.fetch("timeline")
        original = self.client.snapshots["timeline"]
        self.now += 60
        self.client._get.side_effect = asyncio.TimeoutError()
        await self.client.fetch("timeline")
        self.assertIs(self.client.snapshots["timeline"], original)
        self.assertFalse(self.client.fresh("timeline"))
        self.assertIn("timeline", self.client.errors)

    async def test_invalid_json_shape_or_expiry_is_not_saved(self):
        for payload, expiry in (({}, None), (timeline(), iso(NOW - 1)), (timeline(), "invalid")):
            with self.subTest(expiry=expiry):
                self.client.next_allowed["timeline"] = 0
                self.client._get = AsyncMock(return_value=(payload, expiry))
                await self.client.fetch("timeline")
                self.assertNotIn("timeline", self.client.snapshots)

    async def test_endpoint_failures_are_independent(self):
        async def get(name):
            if name == "timeline":
                raise ValueError("bad JSON")
            if name == "nextreset":
                return next_data(), None
            if name == "geminireset":
                return gem_data(), None
            return forecast(), iso(NOW + 180)

        self.client._get = get
        await self.client.refresh()
        self.assertFalse(self.client.fresh("timeline"))
        self.assertTrue(self.client.fresh("forecast"))

    async def test_http_429_retry_after_blocks_commands_too(self):
        response = Response(429, headers={"Retry-After": "600"})
        session = Mock(get=Mock(return_value=response), close=AsyncMock())
        self.client._session = session
        await self.client.fetch("timeline")
        self.assertEqual(self.client.next_allowed["timeline"], NOW + 600)
        self.assertIn("429", self.client.errors["timeline"])
        self.now += 599
        await self.client.fetch("timeline")
        self.assertEqual(session.get.call_count, 1)

    async def test_http_date_retry_after_and_timestamp_expiry(self):
        self.assertEqual(self.client._retry_after(formatdate(NOW + 600, usegmt=True), NOW), 600)
        self.assertEqual(self.client._retry_after("bad", NOW), 60)
        self.assertEqual(self.client._expiry(str(NOW * 1000), NOW), NOW)
        self.assertEqual(self.client._expiry(str(NOW), NOW), NOW)

    async def test_http_503_and_json_decode_error(self):
        response = Response(503)
        self.client._session = Mock(get=Mock(return_value=response), close=AsyncMock())
        await self.client.fetch("forecast")
        self.assertIn("503", self.client.errors["forecast"])
        self.now += 60
        response.status = 200
        response.json.side_effect = ValueError("invalid JSON body")
        await self.client.fetch("forecast")
        self.assertNotIn("forecast", self.client.snapshots)

    async def test_actual_request_sets_user_agent_proxy_and_timeout(self):
        response = Response(data=forecast())
        session = Mock(get=Mock(return_value=response), close=AsyncMock())
        self.client.proxy = "http://localhost:7890"
        with patch(
            "astrbot_plugin_codex_reset.client.aiohttp.ClientSession", return_value=session
        ) as factory:
            await self.client.fetch("forecast")
        self.assertEqual(factory.call_args.kwargs["headers"]["User-Agent"], USER_AGENT)
        self.assertFalse(factory.call_args.kwargs["trust_env"])
        self.assertEqual(factory.call_args.kwargs["timeout"].total, 20)
        self.assertEqual(session.get.call_args.kwargs["proxy"], self.client.proxy)

    async def test_proxy_credentials_are_not_echoed_in_errors(self):
        self.client._get = AsyncMock(
            side_effect=aiohttp.ClientConnectionError("http://user:secret@proxy")
        )
        await self.client.fetch("timeline")
        self.assertNotIn("secret", str(self.client.errors))
        with self.assertRaises(ValueError) as caught:
            ResetClient(proxy="http://user:secret@localhost:bad")
        self.assertNotIn("secret", str(caught.exception))

    async def test_cancelled_request_does_not_become_a_success(self):
        self.client._get = AsyncMock(side_effect=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await self.client.fetch("timeline")
        self.assertNotIn("timeline", self.client.snapshots)

    async def test_close_disables_future_requests(self):
        await self.client.close()
        self.client._get = AsyncMock()
        await self.client.fetch("timeline")
        self.client._get.assert_not_awaited()

    async def test_nextreset_throttled_across_reload_and_rejects_outdated_origin(self):
        self.client._get = AsyncMock(return_value=(next_data(), None))
        await self.client.fetch("nextreset")
        restored = ResetClient(now=lambda: self.now)
        self.addAsyncCleanup(restored.close)
        restored.restore(self.client.snapshots)
        restored._get = AsyncMock(return_value=(next_data(now=NOW - 86400), None))
        self.now += 299
        await restored.fetch("nextreset")
        restored._get.assert_not_awaited()
        self.now += 1
        await restored.fetch("nextreset")
        self.assertFalse(restored.fresh("nextreset"))
        self.assertIn("过期", restored.errors["nextreset"])

    async def test_invalid_gemini_response_does_not_disable_other_feeds(self):
        self.client._get = AsyncMock(
            side_effect=lambda name: (
                {
                    "timeline": timeline(reset_row()),
                    "forecast": forecast(),
                    "nextreset": {},
                    "geminireset": gem_data(),
                }[name],
                None,
            )
        )
        await self.client.refresh()
        self.assertEqual(set(self.client.errors), {"nextreset"})
        self.assertTrue(self.client.fresh("geminireset"))
        self.assertEqual([n.kind for n in self.client.notices()], ["reset"])

    async def test_scope_withdrawal_across_snapshots_restart_and_missing_evidence(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from common import gem_event, next_event

        from astrbot_plugin_codex_reset.storage import ResetStore

        client = self.client
        old = next_event()
        amended = next_event(
            "999", eventId=old["eventId"], revision=2, modelScope={"gemini": False}
        )
        client._get = AsyncMock(return_value=(next_data(old), None))
        await client.fetch("nextreset")
        with TemporaryDirectory() as root:
            store = ResetStore(Path(root))
            store.save_snapshot("nextreset", client.snapshots["nextreset"])
            second = ResetClient(now=lambda: self.now)
            self.addAsyncCleanup(second.close)
            second.restore(store.snapshots())
            self.now += 300
            second._get = AsyncMock(
                side_effect=[
                    (next_data(amended, now=self.now), None),
                    (gem_data(gem_event(), gem_event("999"), now=self.now), None),
                ]
            )
            await second.fetch("nextreset")
            await second.fetch("geminireset")
            self.assertFalse(second.notices())
            changes = second.notices(include_withdrawals=True)
            self.assertEqual(len(changes), 1)
            self.assertEqual(changes[0].kind, "withdrawal")
            self.assertIn("post:111", changes[0].aliases)
            self.assertIn("post:999", changes[0].aliases)
            store.save_snapshot("nextreset", second.snapshots["nextreset"])
            third = ResetClient(now=lambda: self.now)
            self.addAsyncCleanup(third.close)
            third.restore(store.snapshots())
            third._get = AsyncMock(return_value=(gem_data(gem_event(), now=self.now), None))
            await third.fetch("geminireset")
            self.assertFalse(third.notices(include_withdrawals=True))
            self.now += 300
            third._get = AsyncMock(
                side_effect=[
                    (next_data(old, now=self.now), None),
                    (gem_data(gem_event(), now=self.now), None),
                ]
            )
            await third.fetch("nextreset")
            await third.fetch("geminireset")
            self.assertFalse(third.notices())

    async def test_cancelled_event_cannot_reappear_after_disappearing_from_primary(self):
        from common import gem_event, next_event

        self.client._get = AsyncMock(return_value=(next_data(next_event(state="cancelled")), None))
        await self.client.fetch("nextreset")
        self.now += 300
        self.client._get = AsyncMock(
            side_effect=[
                (next_data(now=self.now), None),
                (gem_data(gem_event(), now=self.now), None),
            ]
        )
        await self.client.refresh(("nextreset", "geminireset"))
        self.assertFalse(self.client.notices(include_withdrawals=True))

    async def test_confirmed_timeline_beats_retracted_forecast(self):
        self.client._get = AsyncMock(
            side_effect=[(timeline(reset_row()), None), (forecast(state="withdrawn"), None)]
        )
        await self.client.refresh(("timeline", "forecast"))
        self.assertEqual([n.kind for n in self.client.notices(include_withdrawals=True)], ["reset"])

    async def test_explicit_timeline_retraction_blocks_an_active_forecast(self):
        self.client._get = AsyncMock(
            side_effect=[
                (timeline(reset_row(announcement_state="retracted")), None),
                (forecast(), None),
            ]
        )
        await self.client.refresh(("timeline", "forecast"))
        self.assertFalse(self.client.notices())
        self.assertEqual(
            [n.kind for n in self.client.notices(include_withdrawals=True)], ["withdrawal"]
        )

    async def test_older_next_snapshot_cannot_undo_a_retraction(self):
        from common import gem_event, next_event

        client = self.client
        client._get = AsyncMock(
            side_effect=[
                (next_data(next_event(state="retracted", revision=2)), None),
                (next_data(next_event(), now=NOW - 60), None),
                (gem_data(gem_event(), now=NOW + 300), None),
            ]
        )
        initial = await client.fetch("nextreset")
        self.now += 300
        await client.refresh(("nextreset", "geminireset"))
        self.assertIs(client.snapshots["nextreset"], initial)
        self.assertIn("更早", client.errors["nextreset"])
        self.assertFalse(client.notices(include_withdrawals=True))

    async def test_obsolete_forecast_cannot_retract_a_cached_confirmation(self):
        self.client._get = AsyncMock(
            side_effect=[
                (timeline(reset_row()), None),
                (forecast(), None),
                TimeoutError(),
                (forecast(state="withdrawn"), None),
            ]
        )
        await self.client.refresh(("timeline", "forecast"))
        self.assertEqual([n.kind for n in self.client.notices()], ["reset"])
        self.now += 60
        await self.client.refresh(("timeline", "forecast"))
        self.assertFalse(self.client.notices(include_withdrawals=True))

    async def test_only_retraction_from_its_own_feed_is_used(self):
        payload = dict(forecast(), events=[reset_row(state="retracted")])
        self.client._get = AsyncMock(return_value=(payload, None))
        await self.client.fetch("forecast")
        self.assertEqual([n.kind for n in self.client.notices(include_withdrawals=True)], ["watch"])
