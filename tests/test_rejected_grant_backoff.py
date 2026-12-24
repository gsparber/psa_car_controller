"""A refresh token PSA refused is sent again every 30 min for a day, then every 6 h; a new login works at once.

Before, it was sent every 30 min for as long as nobody logged in again: 317 times in a week on the dev instance,
though after a day it is no outage of PSA any more.
"""
import unittest
from unittest.mock import patch

from psa_car_controller.psa.oauth import (REJECTED_GRANT_LONG_RETRY_DELAY, REJECTED_GRANT_RETRY_DELAY,
                                          REJECTED_GRANT_SHORT_RETRIES)
from tests.test_rejected_grant import get_client, get_manager, invalid_grant, refresh
from tests.test_remote_command_ui import FakeClock

HOUR = 3600


class TestRejectedGrantBackoff(unittest.TestCase):

    def setUp(self):
        self.clock = FakeClock()
        patcher = patch("psa_car_controller.psa.oauth.time.monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = get_manager()
        self.manager.refresh_token = "refused-token"
        self.sent = []

    def psa_refuses(self):
        self.sent.append(self.clock.now)
        raise invalid_grant()

    def run_for(self, seconds, step=300):
        """Ask the client every `step` seconds, like the refresh loop does."""
        client = get_client(self.manager)
        end = self.clock.now + seconds
        with patch.object(self.manager, "_refresh_token", side_effect=self.psa_refuses), \
                patch.object(self.manager, "refresh_token_now", side_effect=lambda *_: refresh(self.manager)):
            while self.clock.now < end:
                try:
                    client.api()
                except Exception:  # pylint: disable=broad-except
                    pass
                self.clock.now += step

    def refuse_now(self):
        with patch.object(self.manager, "_refresh_token", side_effect=self.psa_refuses):
            refresh(self.manager)
        self.assertTrue(self.manager.needs_login)

    @staticmethod
    def gaps(times):
        return [later - earlier for earlier, later in zip(times, times[1:])]

    def test_every_30_min_during_the_first_day(self):
        self.refuse_now()
        self.run_for(REJECTED_GRANT_SHORT_RETRIES - HOUR)
        gaps = self.gaps(self.sent)
        self.assertTrue(all(REJECTED_GRANT_RETRY_DELAY <= gap < REJECTED_GRANT_RETRY_DELAY + 300 for gap in gaps),
                        gaps)
        self.assertGreaterEqual(len(self.sent), 40)

    def test_every_6_h_after_the_first_day(self):
        self.refuse_now()
        self.run_for(REJECTED_GRANT_SHORT_RETRIES)
        first_day = len(self.sent)
        self.run_for(4 * 24 * HOUR)
        later = self.sent[first_day:]
        gaps = self.gaps(later)
        self.assertTrue(gaps)
        self.assertTrue(all(REJECTED_GRANT_LONG_RETRY_DELAY <= gap < REJECTED_GRANT_LONG_RETRY_DELAY + 300
                            for gap in gaps), gaps)
        # 4 days at 6 h instead of 192 tries at 30 min
        self.assertLessEqual(len(later), 4 * 4 + 1)

    def test_the_delay_counts_from_the_first_rejection(self):
        self.refuse_now()
        self.assertEqual(REJECTED_GRANT_RETRY_DELAY, self.manager.rejected_grant_retry_delay())
        self.clock.now += REJECTED_GRANT_SHORT_RETRIES
        self.assertEqual(REJECTED_GRANT_LONG_RETRY_DELAY, self.manager.rejected_grant_retry_delay())

    def test_a_new_login_works_at_once(self):
        self.refuse_now()
        self.run_for(3 * 24 * HOUR)
        # the login form: an authorization code, no wait for any retry delay
        with patch.object(self.manager, "_token_request",
                          side_effect=lambda *_: self.manager._process_token_response(
                              {"access_token": "new-access", "refresh_token": "new"}, False)):
            self.manager.connect_with_code("0" * 36)
        self.assertFalse(self.manager.needs_login)
        self.assertTrue(get_client(self.manager).is_authenticated())
        self.assertIsNone(self.manager.grant_first_rejected_at)

    def test_a_later_refusal_starts_with_30_min_again(self):
        self.refuse_now()
        self.clock.now += 2 * REJECTED_GRANT_SHORT_RETRIES
        self.manager._process_token_response({"access_token": "new-access", "refresh_token": "new"}, False)
        self.refuse_now()
        self.assertEqual(REJECTED_GRANT_RETRY_DELAY, self.manager.rejected_grant_retry_delay())
