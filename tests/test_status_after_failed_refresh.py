"""A status request answered 401 whose token refresh failed isn't sent again right away.

Before, get_vehicle_info() asked a second time at once: the second 401 refreshed again, so every status
request spent two of the 6 refreshes per 30 min while PSA failed (HTTP 5xx on the token endpoint, an outage,
a rate limit), and the refresh retries of an unreachable server ran twice.
"""
import time
import unittest
from http import HTTPStatus
from unittest.mock import MagicMock, patch

from requests import RequestException

from psa_car_controller.common.utils import RateLimitException
from psa_car_controller.psa.connected_car_api.rest import ApiException
from psa_car_controller.psa.oauth import OauthAPIClient, REFRESH_RETRY_DELAYS, REFRESH_RETRY_JITTER
from psa_car_controller.psa.oauth2_client import OAuthError
from tests.test_rejected_grant import get_client, get_manager, refresh


def server_error():
    return OAuthError(HTTPStatus.INTERNAL_SERVER_ERROR, "server_error", "try again later")


class TestStatusAfterFailedRefresh(unittest.TestCase):

    def setUp(self):
        self.manager = get_manager()
        self.manager.refresh_token = "refresh-token"
        self.client = get_client(self.manager)
        self.client.api_config.set_refresh_callback(lambda token: refresh(self.manager, token))
        self.client.vehicles_list = MagicMock()
        self.car = self.client.vehicles_list.get_car_by_vin.return_value
        self.car.status = None
        sleep = patch("psa_car_controller.psa.oauth.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def status_request(self):
        unauthorized = ApiException(status=401, reason="Unauthorized")
        with patch.object(OauthAPIClient, "_ApiClient__call_api", side_effect=unauthorized) as call_api:
            self.assertIsNone(self.client.get_vehicle_info("VIN"))
        return call_api.call_count

    def test_a_refresh_failing_on_a_server_error_is_not_repeated(self):
        with patch.object(self.manager, "_refresh_token", side_effect=server_error()) as refresh_token:
            calls = self.status_request()
        # one request with the expired token, one refresh, no second round
        self.assertEqual(1, calls)
        self.assertEqual(1, refresh_token.call_count)
        self.assertFalse(self.manager.needs_login)

    def test_a_rate_limited_refresh_is_not_repeated(self):
        self.client.api_config.set_refresh_callback(MagicMock(side_effect=RateLimitException("refresh_token_now")))
        self.assertEqual(1, self.status_request())
        self.assertEqual(1, self.client.api_config.refresh_callback.call_count)

    def test_an_unreachable_token_server_is_retried_by_one_refresh_only(self):
        with patch.object(self.manager, "_refresh_token", side_effect=RequestException("down")) as refresh_token:
            calls = self.status_request()
        self.assertEqual(1, calls)
        # the 3 attempts of a single refresh, not 6
        self.assertEqual(3, refresh_token.call_count)

    def test_a_401_after_a_successful_refresh_is_not_repeated(self):
        def new_token():
            self.manager._process_token_response({"access_token": "new", "refresh_token": "new"}, False)

        with patch.object(self.manager, "_refresh_token", side_effect=new_token) as refresh_token:
            calls = self.status_request()
        # the request sent again with the new token, still refused: not a third time
        self.assertEqual(2, calls)
        self.assertEqual(1, refresh_token.call_count)


class TestRefreshBackoffAfter401(unittest.TestCase):

    def setUp(self):
        self.manager = get_manager()
        self.manager.refresh_token = "refresh-token"

    def test_the_next_401_waits_after_a_failed_refresh(self):
        with patch.object(self.manager, "_refresh_token", side_effect=server_error()) as refresh_token:
            self.assertFalse(refresh(self.manager, "expired-access-token"))
            self.assertFalse(refresh(self.manager, "expired-access-token"))
        self.assertEqual(1, refresh_token.call_count)

    def test_the_wait_is_bounded_and_grows(self):
        with patch.object(self.manager, "_refresh_token", side_effect=server_error()):
            for _ in range(len(REFRESH_RETRY_DELAYS) + 2):
                self.manager._refresh_retry_at = 0  # the last wait is over
                refresh(self.manager, "expired-access-token")
                wait = self.manager._refresh_retry_at - time.monotonic()
        self.assertLessEqual(wait, REFRESH_RETRY_DELAYS[-1] * (1 + REFRESH_RETRY_JITTER))
        self.assertGreater(wait, REFRESH_RETRY_DELAYS[-2])

    def test_a_401_after_the_wait_refreshes_again(self):
        with patch.object(self.manager, "_refresh_token", side_effect=server_error()) as refresh_token:
            refresh(self.manager, "expired-access-token")
            self.manager._refresh_retry_at = time.monotonic() - 1
            refresh(self.manager, "expired-access-token")
        self.assertEqual(2, refresh_token.call_count)

    def test_other_refreshes_do_not_wait(self):
        # the scheduled refresh and the rare retry of a rejected token keep their own delays
        with patch.object(self.manager, "_refresh_token", side_effect=server_error()) as refresh_token:
            refresh(self.manager, "expired-access-token")
            refresh(self.manager)
        self.assertEqual(2, refresh_token.call_count)

    def test_new_tokens_end_the_wait(self):
        with patch.object(self.manager, "_refresh_token", side_effect=server_error()):
            refresh(self.manager, "expired-access-token")
        self.manager._process_token_response({"access_token": "new", "refresh_token": "new"}, False)
        self.assertIsNone(self.manager._refresh_retry_at)
        self.assertEqual(0, self.manager._failed_refreshes)


if __name__ == '__main__':
    unittest.main()
