import unittest

from common import NOW, forecast, iso, reset_row, timeline

from astrbot_plugin_codex_reset.models import (
    SOURCE,
    format_notice,
    local_time,
    parse_forecast,
    parse_timeline,
    timestamp,
)


class ModelsTests(unittest.TestCase):
    def test_reset_requires_true_not_truthy_and_excludes_banked(self):
        rows = [
            reset_row(),
            reset_row("false", confirmed=False),
            reset_row("truthy", confirmed=1),
            reset_row("banked", group="credits"),
        ]
        self.assertEqual([n.id for n in parse_timeline(timeline(*rows))], ["one"])

    def test_preview_false_is_not_confirmation(self):
        self.assertEqual(parse_timeline(timeline(reset_row(confirmed=False, preview=False))), [])

    def test_events_sorted_and_original_used_instead_of_machine_translation(self):
        notices = parse_timeline(
            timeline(reset_row("new"), reset_row("old", NOW - 60, localized_summary="额度已重置"))
        )
        self.assertEqual([n.id for n in notices], ["old", "new"])
        self.assertEqual(notices[0].original, "Reset & enjoy")

    def test_watch_and_confirmation_have_distinct_keys(self):
        watch = parse_forecast(forecast(), NOW)[0]
        reset = parse_timeline(timeline(reset_row()))[0]
        self.assertNotEqual(watch.key, reset.key)

    def test_confirmation_never_repeats_joke_or_previous_deadline(self):
        row = reset_row(
            "2137685978311720999",
            timestamp("2026-12-28T23:32:02Z"),
            observed_at="2026-12-28T23:32:02Z",
            summary="We thought about shipping some spyware, but instead we're going to stick to the script and ship a reset by 4pm PST. Enjoy.",
            localized_summary="我们曾考虑过发送一些间谍软件。请享用。",
        )
        notice = parse_timeline(timeline(row))[0]
        self.assertEqual(
            format_notice(notice).splitlines(),
            [
                "✅ Codex 额度已重置",
                "确认时间：2026-12-29 07:32（北京时间）",
                "原文：" + row["url"],
                "数据来源：" + SOURCE,
            ],
        )

    def test_announced_and_confirmed_times_are_not_interchangeable(self):
        early = reset_row("early", NOW - 600, observed_at=iso(NOW))
        fallback = reset_row("fallback", NOW - 300)
        first, last = parse_timeline(timeline(early, fallback))
        self.assertIn("公告时间：2026-10-23 14:55", format_notice(first))
        self.assertIn("确认时间：2026-10-23 15:00", format_notice(last))

    def test_deadline_and_exact_target_are_distinct_from_expiry(self):
        window = {
            "target_kind": "deadline",
            "target_at": "2026-12-30T07:59:59.999Z",
            "end_at": "2026-12-30T10:00:00Z",
        }
        notice = parse_forecast(forecast(window=window), NOW)[0]
        text = format_notice(notice, subscribed=True, now=NOW)
        self.assertIn("预计在北京时间 2026-12-30 16:00 前重置。", text)
        self.assertIn("确认重置后会再通知", text)
        self.assertNotIn("18:00", text)
        self.assertIn("预计时间已过", format_notice(notice, now=notice.expected_at + 1))
        window.update(target_kind="exact", target_at="2026-12-30T00:00:00Z")
        notice = parse_forecast(forecast(window=window), NOW)[0]
        self.assertIn("预计重置时间：2026-12-30 08:00（北京时间）", format_notice(notice))
        done = parse_forecast(forecast(window=window, pending="done"), NOW)[0]
        self.assertNotIn("预计", format_notice(done))

    def test_only_active_watch_with_future_window_is_emitted(self):
        for changes in (
            {"state": "expired"},
            {"kind": "reset", "state": "confirmed"},
            {"kind": "banked"},
            {"window": {"end_at": iso(NOW)}},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(parse_forecast(forecast(**changes), NOW), [])
        self.assertEqual(parse_forecast({"updated_at": iso(), "latest_alert": None}, NOW), [])

    def test_pending_done_stays_watch_and_is_labelled(self):
        notice = parse_forecast(forecast(window=None, pending="done"), NOW)[0]
        text = format_notice(notice)
        self.assertEqual(notice.kind, "watch")
        self.assertIn("官方表示已完成，追踪站尚未确认", text)
        self.assertNotIn("✅", text)

    def test_pending_on_its_way_and_plain_watch(self):
        for pending, text in [("on_its_way", "官方已开始重置"), (None, "具体重置时间待定")]:
            notice = parse_forecast(forecast(pending=pending), NOW)[0]
            self.assertIn(text, format_notice(notice))
            self.assertNotIn("17:00", format_notice(notice))

    def test_beijing_source_original_and_html_entities(self):
        notice = parse_timeline(timeline(reset_row()))[0]
        text = format_notice(notice)
        self.assertIn("2026-10-23 15:00（北京时间）", text)
        self.assertNotIn("Reset & enjoy", text)
        self.assertIn(SOURCE, text)
        self.assertIn("https://x.com/", text)
        self.assertEqual(local_time(NOW - 7 * 3600), "2026-10-23 08:00:00 北京时间")

    def test_invalid_payloads_fail_closed(self):
        for data in (
            {},
            {"events": {}},
            timeline(None),
            timeline(reset_row(id="")),
            timeline(reset_row(announced_at="yesterday")),
            timeline(reset_row(url="javascript:bad")),
        ):
            with self.subTest(data=data), self.assertRaises((ValueError, TypeError)):
                parse_timeline(data)
        for data in (
            {},
            forecast(window={}),
            forecast(window="bad"),
            forecast(pending=[]),
            {"updated_at": iso(), "latest_alert": []},
        ):
            with self.subTest(data=data), self.assertRaises((ValueError, TypeError)):
                parse_forecast(data, NOW)

    def test_timestamps_require_timezone(self):
        for value in (None, 123, "2026-10-23T12:00:00"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                timestamp(value)
