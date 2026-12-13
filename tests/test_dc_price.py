import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from psa_car_controller.psacc.model.charge import Charge
from psa_car_controller.psacc.repository.config_repository import ElectricityPriceConfig

START = datetime(2026, 11, 10, 8, tzinfo=timezone.utc)
STOP = datetime(2026, 11, 10, 10, tzinfo=timezone.utc)


class TestPriceByChargingMode(unittest.TestCase):
    def setUp(self):
        self.config = ElectricityPriceConfig(day_price=0.3, night_price=0.2, dc_charge_price=0.5)

    def price(self, mode):
        charge = Charge(START, STOP, "VIN", 20, 80, kw=30, charging_mode=mode)
        with patch.object(ElectricityPriceConfig, "_get_dc_charge_price", return_value="dc"), \
                patch.object(ElectricityPriceConfig, "_get_ac_charge_price", return_value="ac"):
            return self.config.get_price(charge, [])

    def test_ac_charge_gets_the_ac_price(self):
        self.assertEqual("ac", self.price("slow"))

    def test_unknown_mode_gets_the_ac_price(self):
        self.assertEqual("ac", self.price(None))

    def test_dc_charge_gets_the_dc_price(self):
        self.assertEqual("dc", self.price("fast"))


if __name__ == '__main__':
    unittest.main()
