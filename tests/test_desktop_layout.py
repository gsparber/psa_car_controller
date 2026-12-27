"""From 992 px the mobile pages use the width of the screen. The browser decides how that looks, so this only checks what
keeps phones as they were and the order of the pages: the wide rules stay behind their media query, and the wrappers
for the columns don't move anything in the page."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from psa_car_controller.web.view import ui

WEB = Path(__file__).parent.parent / "psa_car_controller" / "web"
CSS = (WEB / "assets" / "10_mobile.css").read_text()
BIG_SCREEN = "@media (min-width: 992px) {"
# Used only by the wide layout: outside of the media query they would change the phone layout
WIDE_ONLY = (".page-columns", ".page-col", ".home-status", ".program-grid", ".insights-content", ".recent-trips",
             ".side-nav", ".side-car", ".side-links", ".side-version", ".settings-layout",
             ".settings-activity", ".settings-pair", "#page-content")


def split_big_screen_block(css):
    """(the block of BIG_SCREEN, the rest of the file)"""
    start = css.index(BIG_SCREEN)
    depth = 0
    for position in range(start, len(css)):
        if css[position] == "{":
            depth += 1
        elif css[position] == "}":
            depth -= 1
            if depth == 0:
                return css[start:position + 1], css[:start] + css[position + 1:]
    raise AssertionError("unbalanced block")


class TestWideRulesStayWide(unittest.TestCase):

    def test_page_is_phone_wide_outside_of_the_block(self):
        block, rest = split_big_screen_block(CSS)
        self.assertIn("max-width: 34rem", re.search(r"\.page \{[^}]*\}", rest).group())
        self.assertIn("max-width: 90rem", re.search(r"\.page \{[^}]*\}", block).group())

    def test_layout_classes_have_no_rules_below_992_px(self):
        _, rest = split_big_screen_block(CSS)
        rest = re.sub(r"/\*.*?\*/", "", rest, flags=re.S)
        rest = re.sub(r"@media \(min-width: 1200px\) \{.*?\}\s*\}", "", rest, flags=re.S)
        for name in WIDE_ONLY:
            with self.subTest(name=name):
                self.assertNotIn(name, rest)


class TestColumns(unittest.TestCase):

    def test_left_comes_first(self):
        """The order on a phone and for the tab key."""
        columns = ui.columns(["a", "b"], ["c"])
        self.assertEqual("page-columns", columns.className)
        self.assertEqual([["a", "b"], ["c"]], [column.children for column in columns.children])
        self.assertEqual({"page-col"}, {column.className for column in columns.children})

    def test_extra_class(self):
        self.assertEqual("page-columns wide", ui.columns([], [], class_name="wide").className)

    def test_section_class(self):
        self.assertEqual("page-section", ui.section("Title", []).className)
        self.assertEqual("page-section recent", ui.section("Title", [], class_name="recent").className)


@unittest.skipUnless(shutil.which("node"), "needs node")
class TestCurrentTab(unittest.TestCase):

    def test_only_the_active_tab_is_marked(self):
        script = """
            const vm = require('vm'), fs = require('fs');
            globalThis.window = {console};
            vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
            const link = active => ({
                attributes: {'aria-current': 'stale'},
                classList: {contains: name => active && name === 'active'},
                setAttribute (name, value) { this.attributes[name] = value },
                removeAttribute (name) { delete this.attributes[name] }
            });
            const links = [link(true), link(false)];
            markCurrentTab({querySelectorAll: () => links});
            console.log(JSON.stringify(links.map(l => l.attributes)));
        """
        result = subprocess.run(["node", "-e", script, str(WEB / "assets" / "clientside.js")], capture_output=True,
                                text=True, check=True, timeout=30)
        self.assertEqual([{"aria-current": "page"}, {}], json.loads(result.stdout))


class TestSidebar(unittest.TestCase):
    """Big screens: a sidebar from the tabs, the same pages in the same order."""

    @classmethod
    def setUpClass(cls):
        from tests.utils import get_web_view  # pylint: disable=import-outside-toplevel
        cls.views = get_web_view("views")

    def nav(self, pathname="/", problems=0):
        from unittest.mock import patch  # pylint: disable=import-outside-toplevel
        with patch.object(self.views.events, "problem_count", return_value=problems):
            return self.views.side_nav(pathname, "v1", None)

    def links(self, nav):
        return nav.children[1].children

    def test_only_on_big_screens(self):
        self.assertEqual("side-nav d-none d-lg-flex", self.nav().className)

    def test_tabs_with_their_pages_under_them(self):
        labels = [link.children[1].children for link in self.links(self.nav())]
        self.assertEqual(["Car", "Insights", "Stats", "Activity", "Status", "Settings"], labels)
        self.assertEqual(["side-nav-link sub"],
                         [link.className for link in self.links(self.nav()) if "sub" in link.className])

    def test_active_entry(self):
        for path, label in (("/", "Car"), ("/charge", "Car"), ("/v1/stats", "Stats"), ("/activity", "Activity"),
                            ("/home-assistant", "Settings")):
            with self.subTest(path):
                active = [link.children[1].children for link in self.links(self.nav(path))
                          if "active" in link.className]
                self.assertEqual([label], active)

    def test_problem_badge_on_activity(self):
        activity = self.links(self.nav(problems=2))[3]
        self.assertEqual("2", activity.children[2].children)
        self.assertEqual("2 problems in the last 24 hours", getattr(activity.children[2], "aria-label"))
        self.assertIsNone(self.links(self.nav())[3].children[2])

    def test_header_keeps_the_phone_order(self):
        from dash import html  # pylint: disable=import-outside-toplevel
        parts = self.views.add_header(html.Div("page"))
        self.assertEqual(["app-bar", "side-nav d-none d-lg-flex", "app-main", "bottom-nav d-md-none"],
                         [part.className for part in parts])


class TestDesktopColumnsKeepTheOrder(unittest.TestCase):
    def test_settings_one_column_then_activity(self):
        block, _ = split_big_screen_block(CSS)
        self.assertIn("grid-template-columns: minmax(0, 1fr) minmax(18rem, 24rem)",
                      re.search(r"\.settings-layout \{[^}]*\}", block).group())

    def test_car_page_columns(self):
        block, _ = split_big_screen_block(CSS)
        self.assertIn("grid-column: 3", re.search(r"\.car-page > \.sheet \{[^}]*\}", block).group())
        self.assertIn("grid-column: 2", re.search(r"\.car-stage \{[^}]*\}", block).group())
        self.assertIn("grid-column: 1", re.search(r"\.car-panel \{[^}]*\}", block).group())


class TestAssetsReachInstalledApps(unittest.TestCase):

    def test_each_build_is_a_new_worker(self):
        """The version of the server in the worker: a new build changes its bytes, browsers install it by themselves."""
        from unittest.mock import patch  # pylint: disable=import-outside-toplevel
        from tests.utils import get_web_view  # pylint: disable=import-outside-toplevel
        from psa_car_controller.common import build_version  # pylint: disable=import-outside-toplevel
        api = get_web_view("api")
        with patch.object(build_version, "version_info", return_value=("next-v4.0.3-17-g8c88780-dirty", None)):
            client = api.app.test_client()
            script = client.get("/sw.js").get_data(as_text=True)
            page = client.get("/").get_data(as_text=True)
        self.assertIn("const BUILD = \"next-v4.0.3-17-g8c88780-dirty\"", script)
        self.assertNotIn("const BUILD = 'dev'", script)
        # the page carries the same build: a page loaded with the new worker is no old page (pwa.js)
        self.assertIn('<meta name="psacc-build" content="next-v4.0.3-17-g8c88780-dirty">', page)
        with patch.object(build_version, "version_info", return_value=("<x> 'y'", None)):
            self.assertEqual("-x---y-", build_version.build_id())

    def test_service_worker_cache_is_new(self):
        """The old cache may hold the page answers with the fixed colors of the tables, always light."""
        version = re.search(r"const CACHE_VERSION = 'psacc-v(\d+)'", (WEB / "static" / "sw.js").read_text())
        self.assertGreaterEqual(int(version.group(1)), 3)
