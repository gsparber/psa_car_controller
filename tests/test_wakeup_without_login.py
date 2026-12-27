"""While PSA refuses the login, a charge doesn't fill the activity with a failed wake-up every refresh.

Before, charge control asked for a wake-up at each refresh of a charge (every 2 minutes): each one tried to refresh
the remote token, failed, and added the error "Wake-up: not sent, the remote token can't be refreshed".
"""
import logging
import unittest
from unittest.mock import MagicMock, patch

from psa_car_controller.common import events
from psa_car_controller.psa import RemoteClient as remote_client_module
from psa_car_controller.psa.RemoteClient import RemoteClient, WakeupRateLimiter
from tests.test_auto_stop import AutoStopTestCase
from tests.test_refresh_remote_token import get_remote_client

VIN = "VR3UHZKXZLT123456"


def wake_ups():
    return [event for event in events.EVENTS.entries([events.COMMAND]) if "Wake-up" in event.message]


class TestWakeupWithoutLogin(unittest.TestCase):

    def setUp(self):
        events.EVENTS.clear()
        self.addCleanup(events.EVENTS.clear)
        self.limiter = WakeupRateLimiter()
        patcher = patch.object(remote_client_module, "wakeup_limiter", self.limiter)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.rc = get_remote_client()
        self.rc.publish = MagicMock(return_value=True)
        self.rc.mqtt_request = MagicMock(return_value="request")

    def test_not_tried_and_counted_on_one_row(self):
        self.rc.manager.needs_login = True
        for _ in range(5):
            self.assertFalse(self.rc.wakeup(VIN))
        self.rc.publish.assert_not_called()
        self.rc.manager.refresh_token_now.assert_not_called()
        rows = wake_ups()
        self.assertEqual(1, len(rows))
        self.assertEqual(5, rows[0].count)
        self.assertEqual("WARNING", rows[0].level)
        self.assertIn("no valid login", rows[0].message)
        self.assertNotIn(VIN, rows[0].message)

    def test_unsent_wakeups_take_none_of_the_budget(self):
        self.rc.manager.needs_login = True
        with patch.object(self.limiter, "acquire") as acquire:
            self.rc.wakeup(VIN)
        acquire.assert_not_called()

    def test_resumes_as_soon_as_the_login_works(self):
        self.rc.manager.needs_login = True
        self.assertFalse(self.rc.wakeup(VIN))
        self.rc.manager.needs_login = False
        self.assertTrue(self.rc.wakeup(VIN))
        self.rc.publish.assert_called_once_with("request")

    def test_a_failing_remote_token_is_counted_too(self):
        # PSA down without a refused login: tried, as it may work again any time, but one row
        rc = get_remote_client()
        rc.mqtt_request = MagicMock(side_effect=lambda vin, *_: remote_client_module.MQTTRequest(
            "/VehCharge/state", vin, {"action": "state"}, "AP-customer"))
        with patch.object(rc, "_refresh_remote_token", return_value=False):
            for _ in range(3):
                self.assertFalse(rc.wakeup(VIN))
        rows = wake_ups()
        self.assertEqual(1, len(rows))
        self.assertEqual(3, rows[0].count)
        self.assertEqual("ERROR", rows[0].level)


class TestAutoStopWithoutLogin(AutoStopTestCase):

    def setUp(self):
        super().setUp()
        self.addCleanup(events.EVENTS.clear)
        self.remote.manager.needs_login = True
        self.remote.login_missing.side_effect = lambda: RemoteClient.login_missing(self.remote)
        self.remote.wakeup.side_effect = lambda vin: RemoteClient.wakeup(self.remote, vin)

    def warnings(self):
        return [event for event in events.EVENTS.entries([events.CHARGE_CONTROL]) if "can't work" in event.message]

    def test_said_once_and_no_wakeup_sent(self):
        cc = self.charge_control()
        for _ in range(4):
            # the car sent its level long ago: a wake-up is due at every refresh
            self.report(cc, 40, minutes_old=120)
        warnings = self.warnings()
        self.assertEqual(1, len(warnings))
        self.assertEqual("WARNING", warnings[0].level)
        self.assertIn("no valid login", warnings[0].message)
        self.remote.publish.assert_not_called()
        rows = wake_ups()
        self.assertEqual(1, len(rows))
        self.assertEqual(4, rows[0].count)

    def test_said_again_after_the_login_worked_in_between(self):
        cc = self.charge_control()
        self.report(cc, 40, minutes_old=120)
        self.remote.manager.needs_login = False
        self.report(cc, 41)
        self.assertEqual(1, len(self.warnings()))
        self.remote.manager.needs_login = True
        self.report(cc, 42, minutes_old=120)
        self.assertEqual(2, len(self.warnings()))

    def test_nothing_said_with_a_working_login(self):
        self.remote.manager.needs_login = False
        self.report(self.charge_control(), 40)
        self.assertEqual([], self.warnings())

    def test_not_said_without_anything_to_stop(self):
        cc = self.charge_control(threshold=100)
        with self.assertNoLogs("psa_car_controller.psacc.application.charge_control", logging.WARNING):
            self.report(cc, 40)
        self.assertEqual([], self.warnings())


if __name__ == '__main__':
    unittest.main()
