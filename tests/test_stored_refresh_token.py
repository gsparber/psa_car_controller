"""A refused refresh token gives way to another one stored in config.json, and never overwrites it.

Before, an instance only read config.json at its start: when another tool had refreshed the token and stored the new
one there (17 Dec 2026, a script on the dev config), the instance kept sending its refused token every 30 min for a
week, and any save of its config would have put that refused token over the working one.
"""
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from psa_car_controller.common.utils import AuthenticationRequiredException
from psa_car_controller.psa.oauth import REJECTED_GRANT_RETRY_DELAY
from psa_car_controller.psacc.application.psa_client import PSAClient
from tests.test_rejected_grant import get_client, get_manager, invalid_grant, refresh

REFUSED, STORED, OTHER_REFUSED = "refused-token", "stored-token", "also-refused-token"


class PSA:
    """The token endpoint: accepts the refresh tokens of `good`, refuses the others, counts what it was sent."""

    def __init__(self, manager, *good):
        self.manager = manager
        self.good = set(good)
        self.sent = []

    def __call__(self):
        self.sent.append(self.manager.refresh_token)
        if self.manager.refresh_token not in self.good:
            raise invalid_grant()
        self.manager._process_token_response({"access_token": "new-access", "refresh_token": "rotated"}, False)


class TestStoredRefreshToken(unittest.TestCase):

    def setUp(self):
        self.manager = get_manager()
        self.manager.refresh_token = REFUSED
        self.stored = None
        self.manager.stored_refresh_token = lambda: self.stored
        self.client = get_client(self.manager)

    def refuse_the_current_one(self):
        with patch.object(self.manager, "_refresh_token", side_effect=PSA(self.manager)):
            self.assertFalse(refresh(self.manager))
        self.assertTrue(self.manager.needs_login)

    def check(self, psa, calls=1):
        with patch.object(self.manager, "_refresh_token", side_effect=psa), \
                patch.object(self.manager, "refresh_token_now", side_effect=lambda *_: refresh(self.manager)):
            for _ in range(calls):
                try:
                    self.client.api()
                except AuthenticationRequiredException:
                    pass

    def test_another_stored_token_is_used_at_once(self):
        self.refuse_the_current_one()
        self.stored = STORED
        psa = PSA(self.manager, STORED)
        self.check(psa)
        self.assertEqual([STORED], psa.sent)  # no wait for the retry delay
        self.assertTrue(self.client.is_authenticated())
        self.assertEqual("rotated", self.manager.refresh_token)

    def test_the_same_stored_token_is_not_sent_again(self):
        self.refuse_the_current_one()
        self.stored = REFUSED
        psa = PSA(self.manager)
        self.check(psa, calls=3)
        self.assertEqual([], psa.sent)

    def test_both_tokens_refused_without_a_loop(self):
        self.refuse_the_current_one()
        self.stored = OTHER_REFUSED
        psa = PSA(self.manager)
        self.check(psa, calls=5)
        # the stored one tried once, then nothing before the retry delay
        self.assertEqual([OTHER_REFUSED], psa.sent)
        self.assertTrue(self.manager.needs_login)
        self.assertTrue(self.manager.is_refused(REFUSED))
        self.assertTrue(self.manager.is_refused(OTHER_REFUSED))
        # the file now holds the first one again (a restored copy): refused already, not sent
        self.stored = REFUSED
        self.check(psa, calls=2)
        self.assertEqual([OTHER_REFUSED], psa.sent)
        # the retry after the delay sends the current token once
        self.manager.grant_rejected_at -= REJECTED_GRANT_RETRY_DELAY + 1
        self.check(psa, calls=2)
        self.assertEqual([OTHER_REFUSED, OTHER_REFUSED], psa.sent)

    def test_nothing_is_read_while_the_login_works(self):
        self.manager.stored_refresh_token = MagicMock(side_effect=AssertionError("config.json must not be read"))
        self.assertFalse(self.manager.take_stored_refresh_token())

    def test_an_unreadable_config_is_no_crash(self):
        self.refuse_the_current_one()
        self.manager.stored_refresh_token = MagicMock(side_effect=OSError("gone"))
        with self.assertLogs("psa_car_controller.psa.oauth", level="ERROR"):
            self.assertFalse(self.manager.take_stored_refresh_token())
        self.assertEqual(REFUSED, self.manager.refresh_token)

    def test_the_remote_client_uses_it_too(self):
        self.refuse_the_current_one()
        self.stored = STORED
        self.assertTrue(self.manager.login_retry_due())


class TestSaveConfigKeepsTheStoredToken(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "config.json")
        self.manager = get_manager()

    def get_client(self) -> PSAClient:
        client = PSAClient.__new__(PSAClient)  # bypass __init__, it does I/O
        client._config_hash = None
        client.manager = self.manager
        client.service_information = MagicMock(client_secret="secret")
        client.abrp = {}
        client.remote_client = MagicMock()
        client.remote_client.remoteCredentials.refresh_token = None
        client.account_info = MagicMock(customer_id="customer", client_id="client", realm="realm", country_code="DE")
        client.weather_api = None
        return client

    def store(self, refresh_token):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"refresh_token": refresh_token}, f)

    def saved(self):
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)["refresh_token"]

    def refuse(self, refresh_token):
        self.manager.refresh_token = refresh_token
        with patch.object(self.manager, "_refresh_token", side_effect=invalid_grant()):
            refresh(self.manager)

    def test_a_refused_token_does_not_overwrite_another(self):
        self.refuse(REFUSED)
        self.store(STORED)
        with self.assertLogs("psa_car_controller.psacc.application.psa_client", level="WARNING") as logs:
            self.get_client().save_config(self.path)
        self.assertEqual(STORED, self.saved())
        self.assertNotIn(STORED, "".join(logs.output))
        self.assertNotIn(REFUSED, "".join(logs.output))

    def test_a_refused_token_is_written_over_itself(self):
        self.refuse(REFUSED)
        self.store(REFUSED)
        self.get_client().save_config(self.path)
        self.assertEqual(REFUSED, self.saved())

    def test_a_working_token_still_replaces_the_stored_one(self):
        self.manager._process_token_response({"access_token": "access", "refresh_token": "rotated"}, False)
        self.store(STORED)
        self.get_client().save_config(self.path)
        self.assertEqual("rotated", self.saved())

    def test_the_client_reads_its_own_config_file(self):
        self.store(STORED)
        client = self.get_client()
        client.manager.refresh_callbacks = []
        client.save_refreshed_tokens_to(self.path)
        self.assertEqual(STORED, self.manager.stored_refresh_token())
