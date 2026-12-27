"""A login PSA refused is visible: outdated status, a login notice on the home page, one error in the activity.

Before, a refused refresh token stopped every status request before it was counted as failed: the home page showed
the last status for three days without the outdated warning, /get_vehicleinfo had no X-Status-Outdated, and the
activity only counted warnings "Status not asked for: no valid login".
"""
import json
import unittest
from http import HTTPStatus
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from dash import html

from psa_car_controller.common import events
from psa_car_controller.common.utils import AuthenticationRequiredException
from psa_car_controller.psa.oauth import OauthAPIClient, SHARED_TOKEN_HINT
from psa_car_controller.psa.oauth2_client import OAuthError
from psa_car_controller.psacc.model.car import Car, EMPTY_STATUS_LIMIT
from tests.test_rejected_grant import get_client, get_manager, invalid_grant, refresh, reject
from tests.test_remote_command_api import get_api_view
from tests.test_remote_command_ui import get_car_access, text
from tests.test_status_age import VIN, get_car, get_status


def get_status_client(manager):
    client = get_client(manager)
    client.vehicles_list = MagicMock()
    client.remote_client = MagicMock()
    client._record_enabled = False
    car = Car(VIN, "vehicle-id", "Peugeot")
    car.status = get_status(datetime.now(timezone.utc) - timedelta(days=2))
    client.vehicles_list.get_car_by_vin.return_value = car
    return client, car


class TestRefusedLoginOutdatesTheStatus(unittest.TestCase):

    def setUp(self):
        events.EVENTS.clear()
        self.addCleanup(events.EVENTS.clear)

    def test_a_refused_login_outdates_the_status_at_once(self):
        manager = get_manager()
        reject(manager)
        client, car = get_status_client(manager)
        with self.assertRaises(AuthenticationRequiredException):
            client.get_vehicle_info(VIN)
        self.assertTrue(car.status_outdated)
        self.assertIsNotNone(car.status)  # the last status is kept

    def test_a_new_login_clears_it(self):
        manager = get_manager()
        reject(manager)
        client, car = get_status_client(manager)
        with self.assertRaises(AuthenticationRequiredException):
            client.get_vehicle_info(VIN)
        manager._process_token_response({"access_token": "new", "refresh_token": "new"}, False)
        with patch.object(OauthAPIClient, "_ApiClient__call_api", return_value=get_status(datetime.now(timezone.utc))):
            client.get_vehicle_info(VIN)
        self.assertFalse(car.status_outdated)

    def test_a_parked_car_with_a_working_login_is_not_outdated(self):
        # a sleeping car: PSA answers every refresh with the status the car sent two days ago
        manager = get_manager()
        manager._process_token_response({"access_token": "valid", "refresh_token": "valid"}, False)
        client, car = get_status_client(manager)
        old = get_status(datetime.now(timezone.utc) - timedelta(days=2))
        with patch.object(OauthAPIClient, "_ApiClient__call_api", return_value=old):
            for _ in range(EMPTY_STATUS_LIMIT + 2):
                client.get_vehicle_info(VIN, scheduled=True)
        self.assertFalse(car.status_outdated)
        self.assertEqual(0, car.status_failures)

    def test_a_temporary_problem_needs_several_failures(self):
        # no access token yet and PSA refused nothing: the usual failure count, not at once
        manager = get_manager()
        manager._access_token = None
        manager._session = None
        manager.refresh_token = "kept"
        client, car = get_status_client(manager)
        with self.assertRaises(AuthenticationRequiredException):
            client.get_vehicle_info(VIN)
        self.assertFalse(car.status_outdated)
        for _ in range(EMPTY_STATUS_LIMIT - 1):
            with self.assertRaises(AuthenticationRequiredException):
                client.get_vehicle_info(VIN)
        self.assertTrue(car.status_outdated)

    def test_the_api_answer_says_outdated(self):
        manager = get_manager()
        reject(manager)
        client, car = get_status_client(manager)
        with self.assertRaises(AuthenticationRequiredException):
            client.get_vehicle_info(VIN)
        api_view = get_api_view()
        web_client = MagicMock()
        web_client.get_vehicle_info.return_value = car.status
        web_client.vehicles_list.get_car_by_vin.return_value = car
        with patch.object(api_view, "APP", MagicMock(myp=web_client)), api_view.app.test_request_context():
            response = api_view.get_vehicle_info(VIN)
        self.assertIn("X-Status-Outdated", response.headers)
        self.assertIn("data_age_seconds", json.loads(response.get_data()))


class TestRefusedLoginIsOneError(unittest.TestCase):

    def setUp(self):
        events.EVENTS.clear()
        self.addCleanup(events.EVENTS.clear)

    def errors(self):
        return [event for event in events.EVENTS.entries([events.API]) if event.level == "ERROR"]

    def test_recorded_once(self):
        manager = get_manager()
        manager.refresh_token = "secret-refresh-token"
        with patch.object(manager, "_refresh_token", side_effect=invalid_grant()):
            refresh(manager)
            # the later retries of the same token: still refused, no new error
            manager.grant_rejected_at -= 10 ** 6
            refresh(manager)
        errors = self.errors()
        self.assertEqual(1, len(errors))
        self.assertIn("Login refused by PSA", errors[0].message)
        self.assertIn(SHARED_TOKEN_HINT, errors[0].message)
        self.assertNotIn("secret-refresh-token", errors[0].message)

    def test_an_outage_is_no_error(self):
        manager = get_manager()
        manager.refresh_token = "kept"
        outage = OAuthError(HTTPStatus.SERVICE_UNAVAILABLE, "unknown_error", "<html>")
        with patch.object(manager, "_refresh_token", side_effect=outage):
            refresh(manager)
        self.assertEqual([], self.errors())

    def test_an_outage_is_told_apart_and_passes(self):
        manager = get_manager()
        manager.refresh_token = "kept"
        outage = OAuthError(HTTPStatus.SERVICE_UNAVAILABLE, "unknown_error", "<html>error page</html>")
        with patch.object(manager, "_refresh_token", side_effect=outage), \
                self.assertLogs("psa_car_controller.psa.oauth", "ERROR") as logs:
            refresh(manager)
        self.assertEqual(503, manager.login_server_unavailable())
        self.assertFalse(manager.needs_login)
        self.assertIn("isn't reachable (HTTP 503)", logs.output[0])
        self.assertNotIn("error page", logs.output[0])
        with patch.object(manager, "_refresh_token"):
            manager._refresh_retry_at = 0  # pylint: disable=protected-access
            refresh(manager)
        self.assertIsNone(manager.login_server_unavailable())

    def test_a_refused_login_is_no_outage(self):
        manager = get_manager()
        manager.refresh_token = "secret-refresh-token"
        with patch.object(manager, "_refresh_token", side_effect=invalid_grant()):
            refresh(manager)
        self.assertIsNone(manager.login_server_unavailable())


class TestHomeLoginNotice(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        get_car_access()
        from psa_car_controller.web.view import home  # pylint: disable=import-outside-toplevel
        cls.home = home

    def render(self, needs_login, car=None, server_status=None):
        myp = MagicMock()
        myp.manager.needs_login = needs_login
        myp.manager.login_server_unavailable.return_value = server_status
        car = car or get_car(datetime.now(timezone.utc) - timedelta(days=2))
        controller = MagicMock(myp=myp, remote_control=True)
        with patch.object(self.home, "app", return_value=controller), \
                patch("psa_car_controller.web.view.car_access.app", return_value=controller), \
                patch.object(self.home, "_picture", return_value=None), \
                patch.object(self.home, "charge_times", return_value=None), \
                patch.object(self.home, "remote_ready", return_value=True), \
                patch.object(self.home, "_tiles", return_value=None), \
                patch.object(self.home, "_stage", return_value=[]), \
                patch.object(self.home, "sheet_rows", return_value=None), \
                patch.object(self.home, "checked_line", return_value=None), \
                patch.object(self.home.units, "current", return_value=self.home.units.KM):
            return html.Div(self.home.render_status(car))

    @staticmethod
    def find(component, class_name):
        if class_name in (getattr(component, "className", None) or ""):
            return component
        children = getattr(component, "children", None)
        if not isinstance(children, (list, tuple)):
            children = [children]
        for child in children:
            if child is not None and not isinstance(child, str):
                found = TestHomeLoginNotice.find(child, class_name)
                if found is not None:
                    return found
        return None

    def test_a_refused_login_shows_the_notice_with_a_link(self):
        notice = self.find(self.render(True), "login-notice")
        self.assertIsNotNone(notice)
        self.assertIn("Login refused by PSA", text(notice))
        link = self.find(notice, "alert-link")
        self.assertTrue(link.href.endswith("/config"))

    def test_a_working_login_shows_none(self):
        self.assertIsNone(self.find(self.render(False), "login-notice"))

    def test_a_server_down_shows_its_own_notice_without_asking_to_log_in(self):
        for needs_login in (False, True):
            notice = self.find(self.render(needs_login, server_status=503), "login-notice")
            self.assertIn("PSA can't be reached", text(notice))
            self.assertIn("HTTP 503", text(notice))
            self.assertNotIn("Login refused", text(notice))
            self.assertNotIn("log in", text(notice).lower())
            # the only link leads to the status page, not to a login on the same server
            self.assertTrue(self.find(notice, "alert-link").href.endswith("/status"))

    def test_shown_without_a_status_too(self):
        car = get_car()
        car.status = None
        self.assertIsNotNone(self.find(self.render(True, car), "login-notice"))
