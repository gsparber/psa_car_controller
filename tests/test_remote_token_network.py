"""A remote token request PSA doesn't answer is a network problem, not a broken OTP setup.

Before, a timeout (10 s for connecting and reading together) logged "please redo otp procedure" and the page
asked for a new SMS code, an HTTP 5xx of the refresh grant was taken for a refused remote token and spent an
OTP code, and an OTP code sent without an answer was followed by a new one at the next refresh.
"""
import time
import unittest
from unittest.mock import MagicMock, patch

from requests import ConnectionError as RequestsConnectionError, ConnectTimeout, ReadTimeout

from psa_car_controller.psa.RemoteClient import OTP_UNANSWERED_RETRY_DELAY, TOKEN_NETWORK_FAILED, \
    TOKEN_REMOTE_FAILED
from psa_car_controller.psa.oauth2_client import TOKEN_TIMEOUT_IN_S
from tests.test_refresh_remote_token import get_remote_client
from tests.utils import get_web_view


def answer(status_code, body):
    res = MagicMock()
    res.status_code = status_code
    res.json.return_value = body
    return res


class TestRemoteTokenNetwork(unittest.TestCase):

    def client(self, remote_refresh_token="remote_refresh_token"):
        remote_client = get_remote_client(remote_refresh_token)
        # not the real one: its rate limit (6 a day) is shared by the whole test run
        remote_client.get_otp_code = MagicMock(return_value="123456")
        self.addCleanup(lambda: remote_client.update_thread and remote_client.update_thread.cancel())
        return remote_client

    def test_token_requests_have_a_connect_and_a_read_timeout(self):
        remote_client = self.client(remote_refresh_token=None)
        remote_client.manager.post.return_value = answer(200, {"access_token": "a", "refresh_token": "r"})
        self.assertTrue(remote_client._refresh_remote_token(force=True))
        remote_client.remote_token_last_update = None
        self.assertTrue(remote_client._refresh_remote_token(force=True))
        timeouts = [call.kwargs["timeout"] for call in remote_client.manager.post.call_args_list]
        # the password grant, then the refresh grant
        self.assertEqual([TOKEN_TIMEOUT_IN_S, TOKEN_TIMEOUT_IN_S], timeouts)
        self.assertEqual(2, len(TOKEN_TIMEOUT_IN_S))

    def test_a_timeout_of_the_refresh_grant_keeps_the_otp(self):
        for error in (ReadTimeout("read timed out"), ConnectTimeout("connect timed out"),
                      RequestsConnectionError("connection reset")):
            with self.subTest(error=type(error).__name__):
                remote_client = self.client()
                remote_client.manager.post.side_effect = error
                with self.assertLogs("psa_car_controller.psa.RemoteClient", "ERROR") as logs:
                    self.assertFalse(remote_client._refresh_remote_token(force=True))
                self.assertEqual(TOKEN_NETWORK_FAILED, remote_client.token_error)
                self.assertNotIn("redo otp", "\n".join(logs.output))
                # nothing says the remote token is wrong: kept, and no OTP code spent
                self.assertEqual("remote_refresh_token", remote_client.remoteCredentials.refresh_token)
                remote_client.get_otp_code.assert_not_called()

    def test_a_server_error_of_the_refresh_grant_spends_no_otp_code(self):
        remote_client = self.client()
        remote_client.manager.post.return_value = answer(503, {"error": "service unavailable"})
        self.assertFalse(remote_client._refresh_remote_token(force=True))
        self.assertEqual(TOKEN_NETWORK_FAILED, remote_client.token_error)
        remote_client.get_otp_code.assert_not_called()
        self.assertEqual("remote_refresh_token", remote_client.remoteCredentials.refresh_token)

    def test_a_refused_remote_token_still_asks_for_an_otp_code(self):
        remote_client = self.client()
        remote_client.manager.post.side_effect = [answer(400, {"error": "invalid_grant"}),
                                                  answer(200, {"access_token": "a", "refresh_token": "r"})]
        self.assertTrue(remote_client._refresh_remote_token(force=True))
        remote_client.get_otp_code.assert_called_once()
        self.assertEqual("r", remote_client.remoteCredentials.refresh_token)

    def test_an_unanswered_otp_code_is_not_followed_by_a_new_one_at_once(self):
        # GIVEN the password grant with a fresh OTP code times out: PSA may or may not have taken the code
        remote_client = self.client(remote_refresh_token=None)
        remote_client.manager.post.side_effect = ReadTimeout("read timed out")
        self.assertFalse(remote_client._refresh_remote_token(force=True))
        self.assertEqual(TOKEN_NETWORK_FAILED, remote_client.token_error)
        remote_client.get_otp_code.assert_called_once()

        # WHEN the next refreshes come soon after (a publish, a reconnect of paho)
        remote_client.manager.post.side_effect = None
        remote_client.manager.post.return_value = answer(200, {"access_token": "a", "refresh_token": "r"})
        self.assertFalse(remote_client._refresh_remote_token(force=True))
        self.assertFalse(remote_client._refresh_remote_token())

        # THEN no new code is asked for until the delay is over
        remote_client.get_otp_code.assert_called_once()
        self.assertEqual(TOKEN_NETWORK_FAILED, remote_client.token_error)

        # WHEN it is over
        remote_client._otp_retry_at = time.monotonic() - 1
        self.assertTrue(remote_client._refresh_remote_token(force=True))
        self.assertEqual(2, remote_client.get_otp_code.call_count)
        self.assertIsNone(remote_client._otp_retry_at)

    def test_the_wait_is_bounded(self):
        remote_client = self.client(remote_refresh_token=None)
        remote_client.manager.post.return_value = answer(502, {})
        before = time.monotonic()
        self.assertFalse(remote_client._refresh_remote_token(force=True))
        self.assertLessEqual(remote_client._otp_retry_at, time.monotonic() + OTP_UNANSWERED_RETRY_DELAY)
        self.assertGreaterEqual(remote_client._otp_retry_at, before + OTP_UNANSWERED_RETRY_DELAY)

    def test_a_reconnect_may_spend_a_code_at_once(self):
        remote_client = self.client(remote_refresh_token=None)
        remote_client._otp_retry_at = time.monotonic() + OTP_UNANSWERED_RETRY_DELAY
        with patch.object(remote_client, "_connect_mqtt", return_value=True):
            remote_client.start()
        self.assertIsNone(remote_client._otp_retry_at)

    def test_a_broken_answer_is_still_a_remote_failure(self):
        remote_client = self.client(remote_refresh_token=None)
        remote_client.manager.post.return_value = answer(200, {"error": "invalid otp"})
        self.assertFalse(remote_client._refresh_remote_token(force=True))
        self.assertEqual(TOKEN_REMOTE_FAILED, remote_client.token_error)
        # the answer came: PSA refused the code, nothing to wait for
        self.assertIsNone(remote_client._otp_retry_at)


class TestNetworkFailureOnThePage(unittest.TestCase):

    def test_no_new_sms_code_is_offered(self):
        settings = get_web_view("settings")
        text = settings.TOKEN_ERROR_TEXT[TOKEN_NETWORK_FAILED]
        self.assertIn("no new SMS code is needed", text)
        with patch.object(settings, "otp_form", return_value="OTP FORM"):
            self.assertNotIn("OTP FORM", str(settings._remote(settings.REMOTE_ERROR, TOKEN_NETWORK_FAILED)))
            self.assertIn("OTP FORM", str(settings._remote(settings.REMOTE_ERROR, TOKEN_REMOTE_FAILED)))


if __name__ == '__main__':
    unittest.main()
