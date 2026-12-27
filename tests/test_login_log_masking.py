import base64
import os
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

from psa_car_controller.common.sensitive_filter import MASK, SensitiveDataFilter
from tests.utils import get_web_view

# made up for the tests, in the shape of the urls the browser of the automatic login visits
MAIL = "jane.doe@example.org"
MAIL_B64 = base64.b64encode(MAIL.encode()).decode()
STATE = "c3RhdGUtb2YtdGhlLXRlc3Q"
CHALLENGE = "Q2hhbGxlbmdlT2ZUaGVUZXN0MTIzNDU2Nzg5MA"
NONCE = "bm9uY2Utb2YtdGhlLXRlc3Q"
CONTEXT = "st2.s.AtLtTestContextValue.abc"
OIDC_CONTEXT = "eyJ0ZXN0IjoiY29udGV4dCJ9"
CODE = "Y29kZS1vZi10aGUtdGVzdA"
SECRETS = (MAIL, MAIL_B64, STATE, CHALLENGE, NONCE, CONTEXT, OIDC_CONTEXT, CODE)
AUTHORIZE = (f"https://idp.example/am/oauth2/authorize?client_id=public-client&response_type=code"
             f"&state={STATE}&nonce={NONCE}&code_challenge={CHALLENGE}&code_challenge_method=S256")


class TestLoginUrlsAreMasked(unittest.TestCase):
    def setUp(self):
        self.mask = SensitiveDataFilter().mask

    def assert_hidden(self, text):
        masked = self.mask(text)
        for secret in SECRETS:
            self.assertNotIn(secret, masked)
        return masked

    def test_plain_query(self):
        masked = self.assert_hidden(f"Response: 302 {AUTHORIZE}")
        self.assertIn("client_id=public-client", masked)
        self.assertIn(f"state={MASK}", masked)

    def test_mail_in_base64_and_plain(self):
        self.assert_hidden(f"[response] 200 https://login.example/fixChangeMail.php?email={MAIL_B64}&lang=en")
        self.assertEqual(f"user {MASK} logged in", self.mask(f"user {MAIL} logged in"))

    def test_gigya_context(self):
        self.assert_hidden(f"https://login.example/proxy.php?mode=login&context={CONTEXT}"
                           f"&oidc_context={OIDC_CONTEXT}")

    def test_nested_once_and_twice_encoded(self):
        once = quote(AUTHORIZE, safe="")
        self.assert_hidden(f"https://idp.example/am/XUI/?goto={once}&realm=/clientsB2C")
        twice = quote(f"https://login.example/continue?goto={once}", safe="")
        self.assert_hidden(f"https://login.example/page?redirect_uri={twice}")
        self.assert_hidden(f"https://idp.example/Login?gotoparam={quote(AUTHORIZE.split('?')[1], safe='')}")

    def test_html_escaped(self):
        self.assert_hidden(AUTHORIZE.replace("&", "&amp;") + f"&amp;code={CODE}")

    def test_code_still_masked(self):
        self.assert_hidden(f"https://app.example/callback?code={CODE}&iss=x")


class TestLogExport(unittest.TestCase):
    def setUp(self):
        self.log = get_web_view("log")
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".log") as f:
            # written by an older version, before these values were masked
            f.write(f"2026-12-27 21:00:00,000 :: DEBUG :: Response: 302 {AUTHORIZE}\n"
                    f"2026-12-27 21:00:01,000 :: DEBUG :: Response: 200 "
                    f"https://login.example/fixChangeMail.php?email={MAIL_B64}\n")
        self.file = f.name
        self.addCleanup(os.remove, self.file)

    def assert_hidden(self, text):
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        self.assertIn("fixChangeMail.php", text)

    def test_download_is_masked(self):
        self.assert_hidden(self.log.read_log(self.file))

    def test_page_is_masked(self):
        self.assert_hidden(self.log.read_tail(self.file))

    def test_download_sends_the_masked_text(self):
        with patch.object(self.log, "LOG_FILE", self.file):
            sent = self.log.download_log(1, "log", None)
        self.assertEqual("psacc-activity.log", sent["filename"])
        self.assert_hidden(sent["content"])


if __name__ == '__main__':
    unittest.main()
