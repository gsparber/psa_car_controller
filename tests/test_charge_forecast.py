"""The estimate of the charge going on: when the limit is reached, for the home page."""
import unittest
from unittest.mock import MagicMock, patch

from psa_car_controller.psa.constants import STOPPED
from psa_car_controller.psacc.application.charge_control import ChargeControl
from psa_car_controller.psacc.repository.db import Database
from tests.test_auto_stop import VIN, e208_charge_of_10_nov, get_status
from tests.utils import get_web_view

car_access = get_web_view("car_access")


def charge_control(threshold=80):
    psacc = MagicMock()
    psacc.refresh_delay = 120
    # noinspection PyTypeChecker
    cc = ChargeControl(psacc, VIN, threshold, None, True)
    cc._speed_factor, cc._speed_factor_source = 0.91, "learned"
    return cc


class TestForecast(unittest.TestCase):

    def test_when_the_limit_is_reached(self):
        # 78 % first reported 2 minutes ago, 42 km/h with 204 km: 0.268 * 0.91 = 0.244 % per minute
        cc = charge_control()
        cc._record_level(get_status(78, minutes_old=2).get_energy("Electric"))
        status = get_status(78, minutes_old=1, rate=42, autonomy=204)
        forecast = cc.forecast(status)
        speed = 42 * 78 / 204 / 60 * 0.91
        self.assertAlmostEqual(speed, forecast["speed"])
        self.assertEqual((78, 80), (forecast["level"], forecast["limit"]))
        self.assertEqual(cc._level_points[-1][0], forecast["since"])
        self.assertAlmostEqual(2 / speed, (forecast["at"] - forecast["since"]).total_seconds() / 60, places=3)

    def test_with_the_estimate_off_too(self):
        cc = charge_control()
        cc.set_estimate(False)
        self.assertIsNotNone(cc.forecast(get_status(70, rate=42, autonomy=180)))

    def test_none_without_a_limit_a_charge_or_a_speed(self):
        self.assertIsNone(charge_control(100).forecast(get_status(70, rate=42, autonomy=180)))
        self.assertIsNone(charge_control().forecast(get_status(70, status=STOPPED, rate=42, autonomy=180)))
        self.assertIsNone(charge_control().forecast(get_status(70, remaining_time=None)))

    def test_learns_once_if_it_didnt(self):
        cc = charge_control()
        cc._speed_factor_source = "not learned yet"
        with patch.object(Database, "get_last_battery_curves", return_value=[e208_charge_of_10_nov()]) as curves:
            cc.forecast(get_status(70, rate=42, autonomy=180))
            cc.forecast(get_status(70, rate=42, autonomy=180))
        self.assertEqual(1, curves.call_count)
        self.assertAlmostEqual(0.91, cc._speed_factor, places=2)


class TestForecastOf(unittest.TestCase):

    def psacc(self, chc):
        psacc = MagicMock()
        psacc.chc.get.return_value = chc
        psacc.myp.vehicles_list.get_car_by_vin.return_value = MagicMock(status=get_status(70, rate=42, autonomy=180))
        return patch.object(car_access, "app", return_value=psacc)

    def test_estimate_of_the_charge_control(self):
        with self.psacc(charge_control()):
            self.assertEqual(80, car_access.forecast_of(VIN)["limit"])

    def test_none_without_charge_control(self):
        with self.psacc(None):
            self.assertIsNone(car_access.forecast_of(VIN))

    def test_a_failing_estimate_is_none(self):
        chc = MagicMock()
        chc.forecast.side_effect = TypeError
        with self.psacc(chc):
            self.assertIsNone(car_access.forecast_of(VIN))
