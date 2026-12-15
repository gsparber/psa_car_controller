"""Building blocks of the redesign in ui.py: grouped list rows, the count badge, the battery bar and the time row."""
import re
import unittest
from pathlib import Path

from dash import dcc, html

from psa_car_controller.web.view import ui

CSS = (Path(__file__).parent.parent / "psa_car_controller" / "web" / "assets" / "10_mobile.css").read_text()


def walk(component):
    """The component and everything inside it."""
    yield component
    children = getattr(component, "children", None)
    if children is None or isinstance(children, (str, int, float)):
        return
    for child in children if isinstance(children, (list, tuple)) else [children]:
        if child is not None and not isinstance(child, (str, int, float)):
            yield from walk(child)


def classes(component):
    return [c for node in walk(component) for c in (getattr(node, "className", "") or "").split()]


def text(component):
    parts = []
    for node in walk(component):
        children = getattr(node, "children", None)
        for child in children if isinstance(children, (list, tuple)) else [children]:
            if isinstance(child, (str, int, float)):
                parts.append(str(child))
    return "".join(parts)


def contrast(foreground, background):
    def luminance(color):
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        channels = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    lighter, darker = sorted([luminance(foreground), luminance(background)], reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


class TestListRow(unittest.TestCase):
    def test_plain_row(self):
        row = ui.list_row("Distance", "km")
        self.assertIsInstance(row, html.Div)
        self.assertIn("list-row", row.className)
        self.assertNotIn("list-row-chevron", classes(row))
        self.assertEqual("Distancekm", text(row))

    def test_link_row_has_a_chevron(self):
        row = ui.list_row("Activity", icon="bi-clock-history", color="indigo", href="/activity")
        self.assertIsInstance(row, dcc.Link)
        self.assertIn("list-row-chevron", classes(row))
        self.assertIn("tile-indigo", classes(row))

    def test_external_link_opens_a_new_tab(self):
        row = ui.list_row("Version", "4.0.3", href="https://example.com", external=True)
        self.assertIsInstance(row, html.A)
        self.assertEqual("_blank", row.target)
        self.assertEqual("noopener", row.rel)

    def test_second_line(self):
        row = ui.list_row("MyOpel · DE", sub="Connected")
        self.assertIn("list-row-sub", classes(row))

    def test_unknown_colour_is_grey(self):
        self.assertIn("tile-gray", ui.icon_tile("bi-x", "purple").className)

    def test_icon_tile_is_decoration(self):
        self.assertEqual("true", ui.icon_tile("bi-x").to_plotly_json()["props"]["aria-hidden"])

    def test_group_drops_missing_rows(self):
        group = ui.list_group([ui.list_row("a"), None, ui.list_row("b")])
        self.assertEqual(2, len(group.children))
        self.assertIn("list-grouped", group.className)


class TestBadgeCount(unittest.TestCase):
    def test_nothing_for_zero(self):
        self.assertIsNone(ui.badge_count(0, "0 problems"))
        self.assertIsNone(ui.badge_count(None, "problems"))

    def test_count_and_label(self):
        badge = ui.badge_count(2, "2 problems")
        self.assertEqual("2", badge.children)
        self.assertEqual("2 problems", badge.to_plotly_json()["props"]["aria-label"])

    def test_many(self):
        self.assertEqual("99+", ui.badge_count(150, "150 problems").children)

    def test_black_on_yellow(self):
        block = CSS[CSS.index(".badge-count {"):]
        block = block[:block.index("}")]
        self.assertIn("color: #000", block)
        self.assertIn("background: #ffc107", block)
        self.assertGreater(contrast("#000000", "#ffc107"), 4.5)


class TestBatteryBar(unittest.TestCase):
    def test_level_without_limit(self):
        bar = ui.battery_bar(72)
        props = bar.to_plotly_json()["props"]
        self.assertEqual("72%", props["style"]["--level"])
        self.assertEqual("Battery 72 percent", props["aria-label"])
        self.assertNotIn("battery-bar-mark", classes(bar))
        self.assertNotIn("battery-bar-label", classes(bar))

    def test_limit_has_its_words(self):
        bar = ui.battery_bar(72, 80, charging=True)
        props = bar.to_plotly_json()["props"]
        self.assertEqual("80%", props["style"]["--limit"])
        self.assertIn("battery-bar-mark", classes(bar))
        self.assertIn("battery-bar-target", classes(bar))
        self.assertIn("Limit", text(bar))
        self.assertIn("charging to the 80 percent limit", props["aria-label"])

    def test_no_target_when_not_charging_or_above(self):
        self.assertNotIn("battery-bar-target", classes(ui.battery_bar(72, 80)))
        self.assertNotIn("battery-bar-target", classes(ui.battery_bar(85, 80, charging=True)))

    def test_limit_100_is_no_limit(self):
        self.assertNotIn("battery-bar-mark", classes(ui.battery_bar(50, 100)))

    def test_unknown_level(self):
        bar = ui.battery_bar(None, 80)
        self.assertTrue(bar.to_plotly_json()["props"]["aria-label"].startswith("Battery level unknown"))

    def test_out_of_range_level_is_clamped(self):
        self.assertEqual("100%", ui.battery_bar(104).to_plotly_json()["props"]["style"]["--level"])


class TestTimeRow(unittest.TestCase):
    def test_missing_parts_are_left_out(self):
        row = ui.time_row([("bi-play-circle", "From 35 % at 22:10"), ("bi-stop-circle", None), None])
        self.assertEqual(1, len(row.children))

    def test_nothing_left(self):
        self.assertIsNone(ui.time_row([("bi-flag", None)]))


class TestTileColours(unittest.TestCase):
    def test_white_symbols_keep_3_to_1(self):
        for color in ui.TILE_COLORS:
            match = re.search(r"\.tile-" + color + r" \{ background: (#[0-9a-f]{6}); \}", CSS)
            self.assertIsNotNone(match, color)
            self.assertGreaterEqual(contrast("#ffffff", match.group(1)), 3, color)


class TestTouchTargets(unittest.TestCase):
    def test_segments_are_44_px(self):
        self.assertRegex(CSS, r"\.segment \{\s+display: flex;\s+align-items: center;\s+justify-content: center;\s+"
                              r"min-height: 2\.75rem;")


if __name__ == "__main__":
    unittest.main()
