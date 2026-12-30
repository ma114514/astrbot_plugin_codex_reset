import unittest

from common import NOW, gem_data, gem_event, iso, next_data, next_event

from astrbot_plugin_codex_reset.gemini import merge_records, parse_gemini, parse_next
from astrbot_plugin_codex_reset.models import format_notice


def combine(rows=(), other=()):
    return merge_records(parse_next(next_data(*rows), NOW) + parse_gemini(gem_data(*other), NOW))


class GeminiTests(unittest.TestCase):
    def test_only_nextreset_can_confirm_even_if_other_feed_labels_event_reset(self):
        secondary = combine(other=[gem_event()])[0]
        self.assertEqual(secondary.kind, "watch")
        self.assertIn("具体重置时间待定", format_notice(secondary))
        self.assertIn("https://geminireset.com/", format_notice(secondary))
        confirmed = combine(
            [next_event(state="confirmed", confirmed=NOW, revision=2)], [gem_event()]
        )
        self.assertEqual([n.kind for n in confirmed], ["reset"])
        message = format_notice(confirmed[0])
        self.assertIn("所有用户", message)
        self.assertIn("nextreset.org", message)
        self.assertIn("记录修订 2", message)

    def test_inactive_nextreset_blocks_secondary_even_when_revised(self):
        for state in ("expired_unconfirmed", "cancelled", "corrected"):
            with self.subTest(state=state):
                self.assertFalse(
                    combine([next_event(state=state, revision=2), next_event()], [gem_event()])
                )
        self.assertFalse(combine([next_event(verificationStatus="retracted")], [gem_event()]))
        self.assertFalse(combine([next_event(expiresAt=iso(NOW))], [gem_event()]))

    def test_scheduled_and_rolling_share_phase(self):
        for state in ("announced", "scheduled", "rolling_out"):
            with self.subTest(state=state):
                notices = combine(
                    [next_event(state=state, expectedAt=iso(NOW + 3600))], [gem_event()]
                )
                self.assertEqual([n.kind for n in notices], ["watch"])
                self.assertIn("post:111", notices[0].aliases)
        self.assertFalse(combine([next_event(state="scheduled", expectedAt=iso(NOW - 1))]))

    def test_model_filter_and_limit_exclusion(self):
        events = combine(
            [next_event(modelScope={"gemini": False}), next_event("999", eventType="limit")],
            [
                gem_event(kind="limit"),
                gem_event("678", models=["Claude"]),
                gem_event("789", models=["Not specified"]),
            ],
        )
        self.assertEqual(events, [])
        items = combine(
            [next_event(modelScope={"gemini": True, "kind": "all_models", "models": []})],
            [
                gem_event("444", models=["Gemini 4 Neon"]),
                gem_event("555", models=["All models (weekly quotas)"]),
            ],
        )
        self.assertEqual(len(items), 3)

    def test_original_announcement_and_schedule_are_separate_from_scope(self):
        row = next_event(state="scheduled", expectedAt=iso(NOW + 1800))
        row["evidence"][0]["text"] = "An extra reset for the outage."
        notice = combine([row])[0]
        self.assertEqual(notice.original, row["evidence"][0]["text"])
        self.assertIn("15:30（北京时间）", format_notice(notice))
        self.assertNotIn("17:00", format_notice(notice))
        secondary = gem_event()
        secondary["source"]["text"] = "Weekly quota reset"
        self.assertEqual(combine(other=[secondary])[0].original, "Weekly quota reset")

    def test_post_links_join_echo_and_fulfilled_promise_but_not_unrelated_announcements(self):
        items = combine(
            [next_event("111", state="confirmed", confirmed=NOW)],
            [
                gem_event("333", kind="promise", fulfilled_by="row-444"),
                gem_event("444", fulfills="row-333", related=[{"id": "222"}]),
                gem_event("555", kind="promise"),
            ],
        )
        self.assertEqual(len(items), 2)
        reset = next(n for n in items if n.kind == "reset")
        self.assertIn("post:333", reset.aliases)
        self.assertIn("post:444", reset.aliases)
        self.assertNotIn("post:555", reset.aliases)

    def test_completed_promise_and_old_secondary_never_become_pending_alerts(self):
        self.assertFalse(
            combine(
                other=[
                    gem_event(kind="promise", fulfilled_by="row-444"),
                    gem_event("333", at=NOW - 86401),
                ]
            )
        )

    def test_bad_source_fields_rejected(self):
        for row in (
            next_event(evidence=[]),
            next_event(revision=None),
            next_event(state="confirmed"),
            next_event(announcementAt="bad"),
        ):
            with self.subTest(row=row), self.assertRaises(ValueError):
                combine([row])
        for row in (gem_event(source={}), gem_event(related=[None]), gem_event(models=None)):
            with self.subTest(row=row), self.assertRaises(ValueError):
                combine(other=[row])

    def test_scope_removed_out_of_order_revisions_keep_old_posts(self):
        old = next_event("111")
        updated = next_event(
            "999", revision=2, eventId=old["eventId"], modelScope={"gemini": False}
        )
        for rows in ([old, updated], [updated, old]):
            secondary = [gem_event("111"), gem_event("999")]
            self.assertFalse(combine(rows, secondary))
            notices = merge_records(
                parse_next(next_data(*rows), NOW) + parse_gemini(gem_data(*secondary), NOW),
                include_withdrawals=True,
            )
            self.assertEqual([n.kind for n in notices], ["withdrawal"])
            self.assertIn("post:111", notices[0].aliases)
            self.assertIn("post:999", notices[0].aliases)
            self.assertIn("不再包括", format_notice(notices[0]))
            self.assertNotIn("预告", format_notice(notices[0]))

    def test_never_gemini_does_not_silence_other_product_on_same_post(self):
        other = next_event(modelScope={"gemini": False}, state="cancelled")
        self.assertEqual([n.kind for n in combine([other], [gem_event()])], ["watch"])

    def test_expiration_and_unverified_do_not_create_corrections(self):
        for event in (
            next_event(state="expired_unconfirmed"),
            next_event(verificationStatus="unverified"),
            next_event(expiresAt=iso(NOW)),
        ):
            self.assertFalse(
                merge_records(parse_next(next_data(event), NOW), include_withdrawals=True)
            )
