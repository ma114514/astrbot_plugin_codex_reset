import tempfile
import unittest
from pathlib import Path

from common import NOW, forecast, reset_row, timeline

from astrbot_plugin_codex_reset.client import Snapshot
from astrbot_plugin_codex_reset.models import parse_forecast, parse_timeline
from astrbot_plugin_codex_reset.storage import ResetStore
from astrbot_plugin_codex_reset.subscriptions import PRODUCTS, Subscription, subscribe_to


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.store = ResetStore(self.directory)
        self.rules = subscribe_to({}, PRODUCTS, "", NOW)
        self.reset = parse_timeline(timeline(reset_row()))[0]
        self.watch = parse_forecast(forecast(), NOW)[0]

    def test_first_subscription_baseline_and_duplicate_subscription(self):
        self.store.save_subscriptions("group", self.rules, [self.watch, self.watch])
        self.assertTrue(self.store.seen("group", self.watch))
        self.assertFalse(self.store.seen("group", self.reset))
        duplicate = subscribe_to(self.store.subscriptions()["group"], PRODUCTS, "", NOW + 60)
        self.store.save_subscriptions("group", duplicate, [])
        self.assertEqual(
            self.store.subscriptions()["group"], {p: Subscription(NOW, NOW) for p in PRODUCTS}
        )
        self.assertFalse(self.store.seen("group", self.reset))

    def test_per_target_receipts_survive_restart(self):
        self.store.save_subscriptions("a", self.rules, [])
        self.store.save_subscriptions("b", self.rules, [])
        self.store.mark_sent("a", self.reset)
        restored = ResetStore(self.directory)
        self.assertTrue(restored.seen("a", self.reset))
        self.assertFalse(restored.seen("b", self.reset))

    def test_unsubscribe_removes_receipts_and_resubscribe_gets_clean_baseline(self):
        self.store.save_subscriptions("group", self.rules, [self.reset])
        self.store.save_subscriptions("group", {}, [])
        self.assertFalse(self.store.seen("group", self.reset))
        self.store.save_subscriptions("group", subscribe_to({}, PRODUCTS, "", NOW + 60), [])
        self.assertFalse(self.store.seen("group", self.reset))

    def test_restored_snapshot_is_query_only_until_refetched(self):
        self.store.save_snapshot("timeline", Snapshot(timeline(), NOW, NOW + 180, True))
        snapshot = ResetStore(self.directory).snapshots()["timeline"]
        self.assertFalse(snapshot.verified)
        self.assertEqual(snapshot.fetched_at, NOW)
