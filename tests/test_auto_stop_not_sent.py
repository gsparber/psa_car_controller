"""A stop the remote client couldn't publish (charge_now / change_charge_hour returned False) is reported as not
sent, not as sent and waited for."""
from datetime import timedelta
from unittest.mock import patch

from psa_car_controller.common import events
from psa_car_controller.psa.constants import STOPPED
from psa_car_controller.psacc.application import charge_control as charge_control_module
from psa_car_controller.psacc.application.charge_control import ChargeControl, CONFIRMED, NOT_SENT, RETRYING
from tests.test_auto_stop import VIN, AutoStopTestCase, get_status
from tests.test_remote_command_ui import text
from tests.utils import get_web_view


class TestStopNotSent(AutoStopTestCase):

    def setUp(self):
        super().setUp()
        # what publish() returned for each charge_now, in order; True once the list is empty
        self.published = []
        self.remote.charge_now.side_effect = self.charge_now_result

    def charge_now_result(self, vin, now):
        self.charge_now(vin, now)
        return self.published.pop(0) if self.published else True

    def error_events(self):
        return [event.message for event in events.EVENTS.entries([events.CHARGE_CONTROL]) if event.level == "ERROR"]

    def test_not_sent_is_not_waited_for(self):
        self.published = [False]
        cc = self.charge_control()
        with self.assertLogs("psa_car_controller.psacc.application.charge_control", "ERROR"):
            self.report(cc, 81)
        state = cc.get_state()
        self.assertEqual(NOT_SENT, state["phase"])
        self.assertIn("couldn't be sent", state["message"])
        self.assertEqual(1, cc.retry_count)
        # no check of the car for a stop that never left
        self.psacc.get_vehicle_info.assert_not_called()
        self.assertEqual(1, len(self.error_events()))

    def test_sent_again_at_the_next_refresh(self):
        self.published = [False]
        cc = self.charge_control()
        with self.assertLogs("psa_car_controller.psacc.application.charge_control", "ERROR"):
            self.report(cc, 81)
        self.after_stop = get_status(82, status=STOPPED)
        self.report(cc, 82)
        self.assertEqual(2, self.remote.charge_now.call_count)
        self.assertEqual(CONFIRMED, cc.get_state()["phase"])

    def test_late_retries_count_the_stops_not_sent(self):
        self.published = [False] * 10
        cc = self.charge_control()
        with self.assertLogs("psa_car_controller.psacc.application.charge_control", "ERROR"):
            for level in range(81, 90):
                self.report(cc, level)
                cc._last_stop_at -= timedelta(minutes=ChargeControl.LATE_RETRY_INTERVAL)
        self.assertEqual(ChargeControl.MAX_STOP_ATTEMPTS, self.remote.charge_now.call_count)
        self.assertEqual(charge_control_module.GAVE_UP, cc.get_state()["phase"])

    def test_retry_not_sent(self):
        # the first stop leaves, the car keeps charging, the second one can't be sent
        self.published = [True, False]
        cc = self.charge_control()
        with self.assertLogs("psa_car_controller.psacc.application.charge_control", "ERROR"):
            self.report(cc, 81)
        self.assertEqual(2, self.remote.charge_now.call_count)
        self.assertEqual(NOT_SENT, cc.get_state()["phase"])
        self.assertNotEqual(RETRYING, cc.get_state()["phase"])

    def test_sent_stop_unchanged(self):
        cc = self.charge_control()
        self.after_stop = get_status(81, status=STOPPED)
        self.report(cc, 81)
        self.assertEqual(CONFIRMED, cc.get_state()["phase"])
        self.assertEqual([], self.error_events())

    def test_charge_hour_not_postponed_is_an_error(self):
        self.remote.change_charge_hour.return_value = False
        cc = self.charge_control()
        with patch.object(ChargeControl, "_ChargeControl__is_approaching_scheduled_time", return_value=True), \
                self.assertLogs("psa_car_controller.psacc.application.charge_control", "ERROR") as logs:
            self.report(cc, 81, status=STOPPED)
        self.remote.change_charge_hour.assert_called_once()
        self.assertIn("charge hour", logs.output[0])
        self.assertIn("couldn't be postponed", self.error_events()[0])

    def test_charge_hour_postponed_no_error(self):
        self.remote.change_charge_hour.return_value = True
        cc = self.charge_control()
        with patch.object(ChargeControl, "_ChargeControl__is_approaching_scheduled_time", return_value=True):
            self.report(cc, 81, status=STOPPED)
        self.remote.change_charge_hour.assert_called_once()
        self.assertEqual([], self.error_events())


class TestNotSentOnThePages(AutoStopTestCase):

    def test_shown_as_not_sent(self):
        car_access = get_web_view("car_access")
        cc = self.charge_control()
        cc.retry_count = 1
        cc._set_state(NOT_SENT, "limit", "The stop couldn't be sent")
        state = cc.get_state()
        with patch.object(car_access, "app") as app:
            app.return_value.chc.get.return_value = cc
            state = car_access.auto_stop_state(VIN)
        self.assertEqual("Stop not sent, tried again", car_access.auto_stop_short(state))
        self.assertFalse(car_access.auto_stop_busy(state))
        self.assertIn("couldn't be sent", text(car_access.auto_stop_line(state)))
