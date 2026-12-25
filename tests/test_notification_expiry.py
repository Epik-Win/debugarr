import datetime
import unittest

from debugarr.store import notification_reminder_ttl
from debugarr.util import split_message


class NotificationExpiryTests(unittest.TestCase):
    def test_persistent_notifications_have_no_reminder_expiry(self):
        self.assertIsNone(notification_reminder_ttl({"message": "needs attention"}))

    def test_transient_notifications_keep_the_one_day_default(self):
        self.assertEqual(
            notification_reminder_ttl({"transient": True}),
            datetime.timedelta(days=1),
        )

    def test_transient_notifications_accept_a_custom_duration(self):
        self.assertEqual(
            notification_reminder_ttl({"transient": True, "expires_in_hours": 48}),
            datetime.timedelta(hours=48),
        )

    def test_custom_duration_requires_transient_notification(self):
        with self.assertRaisesRegex(ValueError, "requires transient=true"):
            notification_reminder_ttl({"expires_in_hours": 48})

    def test_custom_duration_must_be_an_integer_between_one_and_720(self):
        for value in (0, 721, 48.0, True, "48"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "integer from 1 to 720"):
                notification_reminder_ttl({"transient": True, "expires_in_hours": value})


class SplitMessageTests(unittest.TestCase):
    def test_long_messages_split_at_line_ends(self):
        text = "\n".join(["a" * 900, "b" * 900, "c" * 900])
        self.assertEqual(split_message(text), ["a" * 900 + "\n" + "b" * 900, "c" * 900])

    def test_a_line_longer_than_the_limit_is_cut(self):
        self.assertEqual(split_message("x" * 4500), ["x" * 2000, "x" * 2000, "x" * 500])
        self.assertEqual(split_message("short"), ["short"])


if __name__ == "__main__":
    unittest.main()
