"""The cable next to the range: nothing while unplugged, the usual case; a badge for the other states."""
import unittest
from unittest.mock import patch

from psa_car_controller.web import units
from tests.test_remote_command_ui import text
from tests.test_status_age import get_car
from tests.utils import get_web_view


def find_class(component, name):
    if name in (getattr(component, "className", "") or "").split():
        return component
    children = getattr(component, "children", None)
    for child in children if isinstance(children, (list, tuple)) else [children]:
        if child is not None and not isinstance(child, str):
            found = find_class(child, name)
            if found is not None:
                return found
    return None


class TestCableBadge(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.home = get_web_view("home")
        cls.ui = get_web_view("ui")

    def line(self, state):
        car = get_car()
        with patch.object(self.home, "is_charging", return_value=False), \
                patch.object(self.home.status_text, "charging_text", return_value=state):
            return self.home._charging_line(car, car.status.get_energy("Electric"))

    def test_unplugged_shows_nothing(self):
        self.assertEqual((None, None), self.line("Unplugged"))

    def test_plugged_in_is_a_badge(self):
        left, right = self.line("Plugged in, not charging")
        self.assertIn("charge-badge", left.className)
        self.assertEqual("Plugged in", text(left).strip())
        self.assertIsNone(right)

    def test_the_badge_sits_next_to_the_range(self):
        badge = self.ui.charge_badge("Charged")
        block = self.ui.level_block(80, 300, units.KM, badge=badge)
        side = find_class(block, "level-side")
        self.assertIs(badge, side.children[0])
        self.assertIsNotNone(find_class(side, "level-range"))

    def test_the_label_says_the_cable(self):
        block = self.ui.level_block(80, 300, units.KM, badge=self.ui.charge_badge("Charged"))
        row = find_class(block, "level-row")
        props = row.to_plotly_json()["props"]
        self.assertEqual("img", props["role"])
        self.assertTrue(props["aria-label"].endswith(", Charged"))
        self.assertTrue(props["data-label"].endswith(", Charged"))


class TestOutsideTile(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.home = get_web_view("home")

    def test_the_air_outside(self):
        self.assertEqual("4 °C", " ".join(text(self.home._outside_temp(4.3)).split()))

    def test_without_a_temperature_a_dash(self):
        self.assertEqual("–", self.home._outside_temp(None))


if __name__ == "__main__":
    unittest.main()
