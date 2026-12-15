"""The Car page with Charge and Climate as sheets, old addresses kept."""
import json
import shutil
import subprocess
import unittest
from collections import Counter
from unittest.mock import MagicMock, patch

from psa_car_controller.web import units
from psa_car_controller.web.view import ui
from tests.test_status_refresh import VIN, get_status
from tests.test_vehicle_services import DATE, services_client
from tests.test_unknown_values import CLIENTSIDE
from tests.utils import get_web_view


def ids_in(component):
    if isinstance(component, (list, tuple)):
        return [found for child in component for found in ids_in(child)]
    if component is None or isinstance(component, (str, int, float)):
        return []
    own = [json.dumps(component.id, sort_keys=True)] if getattr(component, "id", None) else []
    return own + ids_in(getattr(component, "children", None) or [])


def classes_in(component):
    if isinstance(component, (list, tuple)):
        return [found for child in component for found in classes_in(child)]
    if component is None or isinstance(component, (str, int, float)):
        return []
    return (getattr(component, "className", None) or "").split() + \
        classes_in(getattr(component, "children", None) or [])


class TestCarPage(unittest.TestCase):

    def setUp(self):
        self.page = get_web_view("car_page")
        self.myp = services_client(get_status(DATE))
        self.myp.get_vehicle_info(VIN)
        self.car = self.myp.vehicles_list[0]
        self.controller = MagicMock(myp=self.myp, remote_control=True, offline=True)
        self.controller.chc.get.return_value = None
        # pylint: disable=import-outside-toplevel
        from psa_car_controller.web.view import car_access, charge, climate, home
        for module in (car_access, charge, climate, home, self.page):
            patcher = patch.object(module, "app", return_value=self.controller)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target in (patch.object(home, "_picture", return_value=None),
                       patch.object(home, "charge_times", return_value=None),
                       patch.object(units, "current", return_value=units.KM)):
            target.start()
            self.addCleanup(target.stop)

    def layout(self):
        return self.page.get_car_layout()

    def test_no_duplicate_ids(self):
        twice = [found for found, count in Counter(ids_in(self.layout())).items() if count > 1]
        self.assertEqual([], twice)

    def test_no_duplicate_ids_once_filled(self):
        """The status of the page and of both sheets comes later, from their callbacks, into the same page: a
        command button twice with the same id left the one on the page dead."""
        # pylint: disable=import-outside-toplevel
        from psa_car_controller.web.view import charge, climate, home
        with patch.object(home, "is_preconditioning", return_value=True):  # its Stop on the page too
            filled = [home.render_status(self.car, None), charge._status(self.car, None),
                      climate._status(self.car, None)]
        found = ids_in(filled)
        self.assertEqual([], [found_id for found_id, count in Counter(found).items() if count > 1])
        self.assertEqual(2, sum('"action": "charge"' in found_id for found_id in found))
        self.assertEqual(2, sum('"action": "precond"' in found_id for found_id in found))

    def test_both_sheets_with_their_pickers(self):
        found = ids_in(self.layout())
        for name in ("sheet-charge", "sheet-climate", "charge-car", "climate-car", "home-car", "charge-status",
                     "climate-programs"):
            self.assertIn(json.dumps(name), found)

    def test_the_sheets_are_dialogs_with_a_close(self):
        sheet = ui.sheet("charge", "Charge", ["x"])
        panel = sheet.children[1]
        self.assertEqual("dialog", panel.role)
        self.assertEqual("sheet-charge-title", getattr(panel, "aria-labelledby"))
        close = panel.children[0].children[1]
        self.assertEqual("#car", close.href)
        self.assertEqual("Close Charge", getattr(close, "aria-label"))

    def test_rows_open_the_sheets(self):
        rows = self.page.home.sheet_rows(self.car)
        self.assertEqual(["#charge", "#climate"], [row.href for row in rows.children])

    def test_watching_only(self):
        self.controller.remote_control = False
        classes = classes_in(self.layout())
        self.assertIn("remote-off-badge", classes)
        self.assertNotIn("big-button", classes)


class TestAddresses(unittest.TestCase):
    def setUp(self):
        self.views = get_web_view("views")

    def test_old_addresses_open_the_car_page(self):
        pages = self.views._pages()  # pylint: disable=protected-access
        for path in ("/charge", "/climate"):
            with self.subTest(path):
                self.assertIs(self.views.get_car_layout, pages[path])
                self.assertEqual("/", self.views.NAV_PARENT[path])

    def test_pages_load_from_their_own_address(self):
        """Dash loads its scripts relative to the page: a page two levels down stays at "Loading..." when opened
        directly (or reloaded), except the classic pages app.legacy_page_path takes care of."""
        from psa_car_controller.web.app import LEGACY_PAGES  # pylint: disable=import-outside-toplevel
        deep = [path for path in self.views._pages()  # pylint: disable=protected-access
                if path.strip("/").count("/") and path not in LEGACY_PAGES]
        self.assertEqual([], deep)

    def test_three_tabs_on_phones(self):
        self.assertEqual(["Car", "Insights", "Settings"], [label for _, _, label in self.views.NAV_ITEMS])
        self.assertIn("Stats", [label for _, _, label in self.views.DESKTOP_NAV_ITEMS])


@unittest.skipUnless(shutil.which("node"), "needs node")
class TestSheetInTheAddress(unittest.TestCase):
    @staticmethod
    def wanted(pathname, hash_part, present=("charge", "climate")):
        script = ("globalThis.window = {console, psaccLanguage: {tag: 'en-GB'}};"
                  f"require('vm').runInThisContext(require('fs').readFileSync({json.dumps(str(CLIENTSIDE))}, 'utf8'));"
                  f"const has = name => {json.dumps(list(present))}.includes(name);"
                  f"console.log(JSON.stringify(sheetWanted({{pathname: {json.dumps(pathname)}, "
                  f"hash: {json.dumps(hash_part)}}}, has)))")
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=30)
        return json.loads(result.stdout)

    def test_hash_opens(self):
        self.assertEqual("climate", self.wanted("/", "#climate"))

    def test_old_address_opens(self):
        self.assertEqual("charge", self.wanted("/charge", ""))
        self.assertEqual("climate", self.wanted("/psacc/climate/", ""))

    def test_closed(self):
        self.assertIsNone(self.wanted("/", ""))
        self.assertIsNone(self.wanted("/charge", "#car"))
        self.assertIsNone(self.wanted("/insights", ""))

    def swipe(self, dy, ms, height=700):
        script = ("globalThis.window = {console, psaccLanguage: {tag: 'en-GB'}};"
                  f"require('vm').runInThisContext(require('fs').readFileSync({json.dumps(str(CLIENTSIDE))}, 'utf8'));"
                  f"console.log(JSON.stringify(sheetSwipeCloses({dy}, {ms}, {height})))")
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=30)
        return json.loads(result.stdout)

    def test_swipe_down_closes(self):
        self.assertTrue(self.swipe(200, 600))  # far, slow
        self.assertTrue(self.swipe(60, 80))  # a short flick
        self.assertFalse(self.swipe(60, 400))  # short and slow: back up
        self.assertFalse(self.swipe(30, 20))  # a tap that moved
        self.assertTrue(self.swipe(110, 500, height=300))  # a third of a small sheet

    def test_only_sheets_of_the_page(self):
        self.assertIsNone(self.wanted("/charge", "", present=()))
        self.assertIsNone(self.wanted("/", "#log"))


if __name__ == "__main__":
    unittest.main()
