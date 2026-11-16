import datetime
import unittest

from debuggarr import notification_reminder_ttl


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


if __name__ == "__main__":
    unittest.main()
