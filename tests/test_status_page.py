"""The status page tells at a glance whether psacc works and whether PSA answers, from what psacc already knows.

Each state with mocks: all fine, PSA down, a refused login, an outage after a refused login, a sleeping car, remote
control disabled, a fresh start. Opening the page sends no request to PSA and wakes no car, and it shows no VIN,
position, mail address or token.
"""
import unittest
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from requests import RequestException

from psa_car_controller.common.sensitive_filter import mask_value
from psa_car_controller.psa.connected_car_api.rest import ApiException
from psa_car_controller.psa.oauth import OauthAPIClient
from psa_car_controller.psa.oauth2_client import OAuthError
from psa_car_controller.psacc.application.health import controller_health, get_health
from psa_car_controller.psacc.model.car import Car, Cars, EMPTY_STATUS_LIMIT
from tests.test_rejected_grant import get_client, get_manager, invalid_grant, refresh, reject
from tests.test_remote_command_ui import get_car_access, text
from tests.test_status_age import VIN, get_status
from tests.utils import get_web_view

REFRESH_TOKEN = "refresh-token-secret"
ACCESS_TOKEN = "access-token-secret"
EMAIL = "someone@example.invalid"  # the login of the account: psacc keeps it in its config only


def outage(status=HTTPStatus.SERVICE_UNAVAILABLE):
    return OAuthError(status, "unknown_error", "<html>error page</html>")


def get_remote(connected=True, failures=0, token_error=None):
    remote = MagicMock()
    remote.otp = object()
    remote.token_error = token_error
    remote.mqtt_client.is_connected.return_value = connected
    remote.is_mqtt_connected.return_value = connected
    remote.mqtt_auth_failures = failures
    remote.mqtt_last_connect = datetime.now(timezone.utc) - timedelta(hours=1) if connected or failures else None
    return remote


class Setup:
    """A controller with a real login manager and client: only their recorded state is read."""

    def __init__(self, remote_control=True, car_age=timedelta(minutes=2)):
        self.now = datetime.now(timezone.utc)
        self.manager = get_manager()
        self.manager._session = None  # no access token since the start
        self.manager.refresh_token = REFRESH_TOKEN
        self.client = get_client(self.manager)
        self.car = Car(VIN, "vehicle-id", "Peugeot")
        self.car.status = get_status(self.now - car_age)
        self.client.vehicles_list = Cars([self.car])
        self.client.remote_client = get_remote()
        self.client._next_refresh_at = None
        self.controller = SimpleNamespace(myp=self.client, remote_control=remote_control, is_good=True, chc={})

    def login_ok(self):
        self.manager._process_token_response({"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN}, False)
        return self

    def login_server_fails(self, error=None):
        with patch.object(self.manager, "_refresh_token", side_effect=error or outage()), \
                patch("psa_car_controller.psa.oauth.time.sleep"):
            self.manager._failed_refreshes, self.manager._refresh_retry_at = 0, None
            refresh(self.manager)
        return self

    def remote_token_renewed(self, minutes_ago):
        self.client.remote_client.remoteCredentials.last_update = None
        self.client.remote_client.remote_token_last_update = datetime.now() - timedelta(minutes=minutes_ago)
        return self

    def auto_stop(self):
        self.controller.chc = {VIN: SimpleNamespace(auto_stop_on=lambda: True)}
        return self

    def refuse_login(self):
        with patch.object(self.manager, "_refresh_token", side_effect=invalid_grant()):
            refresh(self.manager)
        return self

    def api_ok(self):
        requests_ = self.client.status_requests(VIN)
        requests_.last_attempt = requests_.last_success = self.now - timedelta(minutes=1)
        requests_.last_error = requests_.failing_since = None
        self.car.status_request_succeeded()
        return self

    def api_fails(self, error="http_503", times=EMPTY_STATUS_LIMIT):
        requests_ = self.client.status_requests(VIN)
        requests_.last_attempt = self.now
        for _ in range(times):
            requests_.failed(error)
            self.car.status_request_failed()
        return self


class StatusPageTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        get_car_access()
        cls.settings = get_web_view("settings")
        cls.page = get_web_view("status")
        cls.data = get_web_view("status_data")

    def build(self, setup: Setup):
        with patch.object(self.settings, "app", return_value=setup.controller):
            return self.data.build(setup.controller)

    def render(self, setup: Setup):
        with patch.object(self.settings, "app", return_value=setup.controller), \
                patch.object(self.page, "app", return_value=setup.controller):
            return self.page.get_status_layout()

    @staticmethod
    def rows(overview):
        return {row.key: row for row in overview.rows}


class TestStates(StatusPageTest):

    def test_everything_works(self):
        overview = self.build(Setup().login_ok().api_ok())
        self.assertEqual(("ok", "Everything works.", None), (overview.level, overview.sentence, overview.action))
        rows = self.rows(overview)
        self.assertEqual("Running", rows["psacc"].state)
        self.assertEqual(("ok", "Valid"), (rows["login"].level, rows["login"].state))
        self.assertEqual(("ok", "Reachable"), (rows["login_server"].level, rows["login_server"].state))
        self.assertEqual(("ok", "Answers"), (rows["api"].level, rows["api"].state))
        self.assertEqual(("ok", "Ready"), (rows["mqtt"].level, rows["mqtt"].state))
        self.assertEqual(("ok", "Reporting"), (rows["car0"].level, rows["car0"].state))
        self.assertIsNotNone(rows["psacc"].when)  # last poll

    def test_psa_down(self):
        overview = self.build(Setup().login_ok().login_server_fails().api_fails())
        self.assertEqual("warn", overview.level)
        self.assertEqual("psacc is running, but PSA can't be reached right now. Nothing to do here.",
                         overview.sentence)
        self.assertIsNone(overview.action)
        rows = self.rows(overview)
        self.assertEqual(("error", "Not reachable"), (rows["login_server"].level, rows["login_server"].state))
        self.assertIn("HTTP 503", rows["login_server"].detail)
        self.assertIsNotNone(rows["login_server"].when)  # since when
        self.assertEqual(("warn", "Can't be checked"), (rows["login"].level, rows["login"].state))
        self.assertEqual(("error", "Not answering"), (rows["api"].level, rows["api"].state))
        self.assertIn("HTTP 503", rows["api"].detail)
        self.assertEqual("No new report", rows["car0"].state)

    def test_only_the_vehicle_api_down_is_an_outage_too(self):
        overview = self.build(Setup().login_ok().api_fails("network"))
        self.assertEqual("psacc is running, but PSA can't be reached right now. Nothing to do here.",
                         overview.sentence)

    def test_a_few_api_errors_are_a_passing_problem(self):
        overview = self.build(Setup().login_ok().api_ok().api_fails(times=1))
        self.assertEqual(("warn", "Errors"), (self.rows(overview)["api"].level, self.rows(overview)["api"].state))
        self.assertIn("Nothing to do here", overview.sentence)

    def test_login_refused(self):
        overview = self.build(Setup().login_ok().refuse_login().api_fails("authentication", 1))
        self.assertEqual(("error", "PSA refused the login."), (overview.level, overview.sentence))
        self.assertEqual(("Log in again", "/config"), overview.action)
        rows = self.rows(overview)
        self.assertEqual(("error", "Refused"), (rows["login"].level, rows["login"].state))
        self.assertIsNotNone(rows["login"].when)
        # PSA answered the refusal: its login server works
        self.assertEqual("Reachable", rows["login_server"].state)
        self.assertEqual("Not asked", rows["api"].state)

    def test_outage_after_a_refused_login(self):
        setup = Setup().login_ok().refuse_login()
        setup.manager.grant_rejected_at -= 3600  # the rare retry of the refused token is due
        setup.login_server_fails()
        self.assertTrue(setup.manager.needs_login)
        overview = self.build(setup)
        self.assertEqual("error", overview.level)
        self.assertIn("PSA refused the login", overview.sentence)
        self.assertIn("can't be reached right now", overview.sentence)
        self.assertEqual(("Log in again once it's back", "/config"), overview.action)
        rows = self.rows(overview)
        self.assertEqual("Refused", rows["login"].state)
        self.assertIn("once PSA can be reached", rows["login"].detail)
        self.assertEqual("Not reachable", rows["login_server"].state)

    def test_a_sleeping_car_is_no_error(self):
        overview = self.build(Setup(car_age=timedelta(days=2)).login_ok().api_ok())
        self.assertEqual("Everything works.", overview.sentence)
        car = self.rows(overview)["car0"]
        self.assertEqual(("ok", "Probably asleep"), (car.level, car.state))
        self.assertIn("No error", car.detail)

    def test_remote_disabled_is_no_error(self):
        setup = Setup(remote_control=False).login_ok().api_ok()
        setup.client.remote_client = None
        overview = self.build(setup)
        self.assertEqual("Everything works.", overview.sentence)
        mqtt = self.rows(overview)["mqtt"]
        self.assertEqual(("off", "Off"), (mqtt.level, mqtt.state))
        self.assertIn("No error", mqtt.detail)

    def test_mqtt_refused_says_what_to_do(self):
        setup = Setup().login_ok().api_ok()
        setup.client.remote_client = get_remote(connected=False, failures=5)
        overview = self.build(setup)
        self.assertEqual("error", overview.level)
        self.assertEqual(("Settings", "/config"), overview.action)
        self.assertEqual("Refused", self.rows(overview)["mqtt"].state)

    def test_a_fresh_start_is_unknown_not_ok_or_error(self):
        setup = Setup()
        setup.client.remote_client = get_remote(connected=False)
        overview = self.build(setup)
        self.assertEqual("unknown", overview.level)
        self.assertIn("just started", overview.sentence)
        rows = self.rows(overview)
        for key in ("login", "login_server", "api", "mqtt", "car0"):
            self.assertEqual("unknown", rows[key].level, key)
        self.assertIsNone(rows["psacc"].when)

    def test_not_set_up(self):
        controller = SimpleNamespace(myp=None, remote_control=False, is_good=False)
        with patch.object(self.settings, "app", return_value=controller):
            overview = self.data.build(controller)
        self.assertEqual(("error", ("Log in", "/config")), (overview.level, overview.action))
        self.assertEqual("Not set up", self.rows(overview)["login"].state)

    def test_rate_limited(self):
        setup = Setup().login_ok().api_ok()
        setup.client._rest_retry_at = 10 ** 12
        overview = self.build(setup)
        self.assertEqual(("warn", "Slowed down"), (overview.level, self.rows(overview)["api"].state))


class TestNoContradiction(StatusPageTest):
    """The rows and the sentence on top name the same cause, in every combination of login, login server, API and
    MQTT: no green commands that can't be sent, no "PSA doesn't answer" when it refused the login."""

    LOGINS = ("valid", "refused", "server_down", "network", "refused_and_down", "unknown")
    APIS = ("ok", "outage", "error_4xx", "no_login", "not_asked")
    REMOTES = ("ready", "disconnected", "off")

    @staticmethod
    def make(login, api, remote, auto_stop):  # pylint: disable=too-many-branches
        setup = Setup(remote_control=remote != "off", car_age=timedelta(hours=3))
        if login != "unknown":
            setup.login_ok()
        if login in ("refused", "refused_and_down"):
            setup.refuse_login()
        if login == "refused_and_down":
            setup.manager.grant_rejected_at -= 3600
        if login in ("server_down", "refused_and_down"):
            setup.login_server_fails()
        if login == "network":
            setup.login_server_fails(RequestException("down"))
        if api == "ok":
            setup.api_ok()
        elif api == "outage":
            setup.api_fails("http_503")
        elif api == "error_4xx":
            setup.api_fails("http_400")
        elif api == "no_login":
            setup.api_fails("authentication", 1)
        if remote == "disconnected":
            setup.client.remote_client = get_remote(connected=False, failures=0)
            setup.client.remote_client.mqtt_last_connect = datetime.now(timezone.utc) - timedelta(hours=2)
        elif remote == "off":
            setup.client.remote_client = None
        if auto_stop:
            setup.auto_stop()
        return setup

    def check(self, login, api, remote, auto_stop):  # pylint: disable=too-many-branches,too-many-statements
        overview = self.build(self.make(login, api, remote, auto_stop))
        rows = self.rows(overview)
        mqtt, car, api_row = rows["mqtt"], rows["car0"], rows["api"]
        refused = login in ("refused", "refused_and_down")
        down = login in ("server_down", "network", "refused_and_down")
        details = " ".join(row.detail for row in overview.rows)
        if mqtt.level == "ok":
            self.assertEqual(("valid", "ready"), (login, remote))
            self.assertNotIn(api, ())
        if remote != "off":
            if refused:
                self.assertEqual(("error", "Can't send"), (mqtt.level, mqtt.state))
                self.assertIn("until you log in again", mqtt.detail)
            elif down:
                self.assertNotEqual("ok", mqtt.level)
                self.assertIn("can't be sent right now", mqtt.detail)
            if auto_stop and mqtt.state in ("Can't send", "Can't send now", "Uncertain"):
                self.assertIn("automatic charge stop", mqtt.detail)
            if not auto_stop:
                self.assertNotIn("automatic charge stop", mqtt.detail)
        else:
            self.assertEqual("off", mqtt.level)
        if refused:
            self.assertTrue(overview.sentence.startswith("PSA refused the login"))
            self.assertEqual("/config", overview.action[1])
            self.assertEqual(("error", "Not asked"), (api_row.level, api_row.state))
            self.assertEqual("No new report", car.state)
            self.assertIn("refused the login", car.detail)
            self.assertNotIn("doesn't answer", details)
            self.assertNotIn("Nothing to do here", overview.sentence)
        else:
            self.assertNotIn("refused", details + overview.sentence)
        if down:
            self.assertIn("can't be reached", overview.sentence)
            self.assertEqual("Not reachable", rows["login_server"].state)
        else:
            self.assertIn(rows["login_server"].state, ("Reachable", "Not asked yet"))
        if "doesn't answer" in car.detail:
            self.assertEqual("outage", api)
        if car.state in ("Probably asleep", "Reporting"):
            self.assertFalse(refused or down)
            self.assertEqual("ok", api_row.level)
        if overview.level == "ok":
            self.assertTrue(all(row.level in ("ok", "off") for row in overview.rows))
            self.assertEqual("Everything works.", overview.sentence)
        if overview.sentence == "Everything works.":
            self.assertEqual("ok", overview.level)

    def test_every_combination(self):
        for login in self.LOGINS:
            for api in self.APIS:
                for remote in self.REMOTES:
                    for auto_stop in (False, True):
                        with self.subTest(login=login, api=api, remote=remote, auto_stop=auto_stop):
                            self.check(login, api, remote, auto_stop)

    def test_commands_while_the_login_server_is_down(self):
        setup = self.make("server_down", "outage", "ready", True).remote_token_renewed(5)
        mqtt = self.rows(self.build(setup))["mqtt"]
        self.assertEqual(("warn", "Uncertain"), (mqtt.level, mqtt.state))
        self.assertIn("only if the last one is really still valid", mqtt.detail)
        self.assertIn("otherwise they can't be sent right now", mqtt.detail)
        self.assertIn("automatic charge stop", mqtt.detail)
        self.assertIn("Connected to the broker", mqtt.detail)
        setup.remote_token_renewed(60)
        mqtt = self.rows(self.build(setup))["mqtt"]
        self.assertEqual(("warn", "Can't send now"), (mqtt.level, mqtt.state))

    def test_commands_with_a_refused_login_while_connected(self):
        mqtt = self.rows(self.build(self.make("refused", "no_login", "ready", True)))["mqtt"]
        self.assertEqual(("error", "Can't send"), (mqtt.level, mqtt.state))
        self.assertTrue(mqtt.detail.startswith("Connected to the broker, but PSA refused the login"))
        self.assertIn("automatic charge stop can't work", mqtt.detail)

    def test_the_car_names_the_cause(self):
        cases = {("refused", "no_login"): "PSA refused the login",
                 ("server_down", "no_login"): "login server of PSA can't be reached",
                 ("valid", "outage"): "vehicle data API of PSA doesn't answer (HTTP 503)",
                 ("valid", "error_4xx"): "answers the data requests with an error (HTTP 400)"}
        for (login, api), cause in cases.items():
            with self.subTest(login=login, api=api):
                self.assertIn(cause, self.rows(self.build(self.make(login, api, "ready", False)))["car0"].detail)


class TestPage(StatusPageTest):

    def test_opening_the_page_sends_no_request(self):
        setup = Setup().login_ok().login_server_fails().api_fails()
        remote = setup.client.remote_client
        with patch.object(requests.Session, "request", side_effect=AssertionError("request sent")), \
                patch.object(OauthAPIClient, "_ApiClient__call_api", side_effect=AssertionError("API asked")), \
                patch.object(setup.manager, "_refresh_token", side_effect=AssertionError("refreshed")), \
                patch.object(setup.manager, "refresh_token_now", side_effect=AssertionError("refreshed")), \
                patch.object(setup.client, "get_vehicle_info", side_effect=AssertionError("status asked")):
            self.render(setup)
            with patch.object(self.settings, "app", return_value=setup.controller), \
                    patch.object(self.page, "app", return_value=setup.controller):
                self.page.refresh(1)
        calls = {name for name, *_ in remote.method_calls}
        self.assertLessEqual(calls, {"is_mqtt_connected", "mqtt_client.is_connected"})

    def test_the_page_shows_no_vin_position_mail_or_token(self):
        setup = Setup().login_ok().api_ok()
        setup.car.label = None
        page = str(self.render(setup))
        for secret in (VIN, mask_value(VIN), "···", REFRESH_TOKEN, ACCESS_TOKEN, EMAIL, "@", "coordinates",
                       "latitude", "longitude"):
            self.assertNotIn(secret, page)

    def test_the_state_is_never_told_by_colour_alone(self):
        for setup in (Setup().login_ok().api_ok(), Setup().login_ok().login_server_fails().api_fails(),
                      Setup().login_ok().refuse_login(), Setup()):
            page = self.render(setup)
            badges = find_all(page, "status-badge")
            self.assertGreaterEqual(len(badges), 6)
            for badge in badges:
                self.assertTrue(text(badge).strip())  # the state in words
                self.assertIn("bi-", badge.children[0].className)  # and a symbol
            summary = find_all(page, "status-summary")[0]
            self.assertTrue(text(summary).strip())

    def test_the_login_link_and_the_third_party_link(self):
        page = self.render(Setup().login_ok().refuse_login())
        summary = find_all(page, "status-summary")[0]
        self.assertTrue(find_all(summary, "alert-link")[0].href.endswith("/config"))
        enode = [link for link in find_all(page, "list-row") if getattr(link, "href", None) ==
                 "https://status.enode.com/"]
        self.assertEqual(1, len(enode))
        self.assertEqual("noopener", enode[0].rel)

    def test_reachable_from_the_navigation(self):
        views = get_web_view("views")
        self.assertIn(self.page.PATH, views._pages())  # pylint: disable=protected-access
        self.assertEqual("/config", views.NAV_PARENT[self.page.PATH])
        self.assertIn(self.page.PATH, [item[0] for item in views.SIDE_ITEMS])


def find_all(component, class_name):
    found = []
    if class_name in (getattr(component, "className", None) or "").split():
        found.append(component)
    children = getattr(component, "children", None)
    if not isinstance(children, (list, tuple)):
        children = [children]
    for child in children:
        if child is not None and not isinstance(child, str):
            found += find_all(child, class_name)
    return found


class TestRecordedState(unittest.TestCase):
    """What the normal requests record for the page."""

    def test_the_login_server_since_when(self):
        manager = get_manager()
        manager.refresh_token = REFRESH_TOKEN
        with patch.object(manager, "_refresh_token", side_effect=outage()):
            refresh(manager)
        since = manager.login_server_down_since
        self.assertIsNotNone(since)
        self.assertEqual("HTTP 503", manager.login_server_error)
        with patch.object(manager, "_refresh_token", side_effect=outage(HTTPStatus.BAD_GATEWAY)):
            manager._failed_refreshes, manager._refresh_retry_at = 0, None
            refresh(manager)
        self.assertEqual(since, manager.login_server_down_since)  # still since the first one
        self.assertEqual("HTTP 502", manager.login_server_error)
        manager._process_token_response({"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN}, False)
        self.assertIsNone(manager.login_server_down_since)
        self.assertEqual("HTTP 502", manager.login_server_error)  # the last error stays visible
        self.assertIsNotNone(manager.login_server_answered_at)

    def test_a_network_error_and_a_refusal(self):
        manager = get_manager()
        manager.refresh_token = REFRESH_TOKEN
        with patch.object(manager, "_refresh_token", side_effect=RequestException("down")), \
                patch("psa_car_controller.psa.oauth.time.sleep"):
            refresh(manager)
        self.assertEqual("network", manager.login_server_error)
        self.assertIsNotNone(manager.login_server_down_since)
        with patch.object(manager, "_refresh_token", side_effect=invalid_grant()):
            manager._failed_refreshes, manager._refresh_retry_at = 0, None
            refresh(manager)
        # a refusal is an answer: the server is back
        self.assertIsNone(manager.login_server_down_since)

    def test_status_requests_failing_since(self):
        manager = get_manager()
        manager._process_token_response({"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN}, False)
        client = get_client(manager)
        car = Car(VIN, "vehicle-id", "Peugeot")
        client.vehicles_list = Cars([car])
        client.remote_client = MagicMock()
        client._record_enabled = False
        with patch.object(OauthAPIClient, "_ApiClient__call_api", side_effect=ApiException(status=503)):
            client.get_vehicle_info(VIN)
            first = client.status_requests(VIN).failing_since
            client.get_vehicle_info(VIN)
        self.assertIsNotNone(first)
        self.assertEqual(first, client.status_requests(VIN).failing_since)
        self.assertEqual("http_503", client.status_requests(VIN).last_error)
        with patch.object(OauthAPIClient, "_ApiClient__call_api",
                          return_value=get_status(datetime.now(timezone.utc))):
            client.get_vehicle_info(VIN)
        self.assertIsNone(client.status_requests(VIN).failing_since)


class TestHealthStaysCompatible(unittest.TestCase):

    def test_controller_health_is_get_health(self):
        setup = Setup().login_ok().api_fails()
        body, status = controller_health(setup.controller)
        expected, expected_status = get_health(setup.client.remote_client, True, 5, True, None, psacc=setup.client)
        self.assertEqual(expected_status, status)
        self.assertEqual(expected, body)
        vehicle = body["vehicles"][0]
        for key in ("vin", "last_status_attempt", "last_status_success", "status_success_age_seconds",
                    "data_age_seconds", "consecutive_failures", "last_error", "status_outdated"):
            self.assertIn(key, vehicle)
        self.assertIsNotNone(vehicle["status_failing_since"])
        for key in ("api_authenticated", "data_supply", "rate_limit", "remote_control", "mqtt_connected",
                    "consecutive_auth_failures", "last_connect"):
            self.assertIn(key, body)

    def test_without_an_account(self):
        body, status = controller_health(SimpleNamespace(myp=None, remote_control=True))
        self.assertEqual(200, status)
        self.assertEqual({"api_authenticated": False, "api_auth_problem": "login_required",
                          "api_auth_message": body["api_auth_message"], "remote_control": False}, body)


if __name__ == "__main__":
    unittest.main()
