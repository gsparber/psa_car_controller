"""A refreshed OAuth token is written to config.json right away (upstream #1322).

PSA replaces the refresh token on each refresh. Left to the periodic save, a restart in between
reloads the previous one, which PSA then rejects (invalid_grant): a new login is needed.
"""
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from psa_car_controller.psacc.application.psa_client import PSAClient
from psa_car_controller.psacc.model.car import Cars
from psa_car_controller.psa.setup.app_decoder import InitialSetup
from tests.test_refresh_token_kept import REJECTIONS, refresh

CONFIG = {"refresh_token": "old-refresh-token", "client_id": "client-id", "client_secret": "client-secret",
          "remote_refresh_token": "remote-refresh-token", "customer_id": "AP-ACNT1234",
          "realm": "clientsB2CPeugeot", "country_code": "FR"}
REFRESHED = {"access_token": "new-access-token", "refresh_token": "new-refresh-token", "expires_in": 3600}


def stored(name, key="refresh_token"):
    with open(name, encoding="utf-8") as f:
        return json.load(f)[key]


class ConfigDirCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.config_file = os.path.join(self.dir, "my-config.json")
        with open(self.config_file, "w", encoding="utf-8") as f:
            json.dump(CONFIG, f)
        # no cars.json, and the default config.json of a wrong save would land here
        cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, cwd)
        cars = patch("psa_car_controller.psacc.application.psa_client.Cars.load_cars", return_value=Cars())
        cars.start()
        self.addCleanup(cars.stop)

    def load(self) -> PSAClient:
        return PSAClient.load_config(self.config_file)

    def assert_no_default_config(self):
        self.assertFalse(os.path.exists(os.path.join(self.dir, "config.json")))


class TestSaveRefreshedToken(ConfigDirCase):

    def test_is_saved_to_the_loaded_file_at_once(self):
        client = self.load()
        refreshed, _ = refresh(client.manager, 200, REFRESHED)
        self.assertTrue(refreshed)
        self.assertEqual("new-refresh-token", stored(self.config_file))
        self.assert_no_default_config()

    def test_a_rejected_refresh_saves_nothing(self):
        for name, (status, body) in REJECTIONS.items():
            with self.subTest(name), patch.object(PSAClient, "save_config") as save_config:
                client = self.load()
                refreshed, _ = refresh(client.manager, status, body)
                self.assertFalse(refreshed)
                save_config.assert_not_called()
                self.assertEqual("old-refresh-token", stored(self.config_file))

    def test_a_temporary_failure_saves_nothing(self):
        with patch.object(PSAClient, "save_config") as save_config:
            client = self.load()
            refreshed, _ = refresh(client.manager, 503, {"error": "temporarily_unavailable"})
        self.assertFalse(refreshed)
        save_config.assert_not_called()

    def test_a_client_without_its_file_writes_none(self):
        # like the one of InitialSetup before connect(): config.json would get a token without customer id
        client = PSAClient(**dict(CONFIG, customer_id=None))
        refreshed, _ = refresh(client.manager, 200, REFRESHED)
        self.assertTrue(refreshed)
        self.assertEqual([], client.manager.refresh_callbacks)
        self.assert_no_default_config()

    def test_registered_once(self):
        client = self.load()
        client.save_refreshed_tokens_to(self.config_file)
        client.save_refreshed_tokens_to(self.config_file)
        self.assertEqual(1, len(client.manager.refresh_callbacks))

    def test_a_failing_save_keeps_the_refresh(self):
        client = self.load()
        with patch.object(client, "save_config", side_effect=OSError("disk full")), \
                self.assertLogs("psa_car_controller.psacc.application.psa_client", level="ERROR"):
            refreshed, _ = refresh(client.manager, 200, REFRESHED)
        self.assertTrue(refreshed)
        self.assertEqual("new-refresh-token", client.manager.refresh_token)


class TestInitialSetupSavesToItsFile(ConfigDirCase):
    def setup(self) -> InitialSetup:
        # skip __init__: it logs in to PSA servers
        setup = InitialSetup.__new__(InitialSetup)
        setup.user_info = {"vehicles": []}
        setup.package_name = "com.psa.mym.mypeugeot"
        setup.client_id, setup.culture = "client-id", "fr_FR"
        setup.psacc = PSAClient(**dict(CONFIG, refresh_token=None))
        setup.customer_id = setup.psacc.customer_id
        return setup

    def connect(self, setup: InitialSetup, prefix: str):
        psacc = setup.psacc
        psacc.connect = MagicMock(side_effect=lambda code: setattr(psacc.manager, "refresh_token", "login-token"))

        def get_vehicles():
            # the API call of get_vehicles() refreshes the token
            self.assertTrue(refresh(psacc.manager, 200, REFRESHED)[0])
            return [MagicMock(vin="VR3UHZKX00000001")]
        psacc.get_vehicles = get_vehicles
        with patch("psa_car_controller.psa.setup.app_decoder.PSACarController"), \
                patch.object(psacc.vehicles_list, "save_cars"):
            setup.connect("code", config_prefix=prefix)

    def test_a_refresh_after_the_login_goes_to_the_prefixed_file(self):
        prefix = os.path.join(self.dir, "other-")
        setup = self.setup()
        self.connect(setup, prefix)
        self.assertEqual("new-refresh-token", stored(prefix + "config.json"))
        self.assertEqual("AP-ACNT1234", stored(prefix + "config.json", "customer_id"))
        self.assertEqual(prefix + "config.json", setup.psacc.config_file)
        self.assert_no_default_config()

    def test_a_refresh_before_the_customer_id_is_known_writes_nothing(self):
        setup = self.setup()
        psacc = setup.psacc
        psacc.customer_id = setup.customer_id = None
        prefix = os.path.join(self.dir, "other-")

        def lookup(*_args, **_kwargs):
            self.assertTrue(refresh(psacc.manager, 200, REFRESHED)[0])
            self.assertFalse(os.path.exists(prefix + "config.json"))
            self.assert_no_default_config()
            answer = MagicMock()
            answer.json.return_value = [{"customer": "AP-ACNT1234"}]
            return answer
        with patch.object(psacc.manager, "get", side_effect=lookup):
            self.connect(setup, prefix)
        self.assertEqual("AP-ACNT1234", stored(prefix + "config.json", "customer_id"))

    def test_the_reused_configuration_is_not_saved_by_a_refresh(self):
        with patch("psa_car_controller.psa.setup.app_decoder.path.isfile", return_value=True), \
                patch("psa_car_controller.psa.setup.app_decoder.DEFAULT_CONFIG_FILENAME", self.config_file):
            setup = InitialSetup.__new__(InitialSetup)
            setup.package_name = "com.psa.mym.mypeugeot"
            psacc = setup._InitialSetup__load_existing_config()
        self.assertEqual([], psacc.manager.refresh_callbacks)
